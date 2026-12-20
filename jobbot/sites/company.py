"""Applies on companies' own career pages (jobs other sites send elsewhere).

Only plain application forms are filled: a page is treated as one when it has a resume
upload, or name + email fields next to words like "resume", "CV" or "apply". Sites that
need an account (Workday, Taleo, SuccessFactors, iCIMS, micro1, ...), login walls,
CAPTCHAs and pages without a form stay on your manual list with the reason; the bot never
creates accounts. An application counts as sent only when the site confirms it.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Error as PlaywrightError, Frame, Locator, Page

from . import ApplyResult, save_debug as _save_debug
from .. import forms
from ..answers import AnswerBook
from ..form_requests import links_on_page
from ..browser import detect_challenge
from ..config import DATA_DIR, Limits, Profile
from ..pacing import pause

ACCOUNT_SITES = re.compile(
    r"myworkdayjobs\.com|\.workday\.com|taleo\.net|successfactors\.|icims\.com|oraclecloud\.com|"
    r"micro1\.ai|naukri\.com/cloudgateway|brassring\.com|phenompeople\.com|eightfold\.ai", re.I)
APPLY_BUTTON = re.compile(
    r"^(apply|apply now|apply here|apply online|apply for (this|the) (job|position|role)|i'?m interested|"
    r"submit (your )?(resume|cv|application)|easy apply|apply to this job)$", re.I)
SUBMIT_BUTTON = re.compile(
    r"^(submit|submit application|submit your application|send|send application|apply|apply now|"
    r"finish|complete application|submit resume)$", re.I)
SUCCESS = re.compile(
    r"thank you for (applying|your application|your interest|submitting)|thanks for (applying|your application)|"
    r"application (has been |was )?(received|submitted|sent)|successfully (applied|submitted)|"
    r"we('ve| have) received your (application|resume|cv|details)|your application is (in|complete)|"
    r"thank you\W{0,3}we (will|'ll) (get back|be in touch|contact)|we (will|'ll) get back to you|"
    r"submission (was )?successful|(form|details) (submitted|received) successfully", re.I)
# Messages a form shows when it refused the submit.
FORM_ERRORS = re.compile(
    r"(is required|required field|cannot be (empty|blank)|please (enter|answer|describe|share|fill|select|provide|upload)|"
    r"invalid|at least \d+ (words|characters)|must be)", re.I)
COVER_WORDS = re.compile(r"cover(ing)? letter|motivation letter|letter of motivation", re.I)
LOGIN_WALL = re.compile(r"(sign in|log in|login|create (an )?account|register) to (apply|continue)", re.I)
JOB_FORM_WORDS = re.compile(r"\b(resume|cv|curriculum vitae|apply|application|cover letter)\b", re.I)
MAX_HOPS = 3
# Cookie banners cover the form and steal clicks. Declining optional cookies is tried first;
# when the banner has no such button, it is accepted so the page can be used.
COOKIE_BANNERS = (
    "#onetrust-banner-sdk, #onetrust-consent-sdk, #CybotCookiebotDialog, #cookiescript_injected, "
    "#truste-consent-track, .cc-window, .cky-consent-container, #usercentrics-root, "
    "[id*=cookie i], [class*=cookie i], [id*=consent i], [class*=consent i], [id*=gdpr i], "
    "[class*=gdpr i], [aria-label*=cookie i], [aria-label*=consent i]")
COOKIE_REJECT = re.compile(
    r"^(reject|reject all|reject all cookies|reject cookies|decline|decline all|decline cookies|deny|deny all|"
    r"refuse|refuse all|(strictly )?(necessary|essential|required)( cookies)? only|"
    r"only (necessary|essential|required)( cookies)?|"
    r"(accept|allow|use) (only )?(necessary|essential|required|strictly necessary)( cookies)?( only)?|"
    r"(decline|reject|refuse|deny)( all)? (non-essential|non essential|optional|additional)( cookies)?|"
    r"continue without accepting|no,? thanks)$", re.I)
COOKIE_ACCEPT = re.compile(
    r"^(accept|accept all|accept all cookies|accept cookies|accept and close|allow|allow all|allow all cookies|"
    r"allow cookies|i accept|i agree|agree|agree and close|agree & close|ok|okay|ok,? got it|got it|"
    r"understood|i understand)$", re.I)


def save_debug(page: Page, reason: str) -> str:
    return _save_debug(page, "company", reason)


def _visible(locator: Locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except PlaywrightError:
        return False


def _cookie_buttons(scope: Page | Frame, name: re.Pattern) -> list[Locator]:
    """Visible buttons/links called `name` inside cookie banners (also dialogs that mention cookies)."""
    # A match that holds a form field is a page wrapper (e.g. <body class="cookie-ok">), not a banner.
    form_field = scope.locator("input[type=file], input[type=email], textarea")
    mentions_cookies = re.compile(r"\bcookies?\b", re.I)
    banners = [scope.locator(COOKIE_BANNERS).filter(has_not=form_field),
               scope.get_by_role("dialog").filter(has_text=re.compile(r"cookie", re.I)),
               scope.get_by_role("alertdialog").filter(has_text=re.compile(r"cookie", re.I)),
               # Banners with generated class names (Zoho Recruit): the innermost box that talks about
               # cookies and holds this button, never one holding form fields. `.last` = innermost.
               scope.locator("div, section, aside, footer").filter(has_text=mentions_cookies)
                    .filter(has=scope.get_by_role("button", name=name)).filter(has_not=form_field).last]
    found = []
    for banner in banners:
        for role in ("button", "link"):
            button = banner.get_by_role(role, name=name)
            if _visible(button):
                found.append(button.first)
    return found


def handle_cookies(page: Page) -> bool:
    """Answers a cookie banner on the page or its frames: declines optional cookies, else accepts."""
    scopes: list[Page | Frame] = [page, *[f for f in page.frames if f != page.main_frame]]
    for name in (COOKIE_REJECT, COOKIE_ACCEPT):
        for scope in scopes:
            for button in _cookie_buttons(scope, name):
                try:
                    button.click(timeout=3_000)
                    page.wait_for_timeout(800)
                    return True
                except PlaywrightError:
                    continue
    return False


def resolve_linkedin(page: Page, url: str) -> tuple[str | None, str]:
    """The company URL behind a LinkedIn job's external "Apply", or (None, why not).

    The Apply control is usually a link to LinkedIn's externalApply redirect, which carries the
    company URL in its `url=` parameter: read it without clicking. Otherwise click it (after
    LinkedIn's "Job search safety reminder" if shown) and take the tab it opens.
    """
    page.goto(url, wait_until="domcontentloaded")   # timeouts: the context defaults (rules.yaml limits)
    apply_name = re.compile(r"^Apply(?! to this job$)(?!.*easy apply)", re.I)
    deadline = time.monotonic() + 15   # the top card renders a few seconds after the page loads
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        if _visible(page.get_by_text(re.compile(r"^No longer accepting applications", re.I))):
            return None, "the job is closed on LinkedIn"
        if _visible(page.get_by_role("button", name=re.compile(r"^Easy Apply", re.I))):
            return None, "this is an Easy Apply job (the LinkedIn loop applies to it)"
        link = page.get_by_role("link", name=apply_name)
        button = page.get_by_role("button", name=apply_name)
        if _visible(link) or _visible(button):
            break
    else:
        return None, "no Apply button on the LinkedIn job page"

    link = page.get_by_role("link", name=apply_name)
    if _visible(link):
        href = link.first.get_attribute("href") or ""
        target = parse_qs(urlparse(href).query).get("url", [""])[0]
        if target.startswith("http"):
            return target, ""
        if href.startswith("http") and "linkedin.com" not in urlparse(href).netloc:
            return href, ""
    control = link if _visible(link) else page.get_by_role("button", name=apply_name)
    try:
        with page.context.expect_page(timeout=25_000) as info:
            control.first.click()
            page.wait_for_timeout(2_000)
            proceed = page.get_by_role("button", name=re.compile(r"continue applying", re.I))
            if _visible(proceed):
                proceed.first.click()
        new = info.value
        new.wait_for_load_state("domcontentloaded")
        target = new.url
        new.close()
        return (target, "") if "linkedin.com" not in urlparse(target).netloc else (None, "LinkedIn kept the click")
    except PlaywrightError:
        if "linkedin.com" not in urlparse(page.url).netloc:
            return page.url, ""   # it opened in the same tab
        return None, "LinkedIn's Apply did not open the company page"


def _application_form(page: Page) -> Locator | None:
    """The job-application form on the page or in one of its frames, if there is one."""
    frames: list[Page | Frame] = [page, *[f for f in page.frames if f != page.main_frame]]
    best, best_score = None, 0
    for frame in frames:
        try:
            candidates = frame.locator("form").all() or [frame.locator("body")]
        except PlaywrightError:
            continue
        for form in candidates:
            try:
                if not form.is_visible():
                    continue
                files = form.locator("input[type=file]").count()
                emails = form.locator("input[type=email], input[name*=email i], input[id*=email i]").count()
                fields = form.locator("input:not([type=hidden]), select, textarea").count()
                words = bool(JOB_FORM_WORDS.search(form.inner_text()[:5000]))
            except PlaywrightError:
                continue
            if fields < 3 or not (files or (emails and words)):
                continue   # a search box, newsletter or contact form, not an application
            score = fields + 10 * files + 5 * bool(emails)
            if score > best_score:
                best, best_score = form, score
    return best


RESUME_WORDS = re.compile(r"resume|r[ée]sum[ée]|\bcv\b|curriculum vitae|bio[- ]?data", re.I)
NOT_RESUME = re.compile(r"cover letter|photo|picture|image|transcript|certificate|marksheet|portfolio|"
                        r"id proof|aadhaar|pan card|signature", re.I)
UPLOAD_BUTTON = re.compile(r"^(upload|attach|choose|browse|select|add|drop)\b.{0,30}$", re.I)

# Describes every file box: its own attributes plus the visible text around it (labels are often
# not linked: "Upload your CV" sits in the same container as a hidden <input type=file>).
_FILE_BOXES_JS = r"""
root => [...root.querySelectorAll('input[type=file]')].map((el, i) => {
  const own = [el.labels && el.labels[0] && el.labels[0].textContent, el.getAttribute('aria-label'),
               el.name, el.id, el.getAttribute('accept')].filter(Boolean).join(' ');
  let near = '', node = el.parentElement;
  for (let d = 0; d < 5 && node; d++, node = node.parentElement) {
    // stop at a container that also holds another upload box: its text belongs to both
    if ([...node.querySelectorAll('input[type=file]')].some(f => f !== el)) break;
    const text = (node.textContent || '').replace(/\s+/g, ' ').trim();
    if (text.length > 300) break;   // reached a container holding other fields
    near = text;
  }
  return {index: i, text: (own + ' ' + near).trim(), required: el.required || el.getAttribute('aria-required') === 'true',
          empty: !(el.files && el.files.length)};
})
"""


def _scopes(page: Page) -> list[Page | Frame]:
    return [page, *[f for f in page.frames if f != page.main_frame]]


def _attach_resume(page: Page, profile: Profile) -> int:
    """Puts your resume in every resume/CV upload box on the page and its frames. Returns how many."""
    resume = str(profile.resume_file)
    uploaded = 0
    for scope in _scopes(page):
        try:
            boxes = scope.locator("body").evaluate(_FILE_BOXES_JS)
        except PlaywrightError:
            continue
        for box in boxes:
            text = box["text"]
            is_resume = bool(RESUME_WORDS.search(text))
            only_box = len(boxes) == 1 and not NOT_RESUME.search(text)   # a lone unlabelled box takes the resume
            if is_resume or only_box:
                try:
                    scope.locator("input[type=file]").nth(box["index"]).set_input_files(resume)
                    uploaded += 1
                except PlaywrightError:
                    continue
    if uploaded:
        return uploaded
    # Widgets that create the file box only after a click ("Upload CV", "Attach resume", "Choose file").
    for scope in _scopes(page):
        for role in ("button", "link"):
            for control in scope.get_by_role(role, name=UPLOAD_BUTTON).all():
                try:
                    if not control.is_visible():
                        continue
                    context_text = control.evaluate(
                        "el => (el.closest('div, section, fieldset, label') || el).textContent || ''")[:300]
                    if not RESUME_WORDS.search(context_text) or NOT_RESUME.search(control.inner_text()):
                        continue
                    with page.expect_file_chooser(timeout=5_000) as chooser:
                        control.click()
                    chooser.value.set_files(resume)
                    return 1
                except PlaywrightError:
                    continue
    return 0


def _cover_letter_file(book: AnswerBook, profile: Profile) -> Path | None:
    """A plain-text cover letter from your saved "Cover letter" answer, for required letter uploads."""
    body = book.answer("Cover letter", allow_ai=False)
    if body is None:
        return None
    p = profile.personal
    text = (f"Dear Hiring Manager,\n\n{body.value}\n\nThank you for considering my application.\n\n"
            f"Regards,\n{p.full_name}\n{p.email} | {p.phone_country_code} {p.phone}\n")
    path = DATA_DIR / "cover_letter.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _attach_cover_letter(page: Page, book: AnswerBook, profile: Profile) -> int:
    """Fills empty cover-letter upload boxes that accept a text file. Returns how many."""
    letter, done = None, 0
    for scope in _scopes(page):
        try:
            boxes = scope.locator("body").evaluate(_FILE_BOXES_JS)
        except PlaywrightError:
            continue
        for box in boxes:
            if not (box["empty"] and COVER_WORDS.search(box["text"])):
                continue
            accept = scope.locator("input[type=file]").nth(box["index"]).get_attribute("accept") or ""
            if accept and not re.search(r"\.txt|text/plain|\*", accept):
                continue   # the box only takes PDF/DOC: leave it (the required check will stop the submit)
            letter = letter or _cover_letter_file(book, profile)
            if letter is None:
                return done
            try:
                scope.locator("input[type=file]").nth(box["index"]).set_input_files(str(letter))
                done += 1
            except PlaywrightError:
                continue
    return done


def _refused_questions(form: Locator) -> tuple[list[str], list[str]]:
    """After a submit that was not confirmed: (error messages shown, labels of fields still empty)."""
    errors = []
    try:
        for el in form.locator("[role=alert], [class*=error i], [class*=invalid i], [aria-live]").all():
            text = el.inner_text().strip()
            if text and el.is_visible() and FORM_ERRORS.search(text) and text not in errors:
                errors.append(text[:120])
    except PlaywrightError:
        pass
    empty = [f.question.rstrip("* ") for f in forms.read_fields(form)
             if f.kind in ("text", "textarea") and f.is_empty and f.question]
    return errors, empty


def _empty_required_upload(page: Page) -> str | None:
    """Text of a required file box that is still empty after uploading, if any."""
    for scope in _scopes(page):
        try:
            boxes = scope.locator("body").evaluate(_FILE_BOXES_JS)
        except PlaywrightError:
            continue
        for box in boxes:
            if box["required"] and box["empty"]:
                return box["text"][:120] or "a required file upload"
    return None


def _confirmed(page: Page, timeout_s: float = 25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        try:
            if SUCCESS.search(page.locator("body").inner_text()[:20000]) or \
                    re.search(r"thank|success|confirm|submitted", page.url, re.I):
                return True
        except PlaywrightError:
            continue
    return False


def apply(page: Page, url: str, book: AnswerBook, profile: Profile, limits: Limits,
          seen_at: str, dry_run: bool = False, trace: bool = False) -> ApplyResult:
    if "linkedin.com/jobs/view" in url:
        resolved, why = resolve_linkedin(page, url)
        if not resolved:
            return ApplyResult("company_site", why)
        url = resolved
    if ACCOUNT_SITES.search(url):
        return ApplyResult("company_site", "this site needs an account; apply yourself")
    page.goto(url, wait_until="domcontentloaded")   # timeouts: the context defaults (rules.yaml limits)
    page.wait_for_timeout(4_000)
    handle_cookies(page)   # before looking for "Apply" / "I'm interested": banners cover it

    form = None
    for _ in range(MAX_HOPS):
        if ACCOUNT_SITES.search(page.url):
            return ApplyResult("company_site", "this site needs an account; apply yourself")
        if detect_challenge(page):
            return ApplyResult("company_site", "the site shows a CAPTCHA / human check")
        handle_cookies(page)
        form = _application_form(page)
        if form is not None:
            break
        button = page.get_by_role("button", name=APPLY_BUTTON)
        if not _visible(button):
            button = page.get_by_role("link", name=APPLY_BUTTON)
        if not _visible(button):
            break
        try:
            with page.context.expect_page(timeout=4_000) as info:
                button.first.click()
            page = info.value   # the apply page opened in a new tab
            page.wait_for_load_state("domcontentloaded")
        except PlaywrightError:
            pass                # same tab
        page.wait_for_timeout(4_000)
    if form is None:
        try:
            body = page.locator("body").inner_text()[:20000]
        except PlaywrightError:
            body = ""
        if LOGIN_WALL.search(body) or _visible(page.locator("input[type=password]")):
            return ApplyResult("company_site", "the site needs a login or account; apply yourself")
        return ApplyResult("company_site", f"no application form found ({page.url[:80]})")

    handle_cookies(page)   # some banners appear late, after the apply page loads
    filled: list[tuple[str, str, str]] = []
    if uploads := _attach_resume(page, profile):
        filled.append(("Resume", f"{profile.resume_file.name} ({uploads} box(es))", "profile.resume_path"))
    if _attach_cover_letter(page, book, profile):
        filled.append(("Cover letter", "data/cover_letter.txt", "answers.yaml (Cover letter)"))
    result = forms.fill(page, form, book, skip=("file",))
    filled += result.filled
    if trace:
        for q, a, src in filled:
            print(f"      {q[:70]} -> {a}  ({src})", flush=True)
    if result.captcha:
        # A CAPTCHA box inside the form: a person has to finish it (the bot never solves one).
        return ApplyResult("company_site", "the form has a CAPTCHA; apply yourself", filled=filled)
    if not result.ok:
        question = result.record_unknowns(book, seen_at)   # all of them, so one retry can finish
        if not question:   # a required field whose label cannot be read: nothing to ask about
            return ApplyResult("company_site", "the form has required fields the bot cannot read", filled=filled)
        return ApplyResult("needs_answers", question=question, filled=filled)
    # Never submit with a required field still empty (labels the bot could not read).
    empty = [f for f in forms.read_fields(form)
             if f.required and f.kind not in ("file", "checkbox") and f.is_empty and not f.is_captcha]
    if empty:
        question = empty[0].question.rstrip("* ")
        if question:
            book.record_unknown(question, empty[0].choices or None, seen_at)
            return ApplyResult("needs_answers", question=question, filled=filled)
        return ApplyResult("company_site", "the form has required fields the bot cannot read", filled=filled)
    if missing := _empty_required_upload(page):   # e.g. a required certificate, or a CV box not recognised
        return ApplyResult("company_site", f"a required upload is still empty ({missing}); apply yourself",
                           filled=filled)
    if dry_run:
        return ApplyResult("dry_run_ok", "form filled; not submitted", filled=filled)

    submit = form.get_by_role("button", name=SUBMIT_BUTTON)
    if not _visible(submit):
        submit = form.locator("input[type=submit], button[type=submit]")
    if not _visible(submit):
        return ApplyResult("failed", f"no submit button ({save_debug(page, 'no submit')})", filled=filled)
    pause(limits.action_delay_sec)
    handle_cookies(page)
    submit.first.click()
    if _confirmed(page):   # the thank-you page may ask for a form too ("next, fill this Google Form")
        return ApplyResult("applied", filled=filled, forms=links_on_page(page))
    if detect_challenge(page):
        return ApplyResult("company_site", "a CAPTCHA appeared on submit; apply yourself", filled=filled)
    detail = save_debug(page, "no confirmation")
    errors, empty = _refused_questions(form)
    if errors and empty:
        # The form refused the submit over questions it only marks after Submit (e.g. essays):
        # hand the first to the answer task; the job is retried once it is answered.
        book.record_unknown(empty[0], None, seen_at)
        return ApplyResult("needs_answers", question=empty[0], filled=filled)
    if errors:
        return ApplyResult("failed", f"form refused the submit: {'; '.join(errors)[:150]} ({detail})", filled=filled)
    # No error and no confirmation: it may have gone through. Never re-send; you check it.
    return ApplyResult("company_site", f"submitted, but the site showed no confirmation: check your email ({detail})",
                       filled=filled, forms=links_on_page(page))
