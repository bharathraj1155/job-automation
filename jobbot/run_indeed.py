"""Runs Indeed India end to end: search "Easily apply" jobs, filter, apply with Indeed Apply."""
from __future__ import annotations

import json
import os
from collections import Counter

from playwright.sync_api import Error as PlaywrightError

from . import db as status
from .answers import AnswerBook
from .browser import SITES, alert, first_page, auto_login, is_logged_in, open_browser
from .config import load_profile, load_rules
from .db import Database
from .matcher import JobPosting, evaluate
from .pacing import pause, remaining_today
from .runner import MAX_NETWORK_ERRORS, _record, _requeue_answered, make_book, requeue_failed
from .sites import ApplyResult, indeed

STOPPERS = (indeed.RateLimited, indeed.Blocked)


def run_indeed(dry_run: bool = False, max_apply: int | None = None, max_pages: int = 2,
               search: bool = True) -> Counter:
    """Searches Indeed for "Easily apply" jobs and applies through Indeed Apply.

    A dry run fills every step of each form up to "Submit your application", then closes it.
    Rate limiting or an uncleared Cloudflare check ends the run; unfinished jobs stay queued.
    """
    profile, rules = load_profile(), load_rules()
    book, db = make_book(profile, rules), Database()
    stats: Counter = Counter()
    trace = bool(os.environ.get("JOBBOT_TRACE"))
    left = remaining_today(db, rules.limits, "indeed")
    if max_apply is not None:
        left = min(left, max_apply)
    if left <= 0 and not dry_run:
        print("Indeed daily limit reached; nothing to do today.")
        return stats

    with open_browser(site="indeed") as context:
        page = first_page(context)
        if not is_logged_in(page, SITES["indeed"]) and not auto_login(context, SITES["indeed"]):
            alert("Indeed session expired. Run: python -m jobbot login indeed")
            return stats
        stats["requeued"] = _requeue_answered(db, book, "indeed") + requeue_failed(db, "indeed")

        try:
            if search:
                print("Searching Indeed (Easily apply only)...", flush=True)
            for job in indeed.search(page, rules.search, rules.limits, max_pages) if search else []:
                job_id, new = db.upsert_job(
                    "indeed", job.job_id, job.url, job.title, job.company, location=job.location,
                    description=job.snippet, apply_url=job.external_url or None,
                    meta=json.dumps({"posted": job.posted, "indeed_apply": job.indeed_apply, "remote": job.remote}))
                if not new:
                    continue
                stats["found"] += 1
                result = evaluate(JobPosting(job.title, job.company, job.location, job.snippet), rules.match)
                db.set_score(job_id, result.score, "; ".join(result.reasons))
                if result.rejected_by not in (None, "score"):
                    db.set_status(job_id, status.SKIPPED, result.summary())
                    stats["skipped"] += 1
        except STOPPERS as e:
            print(f"  {e}; stopping. Jobs found so far stay queued.", flush=True)
            db.close()
            return stats
        if search:
            print(f"Found {stats['found']} new jobs, {stats['skipped']} ruled out by your rules.", flush=True)

        network_errors = 0
        for row in db.jobs_with_status(status.NEW, status.QUEUED, site="indeed"):
            if left <= 0:   # a dry run walks a whole form per job, so it is capped too
                break
            label = f"{row['title']} @ {row['company']}"
            meta = json.loads(row["meta"] or "{}")
            if meta.get("indeed_apply") is False:
                _record(db, row, ApplyResult("company_site"), row["score"] or 0, "indeed", stats)
                continue
            try:
                pause((2, 5))
                details = indeed.open_job(page, row["url"], rules.limits)
            except STOPPERS as e:
                print(f"  {e}; stopping. Remaining jobs stay queued.", flush=True)
                break
            except indeed.PageLoadError as e:
                network_errors += 1
                print(f"  page did not load ({e}): {label}", flush=True)
                if network_errors >= MAX_NETWORK_ERRORS:
                    alert(f"{network_errors} pages in a row did not load; check your internet. "
                          "Stopping; remaining jobs stay queued for the next run.")
                    break
                pause((10, 20))
                continue
            network_errors = 0
            if details is None:
                db.set_status(row["id"], status.FAILED, f"job page did not load ({indeed.save_debug(page, 'no details')})")
                stats["failed"] += 1
                continue
            if details.expired:
                _record(db, row, ApplyResult("closed", "job expired on Indeed"), row["score"] or 0, "indeed", stats)
                continue
            posting = JobPosting(row["title"], row["company"], details.location or row["location"] or "",
                                 details.description)
            result = evaluate(posting, rules.match)
            db.update_job(row["id"], description=details.description, score=result.score,
                          reasons="; ".join(result.reasons))
            if not result.accepted:
                db.set_status(row["id"], status.SKIPPED, result.summary())
                stats["skipped"] += 1
                continue
            if db.applied_elsewhere(row["id"]):
                db.set_status(row["id"], status.DUPLICATE, "same company and title already applied")
                stats["duplicate"] += 1
                continue
            if details.indeed_apply is False:
                _record(db, row, ApplyResult("company_site"), result.score, "indeed", stats)
                continue

            if trace:
                print(f"  -> {label}", flush=True)
            try:
                outcome = indeed.apply(page, book, profile, rules.limits, seen_at=f"{label} (indeed)",
                                       dry_run=dry_run, trace=trace)
            except STOPPERS as e:
                print(f"  {e}; stopping. Remaining jobs stay queued.", flush=True)
                break
            except PlaywrightError as e:
                outcome = ApplyResult("failed", f"{str(e).splitlines()[0]} ({indeed.save_debug(page, 'apply error')})")
            if _record(db, row, outcome, result.score, "indeed", stats) or outcome.outcome == "dry_run_ok":
                left -= 1
            pause(rules.limits.application_delay_sec if outcome.outcome == "applied" and left > 0
                  else rules.limits.action_delay_sec)
    db.close()
    return stats
