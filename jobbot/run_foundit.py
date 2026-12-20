"""Runs Foundit end to end: search, filter, open each promising job, Quick Apply."""
from __future__ import annotations

import json
from collections import Counter

from playwright.sync_api import Error as PlaywrightError

from . import db as status
from .answers import AnswerBook
from .browser import SITES, BlockedError, alert, first_page, auto_login, is_logged_in, open_browser
from .config import load_profile, load_rules
from .db import Database
from .matcher import JobPosting, evaluate
from .pacing import pause, remaining_today
from .runner import MAX_NETWORK_ERRORS, _record, _requeue_answered, make_book, requeue_failed
from .sites import ApplyResult, foundit
from .sites.naukri import PageLoadError

# Foundit's fresher results are mostly copied listings that send you to the company's site; the
# few Quick Apply jobs are spread over all pages. Two pages (30 jobs) per search were all seen
# after the first day, so cycles found nothing new: Foundit is searched deeper than other sites.
DEEP_PAGES = 5


def run_foundit(dry_run: bool = False, max_apply: int | None = None, max_pages: int = 2,
                search: bool = True) -> Counter:
    """Searches Foundit and applies to Quick Apply jobs.

    A dry run opens each job and checks its Quick Apply button, but does not click it:
    on Foundit that click can send the application straight away.
    """
    profile, rules = load_profile(), load_rules()
    book, db = make_book(profile, rules), Database()
    stats: Counter = Counter()
    left = remaining_today(db, rules.limits, "foundit")
    if max_apply is not None:
        left = min(left, max_apply)
    if left <= 0 and not dry_run:
        print("Foundit daily limit reached; nothing to do today.")
        return stats

    with open_browser(site="foundit") as context:
        page = first_page(context)
        try:
            if not is_logged_in(page, SITES["foundit"]) and not auto_login(context, SITES["foundit"]):
                alert("Foundit session expired. Run: python -m jobbot login foundit")
                return stats
        except BlockedError as e:
            alert(f"{e}; stopping. Try again later.")
            return stats
        except PlaywrightError:
            # Foundit's dashboard sometimes never loads for the bot while search still works.
            # A lost session would surface as a login error when applying, so carry on.
            print("  Foundit dashboard did not load; skipping the login check.", flush=True)
        stats["requeued"] = _requeue_answered(db, book, "foundit") + requeue_failed(db, "foundit")

        try:
            if search:
                print("Searching Foundit...", flush=True)
            for job in foundit.search(page, rules.search, max(max_pages, DEEP_PAGES)) if search else []:
                job_id, new = db.upsert_job(
                    "foundit", job.job_id, job.url, job.title, job.company,
                    location=job.location, experience_text=job.experience_text,
                    apply_url=job.apply_url,
                    meta=json.dumps({"srp": job.srp_url, "source": job.source, "skills": job.skills}),
                )
                if not new:
                    continue
                stats["found"] += 1
                if job.walkin:
                    db.set_status(job_id, status.SKIPPED, "walk-in interview")
                    stats["skipped"] += 1
                    continue
                # Quick check on the search result; the full description is read later.
                result = evaluate(JobPosting(job.title, job.company, job.location, job.skills,
                                             job.experience_text), rules.match)
                db.set_score(job_id, result.score, "; ".join(result.reasons))
                if result.rejected_by not in (None, "score"):
                    db.set_status(job_id, status.SKIPPED, result.summary())
                    stats["skipped"] += 1
                elif job.applied:
                    db.set_status(job_id, status.DUPLICATE, "already applied on foundit earlier")
                    stats["already_applied"] += 1
        except BlockedError as e:
            print(f"  {e} while searching; continuing with the jobs found so far.", flush=True)
        if search:
            print(f"Found {stats['found']} new jobs, {stats['skipped']} ruled out by your rules.", flush=True)

        # Jobs from the same search page one after another: each needs that page open,
        # and switching between jobs on an open page is only a click.
        rows = db.jobs_with_status(status.NEW, status.QUEUED, site="foundit")
        pages = {}
        for row in rows:
            pages.setdefault(json.loads(row["meta"] or "{}").get("srp", ""), []).append(row)
        rows = [row for group in pages.values() for row in group]

        network_errors = 0
        for row in rows:
            if left <= 0:   # a dry run walks each job page too, so it is capped as well
                break
            label = f"{row['title']} @ {row['company']}"
            meta = json.loads(row["meta"] or "{}")
            try:
                details = foundit.open_job(page, row["external_id"], meta.get("srp", ""),
                                           row["title"], row["company"])
            except PageLoadError as e:
                # The job stays queued and is tried again next run.
                network_errors += 1
                print(f"  page did not load ({e}): {label}", flush=True)
                if network_errors >= MAX_NETWORK_ERRORS:
                    alert(f"{network_errors} pages in a row did not load; check your internet. "
                          "Stopping; remaining jobs stay queued for the next run.")
                    break
                pause((10, 20))
                continue
            except BlockedError as e:
                print(f"  {e}; stopping. Remaining jobs stay queued.", flush=True)
                break
            network_errors = 0
            if details is None:
                db.set_status(row["id"], status.FAILED, "job not found in Foundit's search results")
                stats["failed"] += 1
                pause(rules.limits.action_delay_sec)
                continue
            experience = details.experience_text or row["experience_text"] or ""
            posting = JobPosting(row["title"], row["company"], details.location or row["location"] or "",
                                 f"{details.description}\n{details.skills or meta.get('skills', '')}",
                                 experience)
            result = evaluate(posting, rules.match)
            db.update_job(row["id"], description=details.description, experience_text=experience,
                          score=result.score, reasons="; ".join(result.reasons))
            if not result.accepted:
                db.set_status(row["id"], status.SKIPPED, result.summary())
                stats["skipped"] += 1
                pause(rules.limits.action_delay_sec)
                continue
            if db.applied_elsewhere(row["id"]):
                db.set_status(row["id"], status.DUPLICATE, "same company and title already applied")
                stats["duplicate"] += 1
                continue
            if details.walkin:
                db.set_status(row["id"], status.SKIPPED, "walk-in interview")
                stats["skipped"] += 1
                continue

            if not details.active:
                outcome = ApplyResult("closed")
            elif details.applied:
                outcome = ApplyResult("already_applied")
            elif details.company_apply:
                db.update_job(row["id"], apply_url=details.apply_url)
                outcome = ApplyResult("company_site")
            else:
                try:
                    outcome = foundit.apply(page, book, rules.limits, seen_at=f"{label} (foundit)",
                                            dry_run=dry_run)
                except PlaywrightError as e:
                    outcome = ApplyResult("failed", f"{str(e).splitlines()[0]} ({foundit.save_debug(page, 'apply error')})")
            if outcome.outcome == "dry_run_ok":
                db.set_status(row["id"], status.QUEUED, f"dry run: would apply (score {result.score:.0f})")
                print(f"  would apply  {result.score:3.0f}  {label}", flush=True)
                stats["would_apply"] += 1
                left -= 1
            elif _record(db, row, outcome, result.score, "foundit", stats) or outcome.outcome == "failed":
                # A failed attempt counts too: Foundit may have sent it without the bot seeing
                # a confirmation, and --max must never be exceeded.
                left -= 1
            pause(rules.limits.application_delay_sec if outcome.outcome == "applied" and left > 0
                  else rules.limits.action_delay_sec)
    db.close()
    return stats
