"""A hung company page is skipped after its wall-clock cap instead of stalling the whole cycle.

Seen 2026-11-04..09: easyofficesoftware.com/career froze every company cycle until the loop's
45-minute silence watchdog killed it, so the jobs after it were never tried.
"""
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from jobbot import db as dbmod
from jobbot import run_company, watchdog
from jobbot.browser import find_brave
from jobbot.config import load_rules
from jobbot.db import Database
from jobbot.sites import ApplyResult


def test_watchdog_fires_only_when_the_block_outlives_the_deadline():
    hits = []
    with watchdog.Watchdog(0.05, lambda: hits.append("fired")) as dog:
        time.sleep(0.4)
    assert dog.fired and hits == ["fired"]
    with watchdog.Watchdog(5, lambda: hits.append("late")) as quick:
        pass
    time.sleep(0.1)
    assert not quick.fired and hits == ["fired"]


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows process tree")
def test_descendants_finds_the_processes_this_one_started():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        found = watchdog.descendants(os.getpid())
        assert found[child.pid] == "python.exe"
        assert child.pid not in watchdog.descendants(child.pid)   # a process is not its own descendant
        # Only browsers are ever killed, never the python child or Playwright's driver.
        assert child.pid not in watchdog.browser_pids()
    finally:
        child.kill()
        child.wait()


def test_descendants_follows_the_whole_tree_and_ignores_strangers():
    table = {1: (0, "system"), 10: (1, "python.exe"), 20: (10, "node.exe"), 30: (20, "brave.exe"),
             31: (30, "brave.exe"), 40: (1, "brave.exe")}   # 40: the user's own Brave
    assert watchdog.descendants(10, table) == {20: "node.exe", 30: "brave.exe", 31: "brave.exe"}


@pytest.mark.skipif(find_brave() is None, reason="needs Brave")
def test_kill_browser_frees_a_stuck_playwright_call():
    """A tab frozen by its own scripts holds `evaluate` forever; killing the browser makes it raise."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        page = browser.new_page()
        page.set_content("<p>frozen</p>")
        assert watchdog.browser_pids()   # Brave runs under this process, where the watchdog looks
        started = time.monotonic()
        dog = watchdog.Watchdog(2, watchdog.kill_browser)
        with pytest.raises(PlaywrightError), dog:
            page.evaluate("() => { while (true) {} }")
        assert dog.fired and time.monotonic() - started < 15
        with pytest.raises(PlaywrightError):   # the browser is gone, as run_company expects after a hang
            browser.new_page()
    # Playwright shut down cleanly, so the runner can open a fresh browser.
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        assert browser.new_page().evaluate("1 + 1") == 2
        browser.close()


HANG = "https://hung.example.com/career"
URLS = ["https://a.example.com/apply", HANG, "https://c.example.com/apply"]


class FakePage:
    def close(self):
        pass


class FakeContext:
    def __init__(self):
        self.pages = [FakePage()]
        self.timeouts = {}

    def set_default_timeout(self, ms):
        self.timeouts["action"] = ms

    def set_default_navigation_timeout(self, ms):
        self.timeouts["navigation"] = ms


def test_hung_page_is_skipped_and_the_cycle_goes_on(tmp_path, monkeypatch):
    db = Database(tmp_path / "t.db")
    ids = []
    for i, url in enumerate(URLS):
        job_id, _ = db.upsert_job("linkedin", f"j{i}", url, f"Python Developer {i}", f"Company {i}")
        db.set_status(job_id, dbmod.MANUAL, "apply on the company site")
        ids.append(job_id)
    monkeypatch.setattr(db, "close", lambda: None)   # inspect it after the run

    rules = load_rules()
    rules.limits.job_timeout_min = 0.5 / 60   # half a second is "hung" here
    killed = threading.Event()
    opened: list[FakeContext] = []
    log: list[str] = []

    @contextmanager
    def fake_open_browser(**kwargs):
        ctx = FakeContext()
        opened.append(ctx)
        yield ctx

    def fake_apply(page, url, book, profile, limits, seen_at, dry_run=False, trace=False):
        log.append(url)
        if url == HANG:
            # Stuck like a frozen tab: only the watchdog killing the browser lets it return.
            assert killed.wait(10), "the watchdog never fired"
            raise PlaywrightError("Target page, context or browser has been closed")
        return ApplyResult("company_site", "no application form found")

    monkeypatch.setattr(run_company, "open_browser", fake_open_browser)
    monkeypatch.setattr(run_company, "kill_browser", lambda: (killed.set(), 1)[1])
    monkeypatch.setattr(run_company.company, "apply", fake_apply)
    monkeypatch.setattr(run_company, "Database", lambda: db)
    monkeypatch.setattr(run_company, "load_rules", lambda: rules)
    monkeypatch.setattr(run_company, "make_book", lambda profile, rules: None)
    monkeypatch.setattr(run_company, "evaluate",
                        lambda job, match: SimpleNamespace(rejected_by=None, summary=lambda: ""))
    monkeypatch.setattr(run_company, "pause", lambda delay: None)
    monkeypatch.setattr(run_company, "RESTART_WAIT_SEC", 0)

    started = time.monotonic()
    stats = run_company.run_company()
    assert time.monotonic() - started < 8   # the hang cost the cap, not the 45-minute loop watchdog

    assert sorted(log) == sorted(URLS)   # every job was tried, including the one after the hang
    assert stats == Counter(company_site=2, failed=1)
    hung = db.get_job(ids[1])
    assert hung["status"] == dbmod.MANUAL
    assert hung["status_detail"] == run_company.TRIED + "failed: the page hung for 0.00833333 minutes; skipped"
    for job_id in (ids[0], ids[2]):
        assert db.get_job(job_id)["status_detail"] == run_company.TRIED + "no application form found"
    # The killed browser was replaced by a fresh one, with the per-page timeouts set on both.
    assert len(opened) == 2
    for ctx in opened:
        assert ctx.timeouts == {"action": rules.limits.action_timeout_sec * 1000,
                                "navigation": rules.limits.page_load_timeout_sec * 1000}
    db.conn.close()


def test_a_browser_that_dies_on_its_own_is_reopened(tmp_path, monkeypatch):
    """Crashes seen on 2026-11-07/08: TargetClosedError mid-apply used to end the cycle."""
    db = Database(tmp_path / "t.db")
    job_id, _ = db.upsert_job("linkedin", "j1", URLS[0], "Python Developer", "Company")
    db.set_status(job_id, dbmod.MANUAL, "apply on the company site")
    other, _ = db.upsert_job("linkedin", "j2", URLS[2], "Data Engineer", "Other Co")
    db.set_status(other, dbmod.MANUAL, "apply on the company site")
    monkeypatch.setattr(db, "close", lambda: None)
    opened: list[FakeContext] = []

    @contextmanager
    def fake_open_browser(**kwargs):
        ctx = FakeContext()
        opened.append(ctx)
        yield ctx

    class DeadContext(FakeContext):
        @property
        def pages(self):
            raise PlaywrightError("Target page, context or browser has been closed")

    def fake_apply(page, url, book, profile, limits, seen_at, dry_run=False, trace=False):
        if url == URLS[0]:
            opened[-1].__class__ = DeadContext   # the browser is gone from here on
            raise PlaywrightError("Page.goto: Target page, context or browser has been closed")
        return ApplyResult("company_site", "no application form found")

    monkeypatch.setattr(run_company, "open_browser", fake_open_browser)
    monkeypatch.setattr(run_company.company, "apply", fake_apply)
    monkeypatch.setattr(run_company.company, "save_debug", lambda page, reason: "debug-file")
    monkeypatch.setattr(run_company, "Database", lambda: db)
    monkeypatch.setattr(run_company, "make_book", lambda profile, rules: None)
    monkeypatch.setattr(run_company, "evaluate",
                        lambda job, match: SimpleNamespace(rejected_by=None, summary=lambda: ""))
    monkeypatch.setattr(run_company, "pause", lambda delay: None)
    monkeypatch.setattr(run_company, "RESTART_WAIT_SEC", 0)

    stats = run_company.run_company()
    assert stats == Counter(company_site=1, failed=1)
    assert len(opened) == 2
    assert db.get_job(job_id)["status_detail"].startswith(run_company.TRIED + "failed: Page.goto")
    assert db.get_job(other)["status_detail"] == run_company.TRIED + "no application form found"
    db.conn.close()
