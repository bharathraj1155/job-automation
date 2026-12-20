"""Foundit (foundit.in, formerly Monster India): search, read job details, and Quick Apply.

Everything happens on the search results page (/srp/results). Foundit answers
direct visits to its job pages (/job/...) with "Access Denied", but its search
page works and shows the selected job, with its Apply button, in a side pane.

Search results and job details are read from the JSON that the search page
itself loads (/middleware/jobsearch and /middleware/jobdetail/<id>); calling
those endpoints directly is refused, so the bot navigates and listens instead.

Applying: the pane's button reads "Quick Apply" (applies on Foundit),
"Apply Now" (the company's own site) or "Applied". Clicking Quick Apply asks
/middleware/canJobApply, which either applies at once or asks for a "Screen
Questionnaire" (yes/no and short text questions) first. Because the click
itself can send the application, a dry run stops before it.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Iterator
from urllib.parse import quote, urlencode

from playwright.sync_api import Error as PlaywrightError, Locator, Page, Response, TimeoutError as PlaywrightTimeout

from . import ApplyResult, save_debug as _save_debug
from ..answers import AnswerBook
from ..browser import BlockedError, detect_challenge, is_blocked, wait_for_human
from ..config import Limits, SearchRules
from ..pacing import pause
from .naukri import NUMERIC_HINT, PageLoadError, html_to_text

BASE = "https://www.foundit.in"
SRP = BASE + "/srp/results"
SEARCH_API = "/middleware/jobsearch"
DETAIL_API = "/middleware/jobdetail/"
CAN_APPLY_API = "/middleware/canJobApply"
APPLY_API = "/middleware/jobApply"
RESULTS_PER_PAGE = 15
REMOTE = "Remote"       # Foundit lists remote jobs under the location "Remote"

# Not anchored at the start: the button's icon font adds a private-use glyph to its accessible name.
APPLY_BUTTON = re.compile(r"(Quick Apply|Apply Now|Applied)\s*$", re.I)
SUCCESS_TEXT = re.compile(r"successfully applied|applied successfully", re.I)
TEXT_QUESTION_TYPES = ("textbox", "text")
MAX_ANSWER_CHARS = 150  # the questionnaire's text boxes take at most 150 characters


# --------------------------------------------------------------------- data

@dataclass
class FounditJob:
    job_id: str
    title: str
    company: str
    url: str                        # the job's own page, for you to open (the bot uses the search page)
    srp_url: str                    # search page that lists this job
    location: str = ""
    experience_text: str = ""
    skills: str = ""
    apply_url: str | None = None    # set when the job is applied for on the company's site
    applied: bool = False
    walkin: bool = False
    source: str = ""                # ORGANIC (posted on Foundit) or SCRAPPING (copied from elsewhere)

    @property
    def company_apply(self) -> bool:
        return bool(self.apply_url)

    @classmethod
    def from_search(cls, raw: dict, srp_url: str) -> "FounditJob":
        path = raw.get("seoJdUrl") or raw.get("jdUrl") or ""
        skills = raw.get("skills")
        return cls(
            job_id=str(raw["jobId"]),
            title=(raw.get("title") or "").strip(),
            company=(raw.get("companyName") or "").strip(),
            url=BASE + path if path.startswith("/") else (path or f"{BASE}/job/{raw['jobId']}"),
            srp_url=srp_url,
            location=(raw.get("locations") or "").strip(),
            experience_text=experience(raw),
            skills=skills.strip() if isinstance(skills, str) else "",
            apply_url=external_url(raw),
            applied=bool(raw.get("isApplied")),
            walkin=_is_walkin(raw),
            source=raw.get("jobSource") or "",
        )


@dataclass
class JobDetails:
    title: str
    description: str
    location: str
    skills: str
    experience_text: str
    apply_url: str | None
    applied: bool
    active: bool
    walkin: bool

    @property
    def company_apply(self) -> bool:
        return bool(self.apply_url)

    @classmethod
    def from_api(cls, d: dict) -> "JobDetails":
        skills = [s.get("text", "") for s in d.get("itSkills") or []] or \
                 [s.get("value", "") for s in d.get("skillsWithSynonyms") or []]
        locations = [loc.get("city") or loc.get("country") or "" for loc in d.get("locations") or []]
        return cls(
            title=(d.get("title") or "").strip(),
            description=html_to_text(d.get("description") or ""),
            location=", ".join(dict.fromkeys(loc for loc in locations if loc)),
            skills=", ".join(s for s in skills if s),
            experience_text=experience(d),
            apply_url=external_url(d),
            applied=bool(d.get("isApplied")),
            active=d.get("activeJob", True) is not False and d.get("isJobActive", True) is not False
                   and str(d.get("status", 1)) == "1",
            walkin=_is_walkin(d),
        )


def experience(d: dict) -> str:
    """'0-2 Yrs' from Foundit's numbers. 0-0 is what copied (SCRAPPING) jobs carry when the
    source did not say, so it is left empty and the description decides."""
    low = (d.get("minimumExperience") or {}).get("years")
    high = (d.get("maximumExperience") or {}).get("years")
    if low in (None, "") or (not low and not high):
        return ""
    return f"{low}-{high} Yrs" if high not in (None, "") else f"{low}+ Yrs"


def external_url(d: dict) -> str | None:
    """The company-site link for jobs that are not applied for on Foundit, else None."""
    return d.get("redirectUrl") or d.get("applyUrl") or None


def _is_walkin(d: dict) -> bool:
    venue = d.get("walkInVenue") or {}
    return bool(venue.get("addresses")) if isinstance(venue, dict) else bool(venue)


def search_url(keyword: str, rules: SearchRules, locations: list[str], page_no: int = 1) -> str:
    """Search page URL, filtered to `search.experience_years` (0 = fresher jobs, as you asked).

    Tested 2026-10-24: without the filter Foundit returned 3-5, 4-8 and 7-10 year jobs;
    `experienceRanges=0~0` returned only 0-0 (fresher) jobs.
    """
    years = rules.experience_years
    params: dict[str, object] = {"query": keyword, "jobFreshness": rules.posted_within_days,
                                 "experienceRanges": f"{years}~{years}"}
    if locations:   # none: all of India
        params["locations"] = ",".join(locations)
    if page_no > 1:
        params["start"] = (page_no - 1) * RESULTS_PER_PAGE
    return f"{SRP}?{urlencode(params, quote_via=quote)}"


def parse_search(data: dict, srp_url: str) -> tuple[list[FounditJob], int]:
    """Jobs on one search page (ads in the list are skipped) and the total match count."""
    res = data.get("jobSearchResponse") or {}
    jobs = [FounditJob.from_search(raw, srp_url) for raw in res.get("data") or [] if raw.get("jobId")]
    total = ((res.get("meta") or {}).get("paging") or {}).get("total") or 0
    return jobs, int(total)


# --------------------------------------------------------- apply responses

@dataclass
class ApplyCheck:
    """What /middleware/canJobApply answered to a Quick Apply click."""
    kind: str        # applied | already_applied | questions | profile | multiple_profiles | login | unknown
    detail: str = ""
    questions: list[dict] | None = None


def read_can_apply(data: dict) -> ApplyCheck:
    status = int(data.get("canJobApplyStatus") or 0)
    resp = data.get("canJobApplyResponse") or {}
    if status == 200:
        result = resp.get("result") or resp
        action = ((result.get("nextActionRequired") or {}).get("actionType")) or ""
        if result.get("next") == "RESUME_UNAVAILABLE":
            return ApplyCheck("profile", "Foundit has no resume on your profile")
        return ApplyCheck("applied", action)
    if status == 401:
        return ApplyCheck("login", "not logged in")
    if status == 404:
        code = resp.get("errorCode") if isinstance(resp, dict) else resp
        return ApplyCheck("login" if code == "RESOURCE_NOT_FOUND" else "profile", str(code or "404"))
    if status == 400:
        if resp.get("errorCode") == "DUPLICATE_APPLY":
            return ApplyCheck("already_applied", resp.get("errorMessage") or "")
        if resp.get("errorCode") == "BAD_REQUEST":
            return ApplyCheck("login", resp.get("errorMessage") or "bad request")
        result = (resp.get("payload") or {}).get("result") or {}
        nxt = result.get("next") or ""
        if nxt == "SCREENING_QUESTIONNAIRE":
            return ApplyCheck("questions", questions=(result.get("screeningQuestionnaire") or {}).get("questions") or [])
        if nxt == "MULTIPLE_PROFILES":
            return ApplyCheck("multiple_profiles", "Foundit asks which of your profiles to use")
        if nxt == "INCOMPLETE_PROFILE":
            action = (result.get("nextActionRequired") or {}).get("actionType") or ""
            return ApplyCheck("profile", f"Foundit wants your profile completed first ({action})")
        return ApplyCheck("unknown", f"{resp.get('errorCode') or ''} {nxt}".strip())
    return ApplyCheck("unknown", f"status {status}")


def question_text(q: dict) -> str:
    """Plain text of a questionnaire question ("<b>Chennai</b>?" -> "Chennai?")."""
    text = " ".join(html_to_text(q.get("question") or "").split())
    return re.sub(r"\s+([?.,!:])", r"\1", text)


def is_text_question(q: dict) -> bool:
    return (q.get("type") or "").lower() in TEXT_QUESTION_TYPES


# ------------------------------------------------------------------- search

def _goto(page: Page, url: str) -> Response | None:
    """Opens a search page and returns its /middleware/jobsearch response (None if it never came)."""
    try:
        with page.expect_response(lambda r: SEARCH_API in r.url, timeout=40_000) as info:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        return info.value
    except PlaywrightTimeout:
        if is_blocked(page):
            raise BlockedError("Foundit returned Access Denied") from None
        return None
    except PlaywrightError as e:
        if "net::" in str(e):
            raise PageLoadError(str(e).splitlines()[0]) from None
        raise


def _search_page(page: Page, url: str) -> tuple[list[FounditJob], int] | None:
    resp = _goto(page, url)
    if resp is None or resp.status != 200:
        return None
    try:
        return parse_search(resp.json(), url)
    except (PlaywrightError, ValueError):
        return None


def search(page: Page, rules: SearchRules, max_pages: int = 2) -> Iterator[FounditJob]:
    """Yields each job once across all keywords: one search for your cities (no city filter when
    searching anywhere) and one for remote."""
    variants = ([rules.cities] if rules.cities or rules.anywhere else []) + ([[REMOTE]] if rules.remote else [])
    seen: set[str] = set()
    first = True
    for keyword in rules.keywords:
        for locations in variants:
            for page_no in range(1, max_pages + 1):
                # Every page load is spaced out, keyword changes included: back-to-back loads
                # are what makes Foundit answer "Access Denied".
                if not first:
                    pause((3, 7))
                first = False
                try:
                    found = _search_page(page, search_url(keyword, rules, locations, page_no))
                except PageLoadError as e:
                    print(f"  search page did not load ({e}); skipping it", flush=True)
                    break
                if not found:
                    break
                jobs, total = found
                new = [j for j in jobs if j.job_id not in seen]
                for job in new:
                    seen.add(job.job_id)
                    yield job
                if not new or page_no * RESULTS_PER_PAGE >= total:
                    break


# ------------------------------------------------------------- job details

def _card(page: Page, job_id: str) -> Locator:
    return page.locator(f'[id="{job_id}"]')


def _visible(locator: Locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except PlaywrightError:
        return False


def open_job(page: Page, job_id: str, srp_url: str, title: str = "", company: str = "") -> JobDetails | None:
    """Shows a job in the search page's side pane (needed to apply) and returns its details.

    Uses the current page when it already lists the job, else opens the search the job was
    found on, else searches for its title and company. None if the job is not listed any more.
    """
    details: list[Response] = []

    def on_response(r: Response) -> None:
        if DETAIL_API + job_id in r.url:
            details.append(r)

    page.on("response", on_response)
    try:
        if not _visible(_card(page, job_id)):
            fallback = f"{SRP}?{urlencode({'query': f'{title} {company}'.strip()}, quote_via=quote)}"
            for url in (srp_url, fallback):
                if url and _goto(page, url) is not None:
                    page.wait_for_timeout(2_000)
                    if _visible(_card(page, job_id)):
                        break
            else:
                return None
        if not details:   # the first card is shown without a click
            card_title = _card(page, job_id).locator('[id="jobCardTitle"]')
            (card_title if card_title.count() else _card(page, job_id)).first.click()
        deadline = time.monotonic() + 20
        while not any(r.status == 200 for r in details) and time.monotonic() < deadline:
            page.wait_for_timeout(500)
        ok = [r for r in details if r.status == 200]
        if not ok:
            return None
        data = ok[-1].json().get("jobDetailResponse") or {}
    except (PlaywrightError, ValueError):
        return None
    finally:
        page.remove_listener("response", on_response)
    if not data:
        return None
    result = JobDetails.from_api(data)
    _wait_for_pane(page, result.title)
    return result


def _pane(page: Page) -> Locator:
    return page.locator('[id="jdSection"]').first


def _wait_for_pane(page: Page, title: str, timeout_s: float = 8) -> bool:
    """Waits until the side pane shows `title` (it re-renders after the details arrive)."""
    want = " ".join(title.split()).lower()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            heading = _pane(page).get_by_role("heading", level=1).first
            if want and " ".join(heading.inner_text().split()).lower() == want:
                return True
        except PlaywrightError:
            pass
        page.wait_for_timeout(500)
    return False


# -------------------------------------------------------------------- apply

def save_debug(page: Page, reason: str) -> str:
    return _save_debug(page, "foundit", reason)


def _apply_button(page: Page) -> Locator | None:
    button = _pane(page).get_by_role("button", name=APPLY_BUTTON)
    return button.first if _visible(button) else None


def _button_text(button: Locator) -> str:
    try:
        return " ".join(button.inner_text().split())
    except PlaywrightError:
        return ""


def _applied(page: Page) -> bool:
    button = _apply_button(page)
    if button is not None and _button_text(button).lower().endswith("applied"):
        return True
    return _visible(page.get_by_text(SUCCESS_TEXT))


def _wait_for_applied(page: Page, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _applied(page):
            return True
        page.wait_for_timeout(1_000)
    return _applied(page)


def _reset(page: Page) -> None:
    """Reloads the search page after an application, so drawers and pop-ups Foundit opened
    (profile nudges, success banners) cannot cover the next job card."""
    try:
        page.reload(wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
    except PlaywrightError:
        pass


def apply(page: Page, book: AnswerBook, limits: Limits, seen_at: str, dry_run: bool = False) -> ApplyResult:
    """Applies to the job shown in the side pane (see open_job). Never guesses an answer."""
    if reason := detect_challenge(page):
        if not wait_for_human(page, f"Foundit shows a {reason}", limits.challenge_timeout_sec):
            return ApplyResult("failed", "CAPTCHA/security check not solved in time")
    button = _apply_button(page)
    if button is None:
        return ApplyResult("failed", f"no Apply button ({save_debug(page, 'no apply button')})")
    label = _button_text(button).lower()
    if label.endswith("applied"):
        return ApplyResult("already_applied")
    if label.endswith("apply now"):
        return ApplyResult("company_site")
    if dry_run:
        return ApplyResult("dry_run_ok", "Quick Apply button found; not clicked")

    pause(limits.action_delay_sec)
    try:
        with page.expect_response(lambda r: CAN_APPLY_API in r.url, timeout=30_000) as info:
            button.click()
        check = read_can_apply(info.value.json())
    except PlaywrightTimeout:
        if _wait_for_applied(page, 10):
            return ApplyResult("applied")
        return ApplyResult("failed", f"no answer after clicking Quick Apply ({save_debug(page, 'no apply response')})")
    except ValueError:
        check = ApplyCheck("unknown", "unreadable apply response")

    if check.kind == "applied":
        # A 200 means Foundit has sent the application (it then lists it under "Applied jobs").
        # With nextActionRequired (e.g. VERIFICATION) it also slides in a "complete your
        # profile" drawer instead of turning the button into "Applied"; that drawer is
        # only a nudge, so it is not waited on. Reloading clears it for the next job.
        confirmed = _wait_for_applied(page, 5 if check.detail else 15)
        _reset(page)
        return ApplyResult("applied", "" if confirmed else f"sent; Foundit showed a {check.detail} prompt")
    if check.kind == "already_applied":
        return ApplyResult("already_applied", check.detail)
    if check.kind == "questions":
        return _answer_questions(page, check.questions or [], book, limits, seen_at)
    detail = save_debug(page, f"apply {check.kind}")
    _reset(page)
    return ApplyResult("failed", f"{check.detail or check.kind} ({detail})")


def _answer_questions(page: Page, questions: list[dict], book: AnswerBook, limits: Limits,
                      seen_at: str) -> ApplyResult:
    """Fills the "Screen Questionnaire" and submits it. Each question is answered from the
    AnswerBook; the first one without an answer is recorded and the job is skipped."""
    submit = page.get_by_role("button", name="Submit", exact=True)
    deadline = time.monotonic() + 10
    while not _visible(submit) and time.monotonic() < deadline:
        page.wait_for_timeout(500)
    if not _visible(submit):
        return ApplyResult("failed", f"questionnaire did not open ({save_debug(page, 'no questionnaire')})")

    filled: list[tuple[str, str, str]] = []
    for i, q in enumerate(questions):
        text = question_text(q)
        if is_text_question(q):
            answer = book.answer(text, numeric=bool(NUMERIC_HINT.search(text)))
            options = None
        else:
            options = ["Yes", "No"]
            answer = book.answer(text, options)
        if answer is None:
            book.record_unknown(text, options, seen_at)
            _reset(page)
            return ApplyResult("needs_answers", question=text, filled=filled)
        print(f"    Q: {text}\n    A: {answer.value}  (from {answer.source})", flush=True)
        pause(limits.action_delay_sec)
        if options is None:
            page.locator(f'textarea[name="{i}"]').first.fill(answer.value[:MAX_ANSWER_CHARS])
        else:
            # The radio inputs are hidden behind styled icons; a click event selects them.
            page.locator(f'input[id="{i}{answer.value.lower()}"]').first.dispatch_event("click")
        filled.append((text, answer.value, answer.source))

    pause(limits.action_delay_sec)
    try:
        with page.expect_response(lambda r: APPLY_API in r.url, timeout=30_000):
            submit.first.click()
    except PlaywrightTimeout:
        pass   # confirmation below decides
    if _wait_for_applied(page, 20):
        _reset(page)
        return ApplyResult("applied", "answered the questionnaire", filled=filled)
    if _visible(page.get_by_text("Please answer all questions to apply")):
        detail = save_debug(page, "questionnaire not accepted")
        _reset(page)
        return ApplyResult("failed", f"questionnaire answers not accepted ({detail})", filled=filled)
    detail = save_debug(page, "no confirmation after questionnaire")
    _reset(page)
    return ApplyResult("failed", f"no confirmation after the questionnaire ({detail})", filled=filled)
