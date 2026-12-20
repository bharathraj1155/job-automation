"""Runs one site end to end: search, filter, open each promising job, apply."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date

from playwright.sync_api import Error as PlaywrightError

from . import db as status
from . import form_requests
from .answers import AnswerBook
from .browser import SITES, alert, first_page, auto_login, is_logged_in, open_browser
from .config import load_profile, load_rules
from .db import Database
from .matcher import JobPosting, evaluate
from .pacing import pause, remaining_today
from .sites import ApplyResult, linkedin, naukri

NEEDS_ANSWERS_PREFIX = "question: "
MAX_ATTEMPTS = 3
MAX_ANSWER_ROUNDS = 6      # a job that gets further each time (a new question) may come back this often
MAX_NETWORK_ERRORS = 3
# A failed job is retried only when the failure was a passing glitch; never once the form was
# submitted (that could send it twice) or when the site itself blocks the bot.
TRANSIENT_FAILURE = re.compile(r"timeout|net::|err_|connection|reset|503|502|504|page load", re.I)
FINAL_FAILURE = re.compile(r"no confirmation|after submit|captcha|human check|not found|no answer after", re.I)
# Failures that are safe to retry on one site although they look final elsewhere. Naukri's Apply
# click does nothing once its daily quota is used, and a job that did go through shows as
# already applied on the next visit; a refusal (e.g. incomplete profile) may be fixed by then.
# LinkedIn's "Invalid input" happens before Submit.
RETRY_ON_SITE = {
    "naukri": re.compile(r"^no confirmation after clicking Apply|^Naukri refused the application"),
    "linkedin": re.compile(r"^form not accepted: Invalid input"),
}
# Naukri's Apply click silently does nothing once its own daily quota is used up.
NAUKRI_QUOTA_STREAK = 3          # this many "no confirmation" results in a row
NAUKRI_QUOTA = "naukri_quota"    # event kind: Naukri stopped taking applications today


def make_book(profile, rules) -> AnswerBook:
    """The AnswerBook for a run; asks Claude for new questions when it is set up on this PC."""
    from . import ai
    return AnswerBook(profile, skill_aliases=rules.match.skill_aliases(), use_ai=ai.available())


def _requeue_answered(db: Database, book: AnswerBook, site: str) -> int:
    """Jobs that stopped on a question you have since answered go back in the queue."""
    count = 0
    for row in db.jobs_with_status(status.NEEDS_ANSWERS, site=site):
        question = (row["status_detail"] or "").removeprefix(NEEDS_ANSWERS_PREFIX)
        if not question or row["attempts"] >= MAX_ANSWER_ROUNDS:
            continue
        # Each retry must get further: a question that already stopped this job before means the
        # answer on file did not work there, so going back would only stop at the same place.
        times = db.conn.execute("SELECT COUNT(*) FROM events WHERE job_id = ? AND kind = ? AND detail = ?",
                                (row["id"], status.NEEDS_ANSWERS, row["status_detail"])).fetchone()[0]
        if times > 1:
            continue
        if book.answer(question, allow_ai=False) is not None or book.use_ai:
            db.set_status(row["id"], status.QUEUED, "answer added")
            count += 1
    return count


def requeue_failed(db: Database, site: str) -> int:
    """Failed jobs get another try only after a passing glitch (timeout, network), up to MAX_ATTEMPTS."""
    count = 0
    site_retry = RETRY_ON_SITE.get(site)
    for row in db.jobs_with_status(status.FAILED, site=site):
        detail = row["status_detail"] or ""
        if not (site_retry and site_retry.search(detail)) and \
                (FINAL_FAILURE.search(detail) or not TRANSIENT_FAILURE.search(detail)):
            continue
        if row["attempts"] < MAX_ATTEMPTS:
            db.set_status(row["id"], status.QUEUED, f"retry {row['attempts'] + 1}: {row['status_detail'] or ''}"[:300])
            count += 1
    return count


# site -> "module:function". Sites added later register here.
RUNNERS = {
    "naukri": "jobbot.runner:run_naukri",
    "linkedin": "jobbot.runner:run_linkedin",
    "foundit": "jobbot.run_foundit:run_foundit",
    "indeed": "jobbot.run_indeed:run_indeed",
    "company": "jobbot.run_company:run_company",
}


def get_runner(site: str):
    import importlib
    module, func = RUNNERS[site].split(":")
    return getattr(importlib.import_module(module), func)


def _naukri_quota_hit_today(db: Database) -> bool:
    return db.conn.execute("SELECT 1 FROM events WHERE kind = ? AND substr(at, 1, 10) = ?",
                           (NAUKRI_QUOTA, date.today().isoformat())).fetchone() is not None


def run_naukri(dry_run: bool = False, max_apply: int | None = None, max_pages: int = 2,
               search: bool = True) -> Counter:
    profile, rules = load_profile(), load_rules()
    book, db = make_book(profile, rules), Database()
    stats: Counter = Counter()
    left = remaining_today(db, rules.limits, "naukri")
    if max_apply is not None:
        left = min(left, max_apply)
    if left <= 0 and not dry_run:
        print("Naukri daily limit reached; nothing to do today.")
        return stats
    if _naukri_quota_hit_today(db) and not dry_run:
        print("Naukri stopped taking applications today (its own daily quota); trying again tomorrow.")
        return stats

    with open_browser(site="naukri") as context:
        page = first_page(context)
        try:
            if not is_logged_in(page, SITES["naukri"]) and not auto_login(context, SITES["naukri"]):
                alert("Naukri session expired. Run: python -m jobbot login naukri")
                return stats
        except PlaywrightError:
            # Naukri slows its homepage for the bot after heavy use while search may still work;
            # a lost session would show up when applying, so carry on.
            print("  Naukri homepage did not load; skipping the login check.", flush=True)

        stats["requeued"] = _requeue_answered(db, book, "naukri") + requeue_failed(db, "naukri")

        if search:
            print("Searching Naukri...", flush=True)
        for job in naukri.search(page, rules.search, max_pages) if search else []:
            job_id, new = db.upsert_job(
                "naukri", job.job_id, job.url, job.title, job.company,
                location=job.location, experience_text=job.experience_text,
                description=job.snippet, apply_url=job.apply_redirect_url,
                meta=json.dumps({"skills": job.skills, "company_apply": job.company_apply,
                                 "has_questions": job.has_questions}),
            )
            if not new:
                continue
            stats["found"] += 1
            if job.walkin:
                db.set_status(job_id, status.SKIPPED, "walk-in interview")
                stats["skipped"] += 1
                continue
            # Quick check on the search result; the full description is read later.
            result = evaluate(JobPosting(job.title, job.company, job.location,
                                         f"{job.snippet}\n{job.skills}", job.experience_text), rules.match)
            db.set_score(job_id, result.score, "; ".join(result.reasons))
            if result.rejected_by not in (None, "score"):
                db.set_status(job_id, status.SKIPPED, result.summary())
                stats["skipped"] += 1
        if search:
            print(f"Found {stats['found']} new jobs, {stats['skipped']} ruled out by your rules.", flush=True)

        network_errors = 0
        no_confirmation: list[int] = []   # job ids of the current run of silent Apply clicks
        for row in db.jobs_with_status(status.NEW, status.QUEUED, site="naukri"):
            if left <= 0 and not dry_run:
                break
            label = f"{row['title']} @ {row['company']}"
            try:
                details = naukri.open_job(page, row["url"])
            except naukri.PageLoadError as e:
                # The job stays queued and is tried again next run.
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
                db.set_status(row["id"], status.FAILED, "job page did not load")
                stats["failed"] += 1
                continue
            meta = json.loads(row["meta"] or "{}")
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
                continue
            if db.applied_elsewhere(row["id"]):
                db.set_status(row["id"], status.DUPLICATE, "same company and title already applied")
                stats["duplicate"] += 1
                continue
            if details.company_apply or details.walkin:
                db.update_job(row["id"], apply_url=details.apply_redirect_url or row["apply_url"])
                db.set_status(row["id"], status.MANUAL if details.company_apply else status.SKIPPED,
                              "applies on the company's site" if details.company_apply else "walk-in interview")
                stats["company_site" if details.company_apply else "skipped"] += 1
                continue

            if dry_run:
                db.set_status(row["id"], status.QUEUED, f"dry run: would apply (score {result.score:.0f})")
                print(f"  would apply  {result.score:3.0f}  {label}", flush=True)
                stats["would_apply"] += 1
                pause(rules.limits.action_delay_sec)
                continue

            try:
                outcome = naukri.apply(page, book, rules.limits, seen_at=f"{label} (naukri)")
            except PlaywrightError as e:
                outcome = ApplyResult("failed", f"{str(e).splitlines()[0]} ({naukri.save_debug(page, 'apply error')})")
            if outcome.outcome == "failed" and (outcome.detail or "").startswith(naukri.QUOTA_DETAIL):
                # Naukri said so itself: this job is fine and goes back in the queue for tomorrow.
                db.set_status(row["id"], status.QUEUED, "Naukri daily quota reached; retry tomorrow")
                db.log_event(None, NAUKRI_QUOTA, outcome.detail)
                stats["quota_requeued"] += 1
                print(f"  {outcome.detail}. Stopping Naukri until tomorrow.", flush=True)
                break
            if outcome.outcome == "failed" and (outcome.detail or "").startswith(naukri.REFUSED_DETAIL):
                alert(f"Naukri refused \"{label}\": {outcome.detail.removeprefix(naukri.REFUSED_DETAIL)}. "
                      "If it says your profile is incomplete, fill that part of your Naukri profile.")
            if outcome.forms:
                form_requests.save_from_page(db, row["id"], outcome.forms, form_requests.FROM_CHAT)
            if _record(db, row, outcome, result.score, "naukri", stats):
                left -= 1
            if outcome.outcome == "failed" and RETRY_ON_SITE["naukri"].search(outcome.detail or ""):
                no_confirmation.append(row["id"])
            else:
                no_confirmation = []
            if len(no_confirmation) >= NAUKRI_QUOTA_STREAK:
                # Not these jobs' fault: they go back in the queue for tomorrow.
                for job_id in no_confirmation:
                    db.set_status(job_id, status.QUEUED, "Naukri daily quota reached; retry tomorrow")
                stats["failed"] -= len(no_confirmation)
                stats["quota_requeued"] += len(no_confirmation)
                db.log_event(None, NAUKRI_QUOTA, f"{len(no_confirmation)} Apply clicks in a row got no confirmation")
                alert(f"Naukri stopped taking applications ({len(no_confirmation)} Apply clicks in a row did "
                      "nothing); likely its daily quota. Stopping Naukri until tomorrow.")
                break
            pause(rules.limits.application_delay_sec if outcome.outcome == "applied" and left > 0
                  else rules.limits.action_delay_sec)
    db.close()
    return stats


def _record(db: Database, row, outcome: ApplyResult, score: float, channel: str, stats: Counter) -> bool:
    """Stores an apply outcome and prints it. Returns True when an application was sent."""
    label = f"{row['title']} @ {row['company']}"
    stats[outcome.outcome] += 1
    if outcome.outcome == "applied":
        db.set_status(row["id"], status.APPLIED, f"score {score:.0f}", applied_via=channel)
        print(f"  APPLIED      {score:3.0f}  {label}", flush=True)
        return True
    if outcome.outcome == "dry_run_ok":
        db.set_status(row["id"], status.QUEUED, f"dry run: filled every step up to Submit (score {score:.0f})")
        print(f"  would apply  {score:3.0f}  {label}  (form filled up to Submit)", flush=True)
    elif outcome.outcome == "needs_answers":
        db.set_status(row["id"], status.NEEDS_ANSWERS, NEEDS_ANSWERS_PREFIX + (outcome.question or ""))
        print(f"  needs answer      {label}: {outcome.question}", flush=True)
    elif outcome.outcome == "already_applied":
        db.set_status(row["id"], status.DUPLICATE, f"already applied on {channel} earlier")
    elif outcome.outcome == "company_site":
        db.set_status(row["id"], status.MANUAL, "applies on the company's site")
        print(f"  company site      {label}", flush=True)
    elif outcome.outcome == "closed":
        db.set_status(row["id"], status.SKIPPED, "job closed: no longer accepting applications")
        print(f"  closed            {label}", flush=True)
    else:
        db.set_status(row["id"], status.FAILED, outcome.detail)
        print(f"  failed            {label}: {outcome.detail}", flush=True)
    return False


def run_linkedin(dry_run: bool = False, max_apply: int | None = None, max_pages: int = 2,
                 search: bool = True) -> Counter:
    """Searches LinkedIn for Easy Apply jobs and applies.

    A dry run fills every step of each form up to "Submit application", then discards it.
    """
    profile, rules = load_profile(), load_rules()
    book, db = make_book(profile, rules), Database()
    stats: Counter = Counter()
    trace = bool(os.environ.get("JOBBOT_TRACE"))
    left = remaining_today(db, rules.limits, "linkedin")
    if max_apply is not None:
        left = min(left, max_apply)
    if left <= 0 and not dry_run:
        print("LinkedIn daily limit reached; nothing to do today.")
        return stats

    with open_browser(site="linkedin") as context:
        page = first_page(context)
        if not is_logged_in(page, SITES["linkedin"]) and not auto_login(context, SITES["linkedin"]):
            alert("LinkedIn session expired. Run: python -m jobbot login linkedin")
            return stats
        stats["requeued"] = _requeue_answered(db, book, "linkedin") + requeue_failed(db, "linkedin")

        try:
            if search:
                print("Searching LinkedIn (Easy Apply only)...", flush=True)
            for job in linkedin.search(page, rules.search, max_pages) if search else []:
                job_id, new = db.upsert_job("linkedin", job.job_id, job.url, job.title, job.company,
                                            location=job.location, meta=json.dumps({"posted": job.posted}))
                if not new:
                    continue
                stats["found"] += 1
                result = evaluate(JobPosting(job.title, job.company, job.location), rules.match)
                if result.rejected_by not in (None, "score"):
                    db.set_status(job_id, status.SKIPPED, result.summary())
                    stats["skipped"] += 1
        except linkedin.RateLimited as e:
            print(f"  {e}; continuing with the jobs found so far.", flush=True)
        if search:
            print(f"Found {stats['found']} new jobs, {stats['skipped']} ruled out by your rules.", flush=True)

        for row in db.jobs_with_status(status.NEW, status.QUEUED, site="linkedin"):
            if left <= 0:   # a dry run walks a whole form per job, so it is capped too
                break
            label = f"{row['title']} @ {row['company']}"
            try:
                pause((2, 5))   # LinkedIn rate-limits rapid detail requests
                details = linkedin.fetch_details(page, row["external_id"])
            except linkedin.RateLimited as e:
                print(f"  {e}; stopping. Remaining jobs stay queued.", flush=True)
                break
            if details is None:
                db.set_status(row["id"], status.FAILED, "job details did not load")
                stats["failed"] += 1
                continue
            posting = JobPosting(row["title"], row["company"], row["location"] or "", details.description,
                                 seniority=details.seniority)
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

            if trace:
                print(f"  -> {label}", flush=True)
            try:
                outcome = linkedin.apply(page, row["url"], book, profile, rules.limits,
                                         seen_at=f"{label} (linkedin)", dry_run=dry_run, trace=trace)
            except linkedin.RateLimited as e:
                print(f"  {e}; stopping. Remaining jobs stay queued.", flush=True)
                break
            except PlaywrightError as e:
                if "ERR_HTTP_RESPONSE_CODE_FAILURE" in str(e):   # LinkedIn refusing pages: back off
                    print("  LinkedIn refused the job page (likely rate-limiting); stopping. "
                          "Remaining jobs stay queued.", flush=True)
                    break
                outcome = ApplyResult("failed", f"{str(e).splitlines()[0]} ({linkedin.save_debug(page, 'apply error')})")
            if _record(db, row, outcome, result.score, "linkedin", stats) or outcome.outcome == "dry_run_ok":
                left -= 1
            pause(rules.limits.application_delay_sec if outcome.outcome == "applied" and left > 0
                  else rules.limits.action_delay_sec)
    db.close()
    return stats
