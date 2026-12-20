"""Indeed India: search, read job pages, and apply with Indeed Apply ("Easily apply").

Search results come from the JSON Indeed embeds in its search page
(window.mosaic.providerData["mosaic-provider-jobcards"]) and job details from
the job page's window._initialData, which is steadier than the page layout.
Indeed Apply (smartapply.indeed.com) is a multi-page form, driven like
LinkedIn's Easy Apply: by accessible labels, one Continue at a time.

in.indeed.com sits behind Cloudflare. When it shows its "Additional
Verification Required" check, the bot waits for you (wait_for_human) and
otherwise stops the run; it never touches the check itself.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Iterator
from urllib.parse import urlencode

from playwright.sync_api import (BrowserContext, Error as PlaywrightError, Locator, Page,
                                 TimeoutError as PlaywrightTimeout)

from . import ApplyResult, save_debug as _save_debug
from .. import forms
from ..answers import AnswerBook
from ..browser import detect_challenge, wait_for_human
from ..config import Limits, Profile, SearchRules
from ..pacing import pause
from .naukri import html_to_text

BASE = "https://in.indeed.com"
SEARCH = f"{BASE}/jobs"
VIEW_JOB = f"{BASE}/viewjob?jk={{}}"
MY_JOBS_APPLIED = "https://myjobs.indeed.com/applied"
EASILY_APPLY = "0kf:attr(DSQF7);"   # sc= filter code behind the "Easily apply" chip
PAGE_STEP = 10                       # Indeed's start= moves in tens, whatever the page size

JOBCARDS_JS = "() => { try { return window.mosaic.providerData['mosaic-provider-jobcards'] || null } catch (e) { return null } }"
INITIAL_DATA_JS = "() => window._initialData || null"

CHALLENGE_TITLE = re.compile(r"^(just a moment|security check|attention required)", re.I)
CHALLENGE_TEXT = re.compile(r"additional verification required|verify you are human", re.I)
INDEED_APPLY = re.compile(r"^Apply now", re.I)
EXTERNAL_APPLY = re.compile(r"^Apply on company site|^Apply on employer site", re.I)
ALREADY_APPLIED = re.compile(r"^Applied$|^You applied|^Application submitted|^Applied on ", re.I)
EXPIRED = re.compile(r"this job has expired|job (is )?no longer available|no longer accepting applications", re.I)
SENT = re.compile(r"application (has been|was) (submitted|sent)|your application has been submitted|"
                  r"you've applied|you have applied", re.I)
SUBMIT_BUTTONS = ("Submit your application", "Submit application", "Submit")
NEXT_BUTTONS = ("Continue", "Review your application", "Continue to review", "Apply anyway",
                "Continue applying", "Next")
ERROR_TEXT = re.compile(r"required|enter a|please|invalid|must be|answer this|select an option|too long", re.I)
RESUME_STEP = re.compile(r"add a (cv|resume)|upload a (cv|resume)|(cv|resume) for the employer|select a (cv|resume)", re.I)
MAX_STEPS = 14


class RateLimited(RuntimeError):
    pass


class Blocked(RuntimeError):
    """Cloudflare's human check was shown and not cleared; nothing more can be done this run."""


class PageLoadError(RuntimeError):
    """The page could not be reached (no internet, DNS failure, ...). Worth retrying later."""


@dataclass
class IndeedJob:
    job_id: str           # Indeed's jobkey
    title: str
    company: str
    location: str
    url: str
    indeed_apply: bool = False
    remote: bool = False
    snippet: str = ""
    posted: str = ""
    external_url: str = ""


@dataclass
class JobDetails:
    description: str
    job_type: str = ""
    location: str = ""
    indeed_apply: bool | None = None   # None when the page data does not say
    expired: bool = False


# ------------------------------------------------------------------ parsing

def extract_assignment(page_html: str, marker: str) -> dict | None:
    """Reads the JSON object assigned right after `marker` in a page's script, e.g.
    window.mosaic.providerData["mosaic-provider-jobcards"]={...};"""
    at = page_html.find(marker)
    if at < 0:
        return None
    start = page_html.find("{", at + len(marker))
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(page_html, start)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _find(data, key: str):
    """First value stored under `key` anywhere in nested dicts/lists (Indeed moves fields around)."""
    stack = [data]
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            if key in node and node[key] not in (None, "", [], {}):
                return node[key]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _job_results(data: dict) -> list[dict]:
    results = _find(data, "results")
    return [r for r in results if isinstance(r, dict) and r.get("jobkey")] if isinstance(results, list) else []


def parse_jobcards(data: dict | None) -> list[IndeedJob]:
    jobs = []
    for raw in _job_results(data or {}):
        jobkey = str(raw["jobkey"])
        location = raw.get("formattedLocation") or raw.get("jobLocationCity") or ""
        remote = bool(raw.get("remoteLocation")) or "remote" in location.lower()
        jobs.append(IndeedJob(
            job_id=jobkey,
            title=html_to_text(raw.get("displayTitle") or raw.get("title") or ""),
            company=html_to_text(raw.get("company") or raw.get("truncatedCompany") or ""),
            location=location,
            url=VIEW_JOB.format(jobkey),
            indeed_apply=bool(raw.get("indeedApplyable") or raw.get("indeedApplyEnabled")),
            remote=remote,
            snippet=html_to_text(raw.get("snippet") or ""),
            posted=raw.get("formattedRelativeTime") or "",
            external_url=raw.get("thirdPartyApplyUrl") or "",
        ))
    return jobs


def parse_details(data: dict | None) -> JobDetails:
    """Job details from a job page's window._initialData."""
    data = data or {}
    desc = _find(data, "sanitizedJobDescription")
    if isinstance(desc, dict):
        desc = desc.get("content") or desc.get("text") or ""
    job_type = _find(data, "jobType")
    if isinstance(job_type, list):
        job_type = ", ".join(str(t) for t in job_type)
    header = _find(data, "jobInfoHeaderModel") or {}
    location = (header.get("formattedLocation") or header.get("jobLocation") or "") if isinstance(header, dict) else ""
    indeed_apply = None
    if _find(data, "indeedApplyButtonContainer") is not None:
        indeed_apply = True
    elif _find(data, "applyButtonLinkModel") is not None:
        indeed_apply = False
    info = _find(data, "jobInfoModel") or {}
    expired = bool(info.get("expired")) if isinstance(info, dict) else False
    return JobDetails(description=html_to_text(desc or ""), job_type=str(job_type or ""),
                      location=str(location), indeed_apply=indeed_apply, expired=expired)


def search_params(keyword: str, location: str, rules: SearchRules, start: int,
                  easily_apply: bool = True) -> dict:
    params = {"q": keyword, "l": location, "fromage": rules.posted_within_days}
    if rules.experience_years <= 1:
        params["explvl"] = "ENTRY_LEVEL"   # Indeed's experience filter: entry level only
    if easily_apply:
        params["sc"] = EASILY_APPLY
    if start:
        params["start"] = start
    return params


def search_url(keyword: str, location: str, rules: SearchRules, start: int = 0) -> str:
    return f"{SEARCH}?{urlencode(search_params(keyword, location, rules, start))}"


def is_challenge(title: str, text: str) -> bool:
    """True for Cloudflare's interstitial ("Just a moment...", "Additional Verification Required")."""
    return bool(CHALLENGE_TITLE.search(title.strip()) or CHALLENGE_TEXT.search(text[:2_000]))


def applied_job_keys(page_html: str) -> list[str]:
    """Jobkeys linked from the My jobs > Applied page."""
    return list(dict.fromkeys(re.findall(r"viewjob\?jk=([0-9a-f]{16})", page_html)))


# ---------------------------------------------------------------- browsing

def save_debug(page: Page, reason: str) -> str:
    return _save_debug(page, "indeed", reason)


def _visible(locator: Locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except PlaywrightError:
        return False


def _on_challenge(page: Page) -> bool:
    try:
        return is_challenge(page.title(), page.locator("body").inner_text(timeout=5_000))
    except PlaywrightError:
        return False


def _reject_cookies(page: Page) -> None:
    """Declines non-essential cookies when the banner shows."""
    reject = page.get_by_role("button", name="Reject All", exact=True)
    if _visible(reject):
        try:
            reject.first.click()
        except PlaywrightError:
            pass


def _goto(page: Page, url: str, limits: Limits) -> None:
    """Opens an in.indeed.com page; raises RateLimited, PageLoadError or Blocked when it cannot."""
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    except PlaywrightTimeout:
        response = None   # Cloudflare's interstitial can stall the load event; checked below
    except PlaywrightError as e:
        if "net::" in str(e):
            raise PageLoadError(str(e).splitlines()[0]) from None
        raise
    if response is not None and response.status == 429:
        raise RateLimited("Indeed is rate-limiting pages; try again later")
    page.wait_for_timeout(3_000)
    if _on_challenge(page):
        if not wait_for_human(page, "Indeed shows a Cloudflare human check", limits.challenge_timeout_sec,
                              done=lambda: not _on_challenge(page)):
            raise Blocked("Indeed's Cloudflare check was not cleared")
    _reject_cookies(page)


def _read_jobcards(page: Page) -> dict | None:
    data = page.evaluate(JOBCARDS_JS)
    if not data:
        data = extract_assignment(page.content(), 'window.mosaic.providerData["mosaic-provider-jobcards"]')
    return data


def search(page: Page, rules: SearchRules, limits: Limits, max_pages: int = 2) -> Iterator[IndeedJob]:
    """Yields each "Easily apply" job once: one search per city, plus one for remote jobs."""
    locations = (["India"] if rules.anywhere else rules.cities) + (["Remote"] if rules.remote else [])
    seen: set[str] = set()
    for keyword in rules.keywords:
        for location in locations:
            for page_no in range(max_pages):
                try:
                    _goto(page, search_url(keyword, location, rules, page_no * PAGE_STEP), limits)
                except PageLoadError as e:
                    print(f"  search page did not load ({e}); skipping it", flush=True)
                    break
                found = parse_jobcards(_read_jobcards(page))
                new = [j for j in found if j.job_id not in seen]
                for job in new:
                    seen.add(job.job_id)
                    yield job
                if not new or len(found) < PAGE_STEP:
                    break
                pause((3, 7))
            pause((3, 7))   # searches are kept slow: Cloudflare watches the rate


def open_job(page: Page, url: str, limits: Limits) -> JobDetails | None:
    """Opens a job page (needed to apply) and returns its details."""
    _goto(page, url, limits)
    details = parse_details(page.evaluate(INITIAL_DATA_JS))
    if not details.description:
        body = page.locator("#jobDescriptionText")
        if _visible(body):
            details.description = body.first.inner_text().strip()
    if _visible(page.get_by_text(EXPIRED)):
        details.expired = True
    if not details.description and not details.expired:
        return None
    return details


def applied_on_indeed(page: Page) -> list[str]:
    """Jobkeys listed under My jobs > Applied (to confirm applications)."""
    page.goto(MY_JOBS_APPLIED, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(4_000)
    return applied_job_keys(page.content())


# -------------------------------------------------------------------- apply

def _button(container: Locator | Page, names: tuple[str, ...]) -> Locator | None:
    for name in names:
        b = container.get_by_role("button", name=name, exact=True)
        if _visible(b):
            return b.first
    return None


def _errors(container: Locator) -> list[str]:
    texts = []
    for el in container.locator("[role=alert], [id*='error' i], [class*='error' i], [aria-live]").all():
        try:
            t = el.inner_text().strip()
            if t and el.is_visible() and ERROR_TEXT.search(t) and t not in texts:
                texts.append(t)
        except PlaywrightError:
            continue
    return texts


def _form_ready(form: Page) -> bool:
    return _button(form, (*SUBMIT_BUTTONS, *NEXT_BUTTONS)) is not None


def _open_form(page: Page, button: Locator) -> Page | None:
    """Clicks "Apply now" and returns the page holding Indeed Apply (a new tab or this one)."""
    context: BrowserContext = page.context
    try:
        with context.expect_page(timeout=8_000) as popup:
            button.click()
        form = popup.value
    except PlaywrightTimeout:
        form = page
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        form.wait_for_timeout(1_000)
        if "smartapply.indeed.com" in form.url and _form_ready(form):
            return form
    return form if _form_ready(form) else None


def _close_form(page: Page, form: Page | None) -> None:
    """Leaves the form without sending (Indeed keeps a draft; it is never submitted)."""
    try:
        if form is not None and form is not page:
            form.close()
        elif form is not None and "smartapply.indeed.com" in form.url:
            form.goto("about:blank")
    except PlaywrightError:
        pass


def _choose_resume(form: Page, container: Locator, profile: Profile, dry_run: bool) -> str | None:
    """Selects your current resume (by file name); uploads it only if Indeed has no resume at all.

    Returns a note for the log, or None when this step has no resume picker.
    """
    text = container.inner_text()
    if not RESUME_STEP.search(text) and "/resume" not in form.url:
        return None
    name = profile.resume_file.name
    card = container.get_by_text(re.compile(re.escape(profile.resume_file.stem), re.I))
    options = container.locator("input[type=radio], [role=radio]")
    if not _visible(card):
        if options.count():
            return f"resume: kept Indeed's selected resume ({name} not on Indeed)"
        upload = container.locator("input[type=file]")
        if not upload.count():
            return f"resume: no resume picker found for {name}"
        if dry_run:
            return f"would upload {name} (Indeed has no resume)"
        upload.first.set_input_files(str(profile.resume_file))
        card.first.wait_for(state="visible", timeout=30_000)
    selected = card.first.evaluate("""el => {
        let node = el;
        for (let i = 0; i < 8 && node; i++, node = node.parentElement) {
          const radio = node.querySelector('input[type=radio], [role=radio]');
          if (radio) {
            const on = radio.matches('input') ? radio.checked : radio.getAttribute('aria-checked') === 'true';
            if (!on) (radio.matches('input') && radio.labels && radio.labels[0] ? radio.labels[0] : radio).click();
            return true;
          }
        }
        return false;
    }""")
    return f"resume: {name}" if selected else f"resume: {name} (Indeed's single resume)"


def _confirm_sent(form: Page, timeout_s: float = 25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        form.wait_for_timeout(1_000)
        try:
            if "post-apply" in form.url or _visible(form.get_by_text(SENT)):
                return True
        except PlaywrightError:
            continue
    return False


def apply(page: Page, book: AnswerBook, profile: Profile, limits: Limits, seen_at: str,
          dry_run: bool = False, trace: bool = False) -> ApplyResult:
    """Applies to the job open in `page` (see open_job) through Indeed Apply."""
    if _visible(page.get_by_role("button", name=ALREADY_APPLIED)) or _visible(page.get_by_text(ALREADY_APPLIED)):
        return ApplyResult("already_applied")
    if _visible(page.get_by_text(EXPIRED)):
        return ApplyResult("closed", "job expired on Indeed")
    easy = page.get_by_role("button", name=INDEED_APPLY)
    if not _visible(easy):
        easy = page.locator("#indeedApplyButton")
    if not _visible(easy):
        if _visible(page.get_by_role("button", name=EXTERNAL_APPLY)) or _visible(page.get_by_role("link", name=EXTERNAL_APPLY)):
            return ApplyResult("company_site")
        return ApplyResult("failed", f"no Apply now button ({save_debug(page, 'no apply button')})")

    pause(limits.action_delay_sec)
    form = _open_form(page, easy.first)
    if form is None:
        detail = save_debug(page, "no form")
        _close_form(page, page.context.pages[-1] if len(page.context.pages) > 1 else None)
        return ApplyResult("failed", f"Indeed Apply form did not open ({detail})")

    filled: list[tuple[str, str, str]] = []
    stuck = 0   # Continue pressed but the page did not change and showed no error
    for step in range(MAX_STEPS):
        deadline = time.monotonic() + 20
        form.wait_for_timeout(1_000)
        while not _form_ready(form) and time.monotonic() < deadline:   # each page loads separately
            form.wait_for_timeout(1_000)
        if reason := detect_challenge(form):
            if not wait_for_human(form, f"Indeed Apply shows a {reason}", limits.challenge_timeout_sec):
                _close_form(page, form)
                return ApplyResult("failed", "CAPTCHA/security check not solved in time", filled=filled)
        main = form.locator("main")
        container = main.first if _visible(main) else form.locator("body")
        if trace:
            print(f"    step {step} [{form.url.split('?')[0][-50:]}]", flush=True)

        if note := _choose_resume(form, container, profile, dry_run):
            filled.append(("Resume", note, "profile.resume_path"))

        submit = _button(form, SUBMIT_BUTTONS)
        if submit:
            if dry_run:
                _close_form(page, form)
                return ApplyResult("dry_run_ok", "reached Submit; closed without sending", filled=filled)
            pause(limits.action_delay_sec)
            submit.click()
            if _confirm_sent(form):
                _close_form(page, form)
                return ApplyResult("applied", filled=filled)
            detail = save_debug(form, "no confirmation")
            return ApplyResult("failed", f"no confirmation after Submit ({detail})", filled=filled)

        result = forms.fill(form, container, book, skip=("file",))
        filled += result.filled
        if trace:
            for q, a, src in result.filled:
                print(f"      {q[:70]} -> {a}  ({src})", flush=True)
        if result.captcha:
            _close_form(page, form)
            return ApplyResult("failed", "the form has a CAPTCHA box; apply yourself", filled=filled)
        if not result.ok:
            question = result.record_unknowns(book, seen_at)   # all of them, so one retry can finish
            _close_form(page, form)
            return ApplyResult("needs_answers", question=question, filled=filled)

        nxt = _button(form, NEXT_BUTTONS)
        if not nxt:
            detail = save_debug(form, "no continue button")
            _close_form(page, form)
            return ApplyResult("failed", f"no Continue/Submit button ({detail})", filled=filled)
        before_url, before = form.url, container.inner_text()
        pause(limits.action_delay_sec)
        nxt.click()
        form.wait_for_timeout(2_000)
        if form.url == before_url and (errors := _errors(container)):
            detail = save_debug(form, "form errors")
            _close_form(page, form)
            return ApplyResult("failed", f"form not accepted: {'; '.join(errors)[:150]} ({detail})", filled=filled)
        try:
            unchanged = form.url == before_url and container.inner_text() == before
        except PlaywrightError:
            unchanged = False   # the page was navigating
        stuck = stuck + 1 if unchanged else 0
        if stuck >= 2:
            detail = save_debug(form, "page did not advance")
            _close_form(page, form)
            return ApplyResult("failed", f"page did not advance after Continue ({detail})", filled=filled)
    _close_form(page, form)
    return ApplyResult("failed", f"more than {MAX_STEPS} steps ({save_debug(form, 'too many steps')})", filled=filled)
