"""Command line: python -m jobbot <command>."""
from __future__ import annotations

import argparse
import sys

from .config import load_profile, load_rules, missing_fields


def cmd_doctor(args) -> int:
    ok = True
    try:
        profile = load_profile()
        print("profile.yaml  OK")
    except Exception as e:  # noqa: BLE001 - show any config error plainly
        print(f"profile.yaml  ERROR: {e}")
        return 1
    try:
        load_rules()
        print("rules.yaml    OK")
    except Exception as e:  # noqa: BLE001
        print(f"rules.yaml    ERROR: {e}")
        ok = False
    from .answers import AnswerBook
    try:
        book = AnswerBook(profile)
        print(f"answers.yaml  OK ({len(book.answered)} answered, {len(book.unanswered())} waiting for you in tobeanswered.yaml)")
    except Exception as e:  # noqa: BLE001
        print(f"answers.yaml  ERROR: {e}")
        ok = False

    if profile.resume_file.exists():
        print(f"resume        OK ({profile.resume_file.name})")
    else:
        print(f"resume        MISSING: {profile.resume_file}")
        ok = False
    for name in missing_fields(profile):
        print(f"  TODO in profile.yaml: {name} (many forms ask for this)")

    from .db import Database
    Database().close()
    print("database      OK")
    return 0 if ok else 1


def cmd_login(args) -> int:
    from .browser import SITES, first_page, is_logged_in, open_browser, wait_for_login
    names = list(SITES) if args.site == "all" else [args.site]
    for name in names:
        site = SITES[name]
        with open_browser(site=name) as context:   # each site has its own profile copy
            if is_logged_in(first_page(context), site):
                print(f"{name}: already logged in")
                continue
            print(f"{name}: log in in the browser window (complete any OTP). "
                  f"The bot notices when you're done; waiting up to {args.timeout // 60} min...", flush=True)
            ok = wait_for_login(context, site, args.timeout)
            print(f"{name}: {'logged in, session saved' if ok else 'NOT logged in (timed out), run login again'}")
    return 0


def cmd_import_brave(args) -> int:
    from .browser import FileInUse, import_brave_logins
    try:
        dest = import_brave_logins(load_rules().browser.import_from_profile)
    except (FileInUse, FileNotFoundError) as e:
        print(e)
        return 1
    print(f"Copied your Brave logins into the bot's profile ({dest}).")
    print("Run `python -m jobbot check-login` to see which sites are signed in.")
    return 0


def cmd_check_login(args) -> int:
    from .browser import SITES, first_page, is_logged_in, open_browser
    names = args.sites or list(SITES)
    if unknown := [n for n in names if n not in SITES]:
        print(f"Unknown site: {', '.join(unknown)}. Choose from {', '.join(SITES)}.")
        return 2
    for name in names:
        with open_browser(headless=args.headless, site=name) as context:
            page = first_page(context)
            try:
                state = "logged in" if is_logged_in(page, SITES[name]) else "not logged in"
            except Exception as e:  # noqa: BLE001 - one site failing should not stop the rest
                state = f"error: {e.__class__.__name__}: {str(e).splitlines()[0]}"
            print(f"{name:10} {state}  ({page.url})", flush=True)
    return 0


def cmd_match(args) -> int:
    from .matcher import JobPosting, evaluate
    description = open(args.file, encoding="utf-8").read() if args.file else ""
    job = JobPosting(args.title, args.company, args.location, description, args.exp)
    print(evaluate(job, load_rules().match).summary())
    return 0


def cmd_answer(args) -> int:
    from .answers import AnswerBook
    book = AnswerBook(load_profile(), skill_aliases=load_rules().match.skill_aliases())
    found = book.answer(args.question, args.options, args.numeric)
    print(f"{found.value!r}  (from {found.source})" if found else "No answer: the bot would skip this job and ask you.")
    return 0


def cmd_questions(args) -> int:
    from .answers import AnswerBook
    waiting = AnswerBook(load_profile()).unanswered()
    if not waiting:
        print("No questions waiting for answers.")
    for e in waiting:
        opts = f"  options: {e['options']}" if e.get("options") else ""
        print(f"- {e['question']}{opts}")
    if waiting:
        print("\nAnswer them in config/tobeanswered.yaml; answered ones move to config/answers.yaml.")
    return 0


def cmd_status(args) -> int:
    from .db import Database
    from .pacing import remaining_today
    db, limits = Database(), load_rules().limits
    rows = db.status_counts()
    if not rows:
        print("No jobs yet.")
    for r in rows:
        print(f"{r['site']:15} {r['status']:15} {r['n']}")
    print("\nApplications left today:")
    for channel, cap in limits.per_site_daily.items():
        print(f"  {channel:15} {remaining_today(db, limits, channel)}/{cap}")
    db.close()
    return 0


def _already_running(site: str) -> bool:
    """One loop per site: the logon task must not start a second copy. Writes this loop's lock."""
    import os
    from .config import DATA_DIR
    lock = DATA_DIR / "locks" / f"{site}.pid"
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists():
        try:
            old = int(lock.read_text())
            if old != os.getpid() and _pid_alive(old, since=lock.stat().st_mtime):
                return True
        except ValueError:
            pass
    lock.write_text(str(os.getpid()))
    return False


def _pid_alive(pid: int, since: float | None = None) -> bool:
    """Read-only check that pid is a live python process (started before `since`, the lock's write time).
    After a reboot Windows reuses PIDs, so a bare liveness check mistakes e.g. Defender for our loop.
    (Never os.kill(pid, 0) on Windows: it terminates the process.)"""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        if code.value != 259:   # STILL_ACTIVE
            return False
        name = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) and \
                not name.value.lower().endswith(("python.exe", "pythonw.exe")):
            return False
        if since is not None:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
                ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
                started = ticks / 10_000_000 - 11_644_473_600   # FILETIME (1601, 100 ns) -> Unix seconds
                if started > since + 5:   # started after the lock was written: a reused PID
                    return False
        return True
    finally:
        kernel32.CloseHandle(handle)


STUCK_AFTER_MIN = 45   # a run that prints nothing for this long is hung (seen: a careers page that never settled)


def _run_cycle(cmd: list[str]) -> int | None:
    """Runs one cycle, passing its output through. Returns its exit code, or None when it went
    silent for STUCK_AFTER_MIN minutes and was stopped together with its browser."""
    import subprocess
    import threading
    import time
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    last = [time.monotonic()]

    def forward() -> None:
        for line in iter(proc.stdout.readline, b""):
            last[0] = time.monotonic()
            sys.stdout.buffer.write(line)
            sys.stdout.flush()

    reader = threading.Thread(target=forward, daemon=True)
    reader.start()
    from .pause import paused_until
    while proc.poll() is None:
        stuck = time.monotonic() - last[0] > STUCK_AFTER_MIN * 60
        if stuck or paused_until():
            # /T takes the whole tree: the real Python behind the venv launcher, Playwright and Brave.
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            proc.wait()
            reader.join(timeout=5)
            return None if stuck else PAUSED
        time.sleep(5)
    reader.join(timeout=5)
    return proc.returncode


PAUSED = -999   # _run_cycle: stopped because a pause window began


def _sleep_through_pause(site: str) -> None:
    """Waits while a pause window (`jobbot pause`) is on; re-reads it, so a new or cleared pause counts."""
    import time
    from .pause import paused_until
    announced = None
    while (until := paused_until()) is not None:
        if until != announced:
            print(f"[{site}] paused until {until:%H:%M}", flush=True)
            announced = until
        time.sleep(30)
    if announced:
        print(f"[{site}] pause over; resuming", flush=True)


def cmd_loop(args) -> int:
    """Runs one site again and again: search, apply, retry; waits between cycles.
    `loop all` takes the sites in turn, one per cycle, so only one browser is open at a time
    (five Brave windows at once made an 8 GB laptop page and its screen flicker)."""
    import random
    import subprocess
    import time
    from datetime import datetime, timedelta
    from .report import write_report
    from .runner import RUNNERS
    if _already_running(args.site):
        print(f"[{args.site}] a loop is already running; not starting another", flush=True)
        return 0
    sites = list(RUNNERS) if args.site == "all" else [args.site]
    end = datetime.now() + timedelta(hours=args.hours)
    print(f"[{args.site}] looping until {end:%H:%M}"
          + (f", one site at a time: {', '.join(sites)}" if len(sites) > 1 else ""), flush=True)
    cycle = 0
    while datetime.now() < end:
        _sleep_through_pause(args.site)
        site = sites[cycle % len(sites)]
        cycle += 1
        print(f"\n===== [{args.site}] cycle {cycle}" + (f" ({site})" if len(sites) > 1 else "")
              + f" at {datetime.now():%H:%M:%S} =====", flush=True)
        # Each cycle is a fresh process, so code fixes made during a long loop take effect.
        code = _run_cycle([sys.executable, "-m", "jobbot", "run", site, "--pages", str(args.pages)])
        print(f"[{args.site}] cycle {cycle}: " + ("done" if code == 0 else
              f"stopped: no progress for {STUCK_AFTER_MIN} minutes (a page hung)" if code is None else
              "stopped for your pause" if code == PAUSED else
              f"crashed (exit {code})"), flush=True)
        if code == PAUSED:
            continue   # straight back to waiting; the pause decides when the next cycle starts
        try:
            write_report()
        except Exception as e:   # noqa: BLE001 - a report problem must not stop applying
            print(f"[{args.site}] report not written: {e}", flush=True)
        wait = random.uniform(args.min_wait, args.max_wait) * 60
        if datetime.now() + timedelta(seconds=wait) >= end:
            break
        print(f"[{args.site}] next cycle at {datetime.now() + timedelta(seconds=wait):%H:%M}", flush=True)
        time.sleep(wait)
    print(f"[{args.site}] loop finished after {cycle} cycle(s)", flush=True)
    return 0


def cmd_set_login(args) -> int:
    """Stores a site's username and password in Windows Credential Manager (typed by you)."""
    import getpass
    from .credentials import set_login
    if args.site == "indeed":
        print("Indeed only signs in with emailed codes, so it cannot log back in by itself.")
        return 1
    username = input(f"{args.site} username / email: ").strip()
    password = getpass.getpass(f"{args.site} password (not shown): ")
    if not username or not password:
        print("Nothing stored.")
        return 1
    set_login(args.site, username, password)
    print(f"Stored. Check it with: python -m jobbot test-login {args.site}")
    return 0


def cmd_test_login(args) -> int:
    """Logs in with the stored password from an EMPTY browser profile, leaving the bot's own alone."""
    import shutil
    import tempfile
    from pathlib import Path
    from .browser import SITES, auto_login, open_browser
    tmp = Path(tempfile.mkdtemp(prefix=f"jobbot-login-{args.site}-"))
    try:
        with open_browser(user_data_dir=tmp) as context:
            ok = auto_login(context, SITES[args.site])
        print(f"{args.site}: {'automatic login WORKS' if ok else 'automatic login did NOT work (see message above)'}")
        return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_set_claude_token(args) -> int:
    import getpass
    from .credentials import set_claude_token
    token = getpass.getpass("Paste the token from `claude setup-token` (not shown): ").strip()
    if not token:
        print("Nothing stored.")
        return 1
    set_claude_token(token)
    print("Stored. Check it with: python -m jobbot test-claude")
    return 0


def cmd_test_claude(args) -> int:
    from . import ai
    if not ai.find_claude():
        print("Claude Code was not found on this PC.")
        return 1
    got = ai.ask("Are you willing to work in a fast-paced startup environment?", ["Yes", "No"])
    print(f"Claude answered: {got.value}" if got else "Claude did not answer (token missing, expired, or no reply).")
    return 0 if got else 1


def cmd_report(args) -> int:
    from .report import write_report
    print(write_report())
    return 0


def cmd_pause(args) -> int:
    from datetime import datetime
    from . import pause
    if args.clear:
        pause.clear()
        print("All pauses cleared; the loops resume within a minute.")
        return 0
    if args.start and args.end:
        day = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else datetime.now().date()
        start = datetime.combine(day, datetime.strptime(args.start, "%H:%M").time())
        end = datetime.combine(day, datetime.strptime(args.end, "%H:%M").time())
        pause.add(start, end)
    items = [w for w in pause.windows() if w[1] > datetime.now()]
    if not items:
        print("No pause set.")
    for s, e in items:
        state = "  (now)" if s <= datetime.now() < e else ""
        print(f"Paused {s:%d %b %H:%M} - {e:%d %b %H:%M}{state}")
    return 0


def cmd_todo(args) -> int:
    from .todo import serve
    serve(open_browser=not args.no_browser)
    return 0


def _sweep_forms() -> None:
    """Saves the forms that new jobs ask you to fill, and tells you (never stops a cycle)."""
    from . import form_requests
    from .db import Database
    try:
        db = Database()
        try:
            new = form_requests.sweep(db)
        finally:
            db.close()
    except Exception as e:   # a notification problem must not lose the cycle's work
        print(f"Form check failed: {e}", flush=True)
        return
    if new:
        print(f"{len(new)} new form(s) to fill: see `python -m jobbot forms` or your apply-yourself list.")


def cmd_forms(args) -> int:
    from . import form_requests
    from .db import Database
    db = Database()
    if args.scan:
        new = form_requests.sweep(db, notify_you=not args.quiet)
        print(f"{len(new)} new form(s) saved.")
    rows = form_requests.open_forms(db)
    for r in rows:
        score = f"{r['score']:3.0f}" if r["score"] is not None else "  -"
        print(f"{score}  {r['title'][:45]:45}  {r['company'][:25]:25}  ({r['site']}, job {r['status']})")
        print(f"     {r['url']}")
        if r["context"]:
            print(f"     \"{r['context']}\"")
    print(f"\n{len(rows)} form(s) waiting for you. Mark them done in your apply-yourself list (python -m jobbot todo).")
    db.close()
    return 0


def cmd_run(args) -> int:
    from .runner import get_runner
    stats = get_runner(args.site)(dry_run=args.dry_run, max_apply=args.max, max_pages=args.pages,
                                  search=not args.queue_only)
    print("\nSummary: " + (", ".join(f"{k} {v}" for k, v in sorted(stats.items()) if v) or "nothing new"))
    _sweep_forms()
    from .answers import AnswerBook
    waiting = AnswerBook(load_profile()).unanswered()
    if waiting:
        print(f"{len(waiting)} question(s) wait for your answer in config/tobeanswered.yaml "
              "(see: python -m jobbot questions).")
    return 0


def cmd_jobs(args) -> int:
    from .db import Database
    db = Database()
    rows = db.jobs_with_status(*args.status)
    for r in rows[: args.limit]:
        score = f"{r['score']:3.0f}" if r["score"] is not None else "  -"
        print(f"{r['status']:13} {score}  {r['title'][:45]:45}  {r['company'][:25]:25}  {r['status_detail'] or ''}"[:200])
        if args.urls:
            print(f"{'':19}{r['apply_url'] or r['url']}")
    print(f"\n{len(rows)} job(s)")
    db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="python -m jobbot")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check config files, resume and database").set_defaults(func=cmd_doctor)

    p = sub.add_parser("login", help="log in to a site once; the session is saved")
    p.add_argument("site", choices=["naukri", "linkedin", "indeed", "foundit", "all"])
    p.add_argument("--timeout", type=int, default=600, help="seconds to wait for each login")
    p.set_defaults(func=cmd_login)

    sub.add_parser("import-brave", help="copy your Brave logins into the bot's browser (close Brave first)"
                   ).set_defaults(func=cmd_import_brave)

    p = sub.add_parser("check-login", help="check which sites have a saved session")
    p.add_argument("sites", nargs="*", metavar="site", help="naukri, linkedin, indeed, foundit (default: all)")
    p.add_argument("--headless", action="store_true",
                   help="hide the browser window (Naukri and Foundit block this)")
    p.set_defaults(func=cmd_check_login)

    p = sub.add_parser("match", help="test the match rules on a job")
    p.add_argument("--title", required=True)
    p.add_argument("--company", default="Test Company")
    p.add_argument("--location", default="")
    p.add_argument("--exp", default="", help='experience shown by the site, e.g. "0-2 Yrs"')
    p.add_argument("--file", help="text file with the job description")
    p.set_defaults(func=cmd_match)

    p = sub.add_parser("answer", help="test how the bot answers a form question")
    p.add_argument("question")
    p.add_argument("--options", nargs="+", help="choices, for dropdown or radio questions")
    p.add_argument("--numeric", action="store_true", help="the field only takes a number")
    p.set_defaults(func=cmd_answer)

    from .runner import RUNNERS
    p = sub.add_parser("loop", help="keep searching and applying on a site for some hours "
                                    "(`all`: every site in turn, one browser at a time)")
    p.add_argument("site", choices=[*RUNNERS, "all"])
    p.add_argument("--hours", type=float, default=3)
    p.add_argument("--pages", type=int, default=2)
    p.add_argument("--min-wait", type=float, default=15, help="minutes between cycles (min)")
    p.add_argument("--max-wait", type=float, default=25, help="minutes between cycles (max)")
    p.set_defaults(func=cmd_loop)

    p = sub.add_parser("run", help="search and apply on a site")
    p.add_argument("site", choices=list(RUNNERS))
    p.add_argument("--dry-run", action="store_true",
                   help="do everything except send (LinkedIn: fills each form up to Submit, then discards)")
    p.add_argument("--max", type=int, help="apply to at most this many jobs this run")
    p.add_argument("--pages", type=int, default=2, help="result pages per search (20 jobs each)")
    p.add_argument("--queue-only", action="store_true", help="skip searching; apply to jobs already queued")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("jobs", help="list jobs by status")
    p.add_argument("status", nargs="*", default=["queued", "applied", "needs_answers", "manual", "failed"],
                   help="new, queued, applied, needs_answers, manual, skipped, duplicate, failed")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--urls", action="store_true", help="show the link for each job")
    p.set_defaults(func=cmd_jobs)

    sub.add_parser("questions", help="list questions waiting for your answer").set_defaults(func=cmd_questions)

    p = sub.add_parser("set-login", help="store a site's password in Windows Credential Manager")
    p.add_argument("site", choices=["naukri", "linkedin", "foundit", "indeed"])
    p.set_defaults(func=cmd_set_login)
    p = sub.add_parser("test-login", help="check the stored password logs in (uses an empty browser profile)")
    p.add_argument("site", choices=["naukri", "linkedin", "foundit"])
    p.set_defaults(func=cmd_test_login)
    sub.add_parser("set-claude-token", help="store the token from `claude setup-token`").set_defaults(
        func=cmd_set_claude_token)
    sub.add_parser("test-claude", help="check Claude can answer new questions").set_defaults(func=cmd_test_claude)
    sub.add_parser("report", help="write data/report.html").set_defaults(func=cmd_report)
    p = sub.add_parser("pause", help="pause the bot between two times, e.g. `pause 15:00 17:00` (no times: list)")
    p.add_argument("start", nargs="?", help="HH:MM")
    p.add_argument("end", nargs="?", help="HH:MM")
    p.add_argument("--date", help="YYYY-MM-DD (default: today)")
    p.add_argument("--clear", action="store_true", help="remove every pause")
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("todo", help="open your apply-yourself list (jobs the bot could not finish)")
    p.add_argument("--no-browser", action="store_true", help="only serve the page; do not open it")
    p.set_defaults(func=cmd_todo)
    p = sub.add_parser("forms", help="list the forms companies ask you to fill")
    p.add_argument("--scan", action="store_true", help="look through the saved jobs first")
    p.add_argument("--quiet", action="store_true", help="with --scan: no Windows notification")
    p.set_defaults(func=cmd_forms)
    sub.add_parser("status", help="jobs by status and today's limits").set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
