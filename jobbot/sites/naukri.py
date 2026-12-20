"""Naukri: search, read job pages, and apply (including the recruiter-question chatbot).

Search results and job details are read from the JSON that Naukri's own pages
load (jobapi/v3/search and jobapi/v4/job/<id>), which is steadier than
scraping the page layout. Applying is done by clicking, like a person would.
"""
from __future__ import annotations

import html
import os
import re
import time
from dataclasses import dataclass, replace
from typing import Iterator
from urllib.parse import quote, urlencode

from playwright.sync_api import Error as PlaywrightError, Locator, Page, TimeoutError as PlaywrightTimeout

from . import ApplyResult, save_debug as _save_debug
from ..answers import AnswerBook
from ..browser import BlockedError, detect_challenge, is_blocked, wait_for_human
from ..config import Limits, SearchRules
from ..pacing import pause

BASE = "https://www.naukri.com"
SEARCH_API = "/jobapi/v3/search"
JOB_API = "/jobapi/v4/job/"
RESULTS_PER_PAGE = 20
REMOTE_WFH_TYPE = 2   # Naukri's code for "Remote" in its work-from-home filter

APPLY_BUTTON = "#apply-button"
COMPANY_SITE_BUTTON = "#company-site-button"
ALREADY_APPLIED = "#already-applied"
# Naukri's apply call. On a refusal the page shows only "There was an error while processing your
# request" (or "Oops..."), so the reason is read from this call's reply.
APPLY_CALL = "/apply-workflow/"
QUOTA_DETAIL = "Naukri daily quota reached"   # failure detail prefix the runner stops on
REFUSED_DETAIL = "Naukri refused the application: "   # any other refusal, e.g. an incomplete profile
SUCCESS_TEXT = re.compile(r"successfully applied|applied successfully|application (?:has been )?(?:sent|submitted)", re.I)

# Recruiter-question chatbot. Class names are partial matches because Naukri
# appends build hashes to them.
CHATBOT = "[class*='chatbot_Drawer'], [class*='chatbot_drawer']"
BOT_MESSAGE = "li.botItem, [class*='botItem']"
TEXT_INPUT = "[contenteditable='true'], textarea, input[type='text'], input[type='number']"
SAVE_BUTTON = ".sendMsg, [class*='sendMsg']"
CLOSE_BUTTON = "[class*='crossIcon'], [class*='closeIcon'], [class*='close-icon']"
CHIP = "[class*='chatbot_Chip'], [class*='chipItem']"
MAX_QUESTIONS = 25
SKIP_CHIP = re.compile(r"^skip( this question)?$", re.I)
# What the chat gets for a question you answered blank on purpose (e.g. no middle name) when it
# offers no Skip: it does not accept an empty message.
BLANK_TEXT = "NA"
NUMERIC_HINT = re.compile(r"\b(how many|years?|months?|days|number of|ctc|salary|lakhs?|lacs?|lpa|notice period)\b", re.I)


# --------------------------------------------------------------------- data

@dataclass
class NaukriJob:
    job_id: str
    title: str
    company: str
    url: str
    location: str = ""
    experience_text: str = ""
    snippet: str = ""
    skills: str = ""
    company_apply: bool = False
    apply_redirect_url: str | None = None
    walkin: bool = False
    has_questions: bool = False

    @classmethod
    def from_search(cls, raw: dict) -> "NaukriJob":
        labels = {p.get("type"): p.get("label", "") for p in raw.get("placeholders") or []}
        jd_url = raw.get("jdURL") or ""
        return cls(
            job_id=str(raw["jobId"]),
            title=raw.get("title", "").strip(),
            company=raw.get("companyName", "").strip(),
            url=BASE + jd_url if jd_url.startswith("/") else (jd_url or f"{BASE}/job-listings-{raw['jobId']}"),
            location=labels.get("location", ""),
            experience_text=_experience(raw) or raw.get("experienceText") or labels.get("experience", ""),
            snippet=html_to_text(raw.get("jobDescription", "")),
            skills=", ".join(s.strip() for s in (raw.get("tagsAndSkills") or "").split(",") if s.strip()),
            company_apply=bool(raw.get("companyApplyJob")),
            apply_redirect_url=raw.get("applyRedirectUrl"),
            walkin=bool(raw.get("walkinJob")),
            has_questions=bool(raw.get("questionnaireIdPresent")),
        )


@dataclass
class JobDetails:
    description: str
    location: str
    skills: str
    company_apply: bool
    apply_redirect_url: str | None
    walkin: bool
    experience_text: str = ""

    @classmethod
    def from_api(cls, d: dict) -> "JobDetails":
        key_skills = d.get("keySkills") or {}
        skills = [s.get("label", "") for group in key_skills.values() for s in group or []]
        return cls(
            description=html_to_text(d.get("description", "")),
            location=", ".join(loc.get("label", "") for loc in d.get("locations") or []),
            skills=", ".join(s for s in skills if s),
            experience_text=_experience(d),
            company_apply=bool(d.get("applyRedirectUrl") or d.get("companyApplyUrl")),
            apply_redirect_url=d.get("applyRedirectUrl"),
            walkin=bool(d.get("walkIn")),
        )


def _experience(d: dict) -> str:
    """'1-4 Yrs' from Naukri's numeric fields. Its own label can be just 'Mid level'."""
    low, high = d.get("minimumExperience"), d.get("maximumExperience")
    if low in (None, ""):
        return ""
    return f"{low}-{high} Yrs" if high not in (None, "") else f"{low}+ Yrs"


def html_to_text(s: str) -> str:
    s = re.sub(r"<\s*(br|/p|/li|/div|/h\d)[^>]*>", "\n", s or "", flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def search_url(keyword: str, rules: SearchRules, cities: list[str], remote: bool, page_no: int = 1) -> str:
    path = f"{_slug(keyword)}-jobs" + (f"-{page_no}" if page_no > 1 else "")
    params: dict[str, object] = {"k": keyword, "experience": rules.experience_years,
                                 "jobAge": rules.posted_within_days}
    if cities:
        params["l"] = ", ".join(c.lower() for c in cities)
    if remote:
        params["wfhType"] = REMOTE_WFH_TYPE
    return f"{BASE}/{path}?{urlencode(params, quote_via=quote)}"


# ------------------------------------------------------------------- search

class PageLoadError(RuntimeError):
    """The page could not be reached (no internet, DNS failure, ...). Worth retrying later."""


def _goto_and_capture(page: Page, url: str, api_part: str) -> dict | None:
    """Navigates to `url` and returns the JSON of the first response whose URL contains `api_part`."""
    try:
        with page.expect_response(lambda r: api_part in r.url and r.status == 200, timeout=30_000) as info:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        return info.value.json()
    except PlaywrightTimeout:
        if is_blocked(page):
            raise BlockedError("Naukri returned Access Denied") from None
        return None
    except PlaywrightError as e:
        if "net::" in str(e):
            raise PageLoadError(str(e).splitlines()[0]) from None
        raise


def search(page: Page, rules: SearchRules, max_pages: int = 2) -> Iterator[NaukriJob]:
    """Yields each job once across all keywords: one search for your cities (all of India when
    searching anywhere: no city filter) and one for remote."""
    variants = ([(rules.cities, False)] if rules.cities or rules.anywhere else []) + \
               ([([], True)] if rules.remote else [])
    seen: set[str] = set()
    for keyword in rules.keywords:
        for loc_cities, remote in variants:
            for page_no in range(1, max_pages + 1):
                try:
                    data = _goto_and_capture(page, search_url(keyword, rules, loc_cities, remote, page_no), SEARCH_API)
                except PageLoadError as e:
                    print(f"  search page did not load ({e}); skipping it", flush=True)
                    break
                if not data:
                    break
                new = [j for j in data.get("jobDetails") or [] if str(j.get("jobId")) not in seen]
                for raw in new:
                    seen.add(str(raw["jobId"]))
                    yield NaukriJob.from_search(raw)
                if not new or page_no * RESULTS_PER_PAGE >= int(data.get("noOfJobs") or 0):
                    break
                pause((2, 5))


def open_job(page: Page, url: str) -> JobDetails | None:
    """Opens a job page (needed to apply) and returns its details."""
    data = _goto_and_capture(page, url, JOB_API)
    if not data or not data.get("jobDetails"):
        return None
    page.wait_for_timeout(1_500)   # let the Apply button render
    return JobDetails.from_api(data["jobDetails"])


# -------------------------------------------------------------------- apply

def save_debug(page: Page, reason: str) -> str:
    return _save_debug(page, "naukri", reason)


def _visible(locator: Locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except PlaywrightError:
        return False


def _applied(page: Page) -> bool:
    if "/myapply/saveApply" in page.url:
        return True
    if _visible(page.locator(ALREADY_APPLIED)) or _visible(page.get_by_text(SUCCESS_TEXT)):
        return True
    button = page.locator(APPLY_BUTTON)
    try:
        return button.count() > 0 and button.first.inner_text().strip().lower() == "applied"
    except PlaywrightError:
        return False


def _wait_for_applied(page: Page, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _applied(page):
            return True
        page.wait_for_timeout(1_000)
    return _applied(page)


def refusal(status: int, body: dict | None) -> str | None:
    """Naukri's reason for refusing an application (from its apply call's reply), or None."""
    if status < 400 and not (body or {}).get("validationErrors"):
        return None
    body = body or {}
    errors = body.get("validationErrors") or []
    messages = [e.get("message") or e.get("field") for e in errors if isinstance(e, dict)]
    messages = [m for m in messages if m] or [body.get("message") or f"HTTP {status}"]
    text = "; ".join(dict.fromkeys(messages))
    codes = {e.get("customErrorCode") for e in errors if isinstance(e, dict)}
    if 403009 in codes or re.search(r"quota", text, re.I):
        return f"{QUOTA_DETAIL}: {text}"
    return REFUSED_DETAIL + text


def _refused(replies: list) -> str | None:
    """The refusal in the apply calls seen so far, if any."""
    for reply in replies:
        try:
            body = reply.json()
        except Exception:   # noqa: BLE001 - not JSON, or the body is gone
            body = None
        reason = refusal(reply.status, body if isinstance(body, dict) else None)
        if reason:
            return reason
    return None


def _clear_challenge(page: Page, limits: Limits) -> bool:
    if reason := detect_challenge(page):
        return wait_for_human(page, f"Naukri shows a {reason}", limits.challenge_timeout_sec)
    return True


def apply(page: Page, book: AnswerBook, limits: Limits, seen_at: str) -> ApplyResult:
    """Applies to the job whose page is open. Never guesses an answer it does not have."""
    if not _clear_challenge(page, limits):
        return ApplyResult("failed", "CAPTCHA not solved in time")
    if _applied(page):
        return ApplyResult("already_applied")
    if _visible(page.locator(COMPANY_SITE_BUTTON)):
        return ApplyResult("company_site")
    if not _visible(page.locator(APPLY_BUTTON)):
        return ApplyResult("failed", f"no Apply button ({save_debug(page, 'no apply button')})")

    pause(limits.action_delay_sec)
    replies: list = []   # the apply call's replies; read after the click, not inside the event
    on_response = lambda r: replies.append(r) if APPLY_CALL in r.url and r.request.method == "POST" else None  # noqa: E731
    page.on("response", on_response)
    try:
        return _click_apply(page, book, limits, seen_at, replies)
    finally:
        page.remove_listener("response", on_response)


def _click_apply(page: Page, book: AnswerBook, limits: Limits, seen_at: str, replies: list) -> ApplyResult:
    page.locator(APPLY_BUTTON).first.click()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        if _applied(page):
            return ApplyResult("applied")
        if reason := _refused(replies):
            return ApplyResult("failed", f"{reason} ({save_debug(page, 'refused')})")
        if _visible(page.locator(CHATBOT)):
            result = _answer_chatbot(page, book, limits, seen_at)
            # Naukri can finish an application a few seconds after the chatbot's last
            # message; never record a sent application as failed.
            if result.outcome == "failed" and _wait_for_applied(page, 10):
                return ApplyResult("applied", f"confirmed after: {result.detail}")
            if result.outcome == "failed" and (reason := _refused(replies)):
                return ApplyResult("failed", f"{reason} (after the questions: {result.detail})")
            return result
        if not _clear_challenge(page, limits):
            return ApplyResult("failed", "CAPTCHA not solved in time")
    if reason := _refused(replies):
        return ApplyResult("failed", f"{reason} ({save_debug(page, 'refused')})")
    return ApplyResult("failed", f"no confirmation after clicking Apply ({save_debug(page, 'no confirmation')})")


# ------------------------------------------------------------------ chatbot

_READ_OPTIONS_JS = """
drawer => {
  const label = el => ((el.labels && el.labels[0] && el.labels[0].innerText)
                       || (el.parentElement && el.parentElement.innerText) || el.value || '').trim();
  return [...drawer.querySelectorAll('input[type=radio], input[type=checkbox]')]
    .map((el, i) => ({index: i, type: el.type, label: label(el)}))
    .filter(o => o.label);
}
"""

_CLICK_OPTION_JS = """
(drawer, index) => drawer.querySelectorAll('input[type=radio], input[type=checkbox]')[index].click()
"""


def _last_bot_message(drawer: Locator) -> str:
    messages = drawer.locator(BOT_MESSAGE)
    count = messages.count()
    return messages.nth(count - 1).inner_text().strip() if count else ""


def _close_chatbot(page: Page, drawer: Locator) -> None:
    close = drawer.locator(CLOSE_BUTTON)
    try:
        if close.count():
            close.first.click()
        else:
            page.keyboard.press("Escape")
    except PlaywrightError:
        pass


def _wait_for_next(page: Page, drawer: Locator, previous: str, timeout_s: float = 15) -> str:
    """Waits until the bot asks something new, the drawer closes, or the job shows as applied."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(700)
        if _applied(page) or not _visible(drawer):
            return "done"
        try:
            if _last_bot_message(drawer) != previous:
                return "next"
        except PlaywrightError:
            continue
    return "stuck"


def _answer_chatbot(page: Page, book: AnswerBook, limits: Limits, seen_at: str) -> ApplyResult:
    drawer = page.locator(CHATBOT).first
    page.wait_for_timeout(1_500)
    trace = bool(os.environ.get("JOBBOT_TRACE"))   # snapshot every step, for debugging
    for step in range(MAX_QUESTIONS):
        if trace:
            print(f"    chatbot step {step}: {save_debug(page, f'chatbot step {step}')}", flush=True)
        if _applied(page) or not _visible(drawer):
            return ApplyResult("applied") if _applied(page) else \
                ApplyResult("failed", f"chatbot closed without confirmation ({save_debug(page, 'chatbot closed')})")
        question = _last_bot_message(drawer)
        if not question:
            return ApplyResult("failed", f"could not read the question ({save_debug(page, 'no question')})")
        print(f"    Q: {question}", flush=True)

        options = drawer.evaluate(_READ_OPTIONS_JS)
        all_chips = [c for c in drawer.locator(CHIP).all() if c.is_visible()]
        # "Skip this question" chips mark an optional question; they are not answers.
        skip_chips = [c for c in all_chips if SKIP_CHIP.match(c.inner_text().strip())]
        chips = [c for c in all_chips if c not in skip_chips]
        text_box = drawer.locator(TEXT_INPUT)
        numeric = bool(NUMERIC_HINT.search(question))
        if not options and not chips and skip_chips:
            typed = book.answer(question, numeric=numeric) if _visible(text_box) else None
            if typed is None or not typed.value.strip():   # unknown, or blank on purpose
                pause(limits.action_delay_sec)
                skip_chips[0].click()
                print("    A: (skipped: optional question)", flush=True)
                if _wait_for_next(page, drawer, question) == "stuck":
                    return ApplyResult("failed", f"skip not accepted ({save_debug(page, 'skip not accepted')})")
                continue

        if options:
            labels = [o["label"] for o in options]
            answer = book.answer(question, labels)
            if answer is None:
                return _unknown(page, drawer, book, question, labels, seen_at)
            index = next(o["index"] for o in options if o["label"] == answer.value)
            pause(limits.action_delay_sec)
            drawer.evaluate(_CLICK_OPTION_JS, index)
            _click_save(drawer)
        elif chips:
            labels = [c.inner_text().strip() for c in chips]
            answer = book.answer(question, labels)
            if answer is None:
                return _unknown(page, drawer, book, question, labels, seen_at)
            pause(limits.action_delay_sec)
            chips[labels.index(answer.value)].click()
            _click_save(drawer, optional=True)
        elif _visible(text_box):
            box = text_box.first
            numeric = numeric or box.get_attribute("type") == "number"
            answer = book.answer(question, numeric=numeric)
            if answer is None:
                return _unknown(page, drawer, book, question, None, seen_at)
            if not answer.value.strip():
                answer = replace(answer, value=BLANK_TEXT)
            pause(limits.action_delay_sec)
            box.click()
            page.keyboard.type(answer.value, delay=60)
            _click_save(drawer)
        else:
            # Nothing to answer: a closing message such as "Thank you for your
            # responses." after which Naukri submits the application by itself.
            if _wait_for_applied(page, 20):
                return ApplyResult("applied")
            return ApplyResult("failed", f"unrecognised question type ({save_debug(page, 'unknown question type')})")
        print(f"    A: {answer.value}  (from {answer.source})", flush=True)

        state = _wait_for_next(page, drawer, question)
        if state == "done":
            continue   # top of loop decides applied vs closed
        if state == "stuck":
            detail = save_debug(page, "answer not accepted")
            _close_chatbot(page, drawer)
            return ApplyResult("failed", f"answer to {question!r} was not accepted ({detail})")
    return ApplyResult("failed", f"more than {MAX_QUESTIONS} questions ({save_debug(page, 'too many questions')})")


def _click_save(drawer: Locator, optional: bool = False) -> None:
    save = drawer.locator(SAVE_BUTTON)
    if save.count() and save.first.is_visible():
        save.first.click()
    elif not optional:
        drawer.page.keyboard.press("Enter")


def _unknown(page: Page, drawer: Locator, book: AnswerBook, question: str,
             options: list[str] | None, seen_at: str) -> ApplyResult:
    book.record_unknown(question, options, seen_at)
    _close_chatbot(page, drawer)
    # "Apply using this link: https://..." - a link the recruiter wants you to open goes on your forms list.
    links = [u.rstrip(".,;:)") for u in re.findall(r"https?://\S+", question)]
    return ApplyResult("needs_answers", question=question, forms=links)
