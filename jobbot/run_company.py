"""Applies to jobs on companies' own career pages (the "manual" list other sites produce)."""
from __future__ import annotations

import os
import time
from collections import Counter
from contextlib import ExitStack

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page

from . import db as status
from . import form_requests
from .browser import first_page, open_browser
from .config import Limits, load_profile, load_rules
from .db import Database
from .matcher import JobPosting, evaluate
from .pacing import pause, remaining_today
from .runner import NEEDS_ANSWERS_PREFIX, make_book
from .sites import ApplyResult, company
from .watchdog import Watchdog, kill_browser

TRIED = "company site: "   # status_detail prefix of manual jobs already tried here
RESTART_WAIT_SEC = 2       # after killing a hung browser, let its processes exit before launching again


class Browser:
    """The company-sites browser: opened once per cycle, and again after a hung page's browser
    was killed (or the browser crashed on its own, as heavy careers pages have made it do)."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self._stack: ExitStack | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    def open(self) -> Page:
        self._stack = ExitStack()
        # The base profile: logged in to LinkedIn, so LinkedIn's external Apply links can be followed.
        self.context = self._stack.enter_context(open_browser(site="company"))
        # Every click, fill and text read gives up after action_timeout_sec; page loads get
        # page_load_timeout_sec. Calls that Playwright cannot time out (a frozen tab) are
        # covered by the per-job Watchdog in run_company.
        self.context.set_default_timeout(self.limits.action_timeout_sec * 1000)
        self.context.set_default_navigation_timeout(self.limits.page_load_timeout_sec * 1000)
        self.page = first_page(self.context)
        return self.page

    def close(self) -> None:
        if self._stack is None:
            return
        try:
            self._stack.close()
        except Exception:   # noqa: BLE001 - the browser may already be gone (killed or crashed)
            pass
        self._stack = self.context = self.page = None

    def restart(self) -> Page:
        self.close()
        time.sleep(RESTART_WAIT_SEC)
        return self.open()

    def tidy(self) -> Page:
        """Closes the extra tabs apply links open; returns the tab to keep working in.
        Raises PlaywrightError when the browser is gone."""
        for extra in self.context.pages[1:]:
            try:
                extra.close()
            except PlaywrightError:
                pass
        self.page = first_page(self.context)
        return self.page


def run_company(dry_run: bool = False, max_apply: int | None = None, max_pages: int = 2,
                search: bool = True) -> Counter:
    """Tries each untried manual job's company page once; `max_pages`/`search` are unused."""
    profile, rules = load_profile(), load_rules()
    book, db = make_book(profile, rules), Database()
    stats: Counter = Counter()
    trace = bool(os.environ.get("JOBBOT_TRACE"))
    left = remaining_today(db, rules.limits, "company_sites")
    if max_apply is not None:
        left = min(left, max_apply)
    rows = []
    for r in db.jobs_with_status(status.MANUAL):
        if (r["status_detail"] or "").startswith(TRIED):
            continue
        # Re-check against today's rules: jobs saved earlier predate newer filters.
        result = evaluate(JobPosting(r["title"], r["company"], r["location"] or "", r["description"] or "",
                                     r["experience_text"] or ""), rules.match)
        if result.rejected_by not in (None, "score"):
            if not dry_run:
                db.set_status(r["id"], status.SKIPPED, result.summary())
            continue
        rows.append(r)
    if left <= 0 or not rows:
        print("Company sites: nothing to try today." if rows else "Company sites: no new company-site jobs.")
        return stats
    print(f"Company sites: {len(rows)} job(s) to try", flush=True)

    cap_min = rules.limits.job_timeout_min
    browser = Browser(rules.limits)
    page = browser.open()
    try:
        tried: dict[str, str] = {}   # apply URL / fingerprint -> first row's result, this cycle
        for row in rows:
            if left <= 0:
                break
            label = f"{row['title']} @ {row['company']}"
            url = row["apply_url"] or row["url"]
            # Never fill the same job twice: applied on another site, or the same posting
            # (same company page, or same company + title) seen earlier in this cycle.
            if db.applied_elsewhere(row["id"]):
                if not dry_run:
                    db.set_status(row["id"], status.DUPLICATE, "same company and title already applied")
                print(f"  duplicate         {label}: already applied", flush=True)
                stats["duplicate"] += 1
                continue
            seen = tried.get(url.rstrip("/")) or tried.get(row["fingerprint"])
            if seen is not None:
                if not dry_run:
                    db.set_status(row["id"], status.DUPLICATE if seen == "applied" else status.MANUAL,
                                  "same company and title already applied" if seen == "applied"
                                  else TRIED + "same posting as another job tried this cycle")
                print(f"  duplicate         {label}: same posting as another job", flush=True)
                stats["duplicate"] += 1
                continue
            tried[url.rstrip("/")] = tried[row["fingerprint"]] = "tried"
            if form_requests.is_form(url):
                # A Google Form or similar: its questions are the company's own, so you fill it.
                if not dry_run:
                    form_requests.save_from_page(db, row["id"], [form_requests.clean(url)],
                                                form_requests.FROM_APPLY_LINK)
                    db.set_status(row["id"], status.MANUAL, TRIED + form_requests.ASKED)
                print(f"  form for you      {label}: {url[:90]}", flush=True)
                stats["form_for_you"] += 1
                continue
            if trace:
                print(f"  -> {label}  {url[:90]}", flush=True)

            def on_hang(label: str = label) -> None:
                # Runs on the watchdog's thread while apply() is stuck: say so (the loop's own
                # silence watchdog sees progress) and pull the browser from under the stuck call.
                print(f"  page hung         {label}: no response for {cap_min:g} min; closing the browser",
                      flush=True)
                kill_browser()

            dog = Watchdog(cap_min * 60, on_hang)
            try:
                with dog:
                    outcome = company.apply(page, url, book, profile, rules.limits,
                                            seen_at=f"{label} (company site)", dry_run=dry_run, trace=trace)
            except PlaywrightError as e:
                if dog.fired:
                    outcome = ApplyResult("failed", f"the page hung for {cap_min:g} minutes; skipped")
                else:
                    outcome = ApplyResult("failed",
                                          f"{str(e).splitlines()[0]} ({company.save_debug(page, 'apply error')})")
            if dog.fired:
                page = browser.restart()   # the browser was killed to free the stuck call
            else:
                try:
                    page = browser.tidy()   # apply links often open new tabs
                except PlaywrightError:     # the browser died on its own
                    page = browser.restart()
            stats[outcome.outcome] += 1
            if outcome.forms and not dry_run:
                form_requests.save_from_page(db, row["id"], outcome.forms)
            if outcome.outcome == "applied":
                tried[url.rstrip("/")] = tried[row["fingerprint"]] = "applied"
            if dry_run:   # a dry run leaves the records alone so the real run tries every job
                print(f"  dry run: {outcome.outcome:13} {label}: {outcome.detail or outcome.question or ''}",
                      flush=True)
                left -= outcome.outcome == "dry_run_ok"
                continue
            if outcome.outcome == "applied":
                db.set_status(row["id"], status.APPLIED, f"applied on the company site (from {row['site']})",
                              applied_via="company_sites")
                left -= 1
                print(f"  APPLIED           {label}", flush=True)
            elif outcome.outcome == "needs_answers":
                db.set_status(row["id"], status.NEEDS_ANSWERS, NEEDS_ANSWERS_PREFIX + (outcome.question or ""))
                print(f"  needs answer      {label}: {outcome.question}", flush=True)
            elif outcome.outcome == "failed":
                db.set_status(row["id"], status.MANUAL, TRIED + "failed: " + outcome.detail)
                print(f"  failed            {label}: {outcome.detail}", flush=True)
            else:   # company_site: no form, account needed, CAPTCHA...
                db.set_status(row["id"], status.MANUAL, TRIED + outcome.detail)
                print(f"  stays manual      {label}: {outcome.detail}", flush=True)
            pause(rules.limits.application_delay_sec if outcome.outcome == "applied"
                  else rules.limits.action_delay_sec)
    finally:
        browser.close()
        db.close()
    return stats
