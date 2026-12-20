"""LinkedIn: search via the public job listing, apply with Easy Apply.

Search and job details come from LinkedIn's public (jobs-guest) pages, which
honour location, Easy Apply and date filters and carry stable job IDs. The
logged-in jobs UI uses scrambled class names and drops filters, so it is only
used for the Easy Apply form itself, which is driven by accessible labels.
"""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from typing import Iterator
from urllib.parse import urlencode

from playwright.sync_api import Error as PlaywrightError, Locator, Page

from . import ApplyResult, save_debug as _save_debug
from .. import forms
from ..answers import AnswerBook
from ..browser import detect_challenge, wait_for_human
from ..config import Limits, Profile, SearchRules
from ..pacing import pause
from .naukri import html_to_text

GUEST_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
GUEST_JOB = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
JOB_VIEW = "https://www.linkedin.com/jobs/view/{}/"
PAGE_SIZE = 10
REMOTE = "2"            # f_WT work-type code for remote
ENTRY_LEVELS = "1,2"    # f_E: internship, entry level

EASY_APPLY = re.compile(r"^Easy Apply to", re.I)
EXTERNAL_APPLY = re.compile(r"^Apply( to .+)?( on company website)?$", re.I)
ALREADY_APPLIED = re.compile(r"^Applied \d+ \w+ ago$|^Application submitted|^Applied on ", re.I)
CLOSED = re.compile(r"^No longer accepting applications", re.I)
CONTINUE_APPLYING = re.compile(r"continue applying", re.I)
SENT = re.compile(r"application (was )?sent|your application was sent|application submitted", re.I)
NEXT_BUTTONS = ("Next", "Review", "Continue", "Continue to next step", "Review your application")
ERROR_TEXT = re.compile(r"required|enter a|please|invalid|must be|whole number|decimal", re.I)
PROGRESS = re.compile(r"\d+/\d+ pages|\d+%")
MAX_STEPS = 12


class RateLimited(RuntimeError):
    pass


def _get(page: Page, url: str, what: str):
    """GET through the browser session. A dropped connection ends this search like a rate limit
    (the cycle goes on with what it has) instead of crashing it. Only the error's first line is kept:
    Playwright's call log lists the request headers, session cookie included, which must not reach the logs."""
    try:
        return page.request.get(url)
    except PlaywrightError as e:
        raise RateLimited(f"LinkedIn {what} request failed ({str(e).splitlines()[0][:120]})") from None


@dataclass
class LinkedInJob:
    job_id: str
    title: str
    company: str
    location: str
    url: str
    posted: str = ""


@dataclass
class JobDetails:
    description: str
    seniority: str = ""
    employment_type: str = ""


# ------------------------------------------------------------------- search

def _text(s: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def parse_search(page_html: str) -> list[LinkedInJob]:
    jobs = []
    for card in page_html.split("<li")[1:]:
        job_id = re.search(r"urn:li:jobPosting:(\d+)", card)
        title = re.search(r'class="base-search-card__title"[^>]*>(.*?)</h3>', card, re.S)
        if not job_id or not title:
            continue
        company = re.search(r'class="base-search-card__subtitle"[^>]*>(.*?)</h4>', card, re.S)
        location = re.search(r'class="job-search-card__location"[^>]*>(.*?)</span>', card, re.S)
        posted = re.search(r'<time[^>]*datetime="([^"]+)"', card)
        jobs.append(LinkedInJob(
            job_id=job_id.group(1), title=_text(title.group(1)),
            company=_text(company.group(1)) if company else "",
            location=_text(location.group(1)) if location else "",
            url=JOB_VIEW.format(job_id.group(1)), posted=posted.group(1) if posted else ""))
    return jobs


def search_params(keyword: str, location: str, remote: bool, rules: SearchRules, start: int) -> dict:
    params = {"keywords": keyword, "location": location, "f_AL": "true", "f_E": ENTRY_LEVELS,
              "f_TPR": f"r{rules.posted_within_days * 86400}", "start": start}
    if remote:
        params["f_WT"] = REMOTE
    return params


# LinkedIn runs one search per city, so names that repeat another search are dropped:
# spellings of the same city, and "anywhere" places the India-wide remote search already covers.
_SAME_CITY = {"bangalore": "bengaluru", "gurugram": "gurgaon", "new delhi": "delhi ncr", "delhi": "delhi ncr"}
_COVERED_BY_REMOTE = {"remote", "work from home", "wfh", "anywhere in india", "pan india"}


def linkedin_cities(locations: list[str]) -> list[str]:
    out, seen = [], set()
    for loc in locations:
        key = _SAME_CITY.get(loc.strip().lower(), loc.strip().lower())
        if key in _COVERED_BY_REMOTE or key in seen:
            continue
        seen.add(key)
        out.append(loc.strip())
    return out


def search(page: Page, rules: SearchRules, max_pages: int = 2) -> Iterator[LinkedInJob]:
    """Yields each Easy Apply job once: one search per city, plus one India-wide remote search."""
    variants = [("India", False)] if rules.anywhere else \
               [(f"{city}, India", False) for city in linkedin_cities(rules.cities)]
    if rules.remote:
        variants.append(("India", True))
    seen: set[str] = set()
    for keyword in rules.keywords:
        for location, remote in variants:
            for page_no in range(max_pages):
                resp = _get(page, f"{GUEST_SEARCH}?{urlencode(search_params(keyword, location, remote, rules, page_no * PAGE_SIZE))}", "search")
                if resp.status == 429:
                    raise RateLimited("LinkedIn is rate-limiting searches; try again later")
                if not resp.ok:
                    break
                found = parse_search(resp.text())
                new = [j for j in found if j.job_id not in seen]
                for job in new:
                    seen.add(job.job_id)
                    yield job
                if len(found) < PAGE_SIZE or not new:
                    break
                pause((1.5, 3.5))


def parse_details(page_html: str) -> JobDetails:
    criteria = dict(
        (_text(k), _text(v)) for k, v in re.findall(
            r'description__job-criteria-subheader[^>]*>(.*?)</h3>.*?description__job-criteria-text[^>]*>(.*?)</span>',
            page_html, re.S))
    desc = re.search(r'show-more-less-html__markup[^>]*>(.*?)</section>', page_html, re.S)
    return JobDetails(description=html_to_text(desc.group(1)) if desc else "",
                      seniority=criteria.get("Seniority level", ""),
                      employment_type=criteria.get("Employment type", ""))


def fetch_details(page: Page, job_id: str) -> JobDetails | None:
    resp = _get(page, GUEST_JOB.format(job_id), "job page")
    if resp.status == 429:
        raise RateLimited("LinkedIn is rate-limiting job pages; try again later")
    return parse_details(resp.text()) if resp.ok else None


# -------------------------------------------------------------------- apply

def save_debug(page: Page, reason: str) -> str:
    return _save_debug(page, "linkedin", reason)


def _visible(locator: Locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except PlaywrightError:
        return False


def _button(container: Locator | Page, names: tuple[str, ...]) -> Locator | None:
    for name in names:
        b = container.get_by_role("button", name=name, exact=True)
        if _visible(b):
            return b.first
    return None


def _click(locator: Locator) -> None:
    """Clicks; if a busy LinkedIn page stalls the mouse event, clicks through the DOM instead."""
    try:
        locator.click(timeout=10_000)
    except PlaywrightError:
        locator.evaluate("el => el.click()")


def _progress_of(text: str) -> str:
    m = PROGRESS.search(text)
    return m.group(0) if m else ""


def _progress(dialog: Locator) -> str:
    return _progress_of(dialog.inner_text())


def _errors(dialog: Locator) -> list[str]:
    texts = []
    for el in dialog.locator("[role=alert], [data-testid*='helper-text'], [id$='-error'], [class*='error']").all():
        try:
            t = el.inner_text().strip()
            if t and el.is_visible() and ERROR_TEXT.search(t) and t not in texts:
                texts.append(t)
        except PlaywrightError:
            continue
    return texts


def _discard(page: Page) -> None:
    """Closes the Easy Apply form without sending; declines saving a draft."""
    try:
        dismiss = page.get_by_role("button", name="Dismiss")
        if _visible(dismiss):
            _click(dismiss.first)
            page.wait_for_timeout(1_500)
        discard = page.get_by_role("button", name="Discard")
        if _visible(discard):
            _click(discard.first)
            page.wait_for_timeout(1_000)
    except PlaywrightError:
        pass


def _choose_resume(page: Page, dialog: Locator, profile: Profile, dry_run: bool) -> str | None:
    """Selects your current resume (by exact file name), uploading it once if LinkedIn lacks it.

    Returns a note for the log, or None when this step has no resume picker.
    """
    upload = dialog.locator("input[type=file]")
    if not upload.count() or "resume" not in dialog.inner_text().lower():
        return None
    name = profile.resume_file.name
    card = dialog.get_by_text(name, exact=True)
    if not _visible(card):
        if dry_run:
            return f"would upload {name} (not on LinkedIn yet)"
        upload.first.set_input_files(str(profile.resume_file))
        card.first.wait_for(state="visible", timeout=30_000)
    # Select the radio in the same resume card as the file name.
    selected = card.first.evaluate("""el => {
        let node = el;
        for (let i = 0; i < 8 && node; i++, node = node.parentElement) {
          const radio = node.querySelector('input[type=radio], [role=radio]');
          if (radio) {
            const on = radio.matches('input') ? radio.checked : radio.getAttribute('aria-checked') === 'true';
            if (!on) radio.click();
            return true;
          }
        }
        return false;
    }""")
    return f"resume: {name}" if selected else f"resume: {name} (could not select it; LinkedIn's default kept)"


def _untick_follow(dialog: Locator) -> None:
    try:
        follow = dialog.get_by_label(re.compile(r"^Follow ", re.I))
        if follow.count() and follow.first.is_checked():
            follow.first.set_checked(False)
    except PlaywrightError:
        pass


def _open_form(page: Page, dialog: Locator, timeout_s: float = 20) -> bool:
    """Waits for the Easy Apply form, clicking through the "Job search safety reminder" if shown."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        proceed = page.get_by_role("button", name=CONTINUE_APPLYING)
        if not _visible(proceed):
            proceed = page.get_by_role("link", name=CONTINUE_APPLYING)
        if _visible(proceed):
            _click(proceed.first)
            continue
        if _form_ready(dialog):
            return True
    return False


def _form_ready(dialog: Locator) -> bool:
    """True once a page of the form has loaded (it shows a spinner first)."""
    return _visible(dialog) and _button(dialog, ("Submit application", "Submit", *NEXT_BUTTONS)) is not None


def _confirm_sent(page: Page, timeout_s: float = 20) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        if _visible(page.get_by_text(SENT)) or _visible(page.get_by_text(ALREADY_APPLIED)):
            return True
    return False


def apply(page: Page, url: str, book: AnswerBook, profile: Profile, limits: Limits,
          seen_at: str, dry_run: bool = False, trace: bool = False) -> ApplyResult:
    response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    if response is not None and response.status == 429:
        raise RateLimited("LinkedIn is rate-limiting job pages; try again later")
    page.wait_for_timeout(4_000)
    if reason := detect_challenge(page):
        if not wait_for_human(page, f"LinkedIn shows a {reason}", limits.challenge_timeout_sec):
            return ApplyResult("failed", "CAPTCHA/security check not solved in time")
    easy = page.get_by_role("button", name=EASY_APPLY)
    external = page.get_by_role("button", name=EXTERNAL_APPLY)
    deadline = time.monotonic() + 15   # the top card renders a few seconds after the page loads
    while time.monotonic() < deadline and not any(
            _visible(x) for x in (easy, external, page.get_by_text(ALREADY_APPLIED), page.get_by_text(CLOSED))):
        page.wait_for_timeout(1_000)
    if _visible(page.get_by_text(ALREADY_APPLIED)):
        return ApplyResult("already_applied")
    if _visible(page.get_by_text(CLOSED)):
        return ApplyResult("closed", "no longer accepting applications")
    if not _visible(easy):
        if _visible(page.get_by_role("button", name=EXTERNAL_APPLY)) or _visible(page.get_by_role("link", name=EXTERNAL_APPLY)):
            return ApplyResult("company_site")
        return ApplyResult("failed", f"no Easy Apply button ({save_debug(page, 'no easy apply')})")

    pause(limits.action_delay_sec)
    _click(easy.first)
    dialog = page.get_by_role("dialog").filter(has=page.get_by_role("button", name="Dismiss")).first
    if not _open_form(page, dialog):
        detail = save_debug(page, "no form")
        _discard(page)
        return ApplyResult("failed", f"Easy Apply form did not open ({detail})")

    filled: list[tuple[str, str, str]] = []
    whole_numbers = False   # switched on if LinkedIn rejects "0.5" for a years field
    numbers_only = False    # switched on if LinkedIn rejects "No" in a number-only box
    stuck = 0               # Next pressed but the page did not change and showed no error
    for step in range(MAX_STEPS):
        deadline = time.monotonic() + 15
        page.wait_for_timeout(1_000)
        while not _form_ready(dialog) and time.monotonic() < deadline:   # pages load with a spinner
            page.wait_for_timeout(1_000)
        if trace:
            print(f"    step {step} [{_progress(dialog)}]", flush=True)

        if note := _choose_resume(page, dialog, profile, dry_run):
            filled.append(("Resume", note, "profile.resume_path"))

        submit = _button(dialog, ("Submit application", "Submit"))
        if submit:
            _untick_follow(dialog)
            if dry_run:
                _discard(page)
                return ApplyResult("dry_run_ok", "reached Submit; discarded", filled=filled)
            pause(limits.action_delay_sec)
            _click(submit)
            if _confirm_sent(page):
                done = _button(page, ("Done", "Dismiss"))
                if done:
                    _click(done)
                return ApplyResult("applied", filled=filled)
            return ApplyResult("failed", f"no confirmation after Submit ({save_debug(page, 'no confirmation')})",
                               filled=filled)

        result = forms.fill(page, dialog, book, skip=("file",), whole_numbers=whole_numbers,
                            numbers_only=numbers_only)
        filled += result.filled
        if trace:
            for q, a, src in result.filled:
                print(f"      {q[:70]} -> {a}  ({src})", flush=True)
        if result.captcha:
            _discard(page)
            return ApplyResult("failed", "the form has a CAPTCHA box; apply yourself", filled=filled)
        if not result.ok:
            question = result.record_unknowns(book, seen_at)   # all of them, so one retry can finish
            _discard(page)
            return ApplyResult("needs_answers", question=question, filled=filled)

        nxt = _button(dialog, NEXT_BUTTONS)
        if not nxt:
            detail = save_debug(page, "no next button")
            _discard(page)
            return ApplyResult("failed", f"no Next/Review/Submit button ({detail})", filled=filled)
        before = dialog.inner_text()
        pause(limits.action_delay_sec)
        _click(nxt)
        page.wait_for_timeout(1_500)
        if _progress(dialog) == _progress_of(before) and (errors := _errors(dialog)):
            if not whole_numbers and any("whole number" in e.lower() for e in errors):
                whole_numbers = True   # the next pass refills with rounded numbers
                filled.append(("(years fields)", "rounded to whole numbers", "LinkedIn validation"))
                continue
            # LinkedIn now says only "Invalid input" for "0.5", "No" or "3 LPA" in a number box,
            # so one retry switches on both fixes.
            if not (numbers_only and whole_numbers) and \
                    any(e.lower().startswith(("invalid input", "enter a")) for e in errors):
                numbers_only = whole_numbers = True   # the next pass writes whole numbers, Yes/No as 1/0
                filled.append(("(number boxes)", "whole numbers, Yes/No as 1/0", "LinkedIn validation"))
                continue
            detail = save_debug(page, "form errors")
            _discard(page)
            return ApplyResult("failed", f"form not accepted: {'; '.join(errors)[:150]} ({detail})", filled=filled)
        stuck = stuck + 1 if dialog.inner_text() == before else 0
        if stuck >= 2:
            detail = save_debug(page, "page did not advance")
            _discard(page)
            return ApplyResult("failed", f"page did not advance after Next ({detail})", filled=filled)
    _discard(page)
    return ApplyResult("failed", f"more than {MAX_STEPS} steps ({save_debug(page, 'too many steps')})", filled=filled)
