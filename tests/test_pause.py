"""Pause windows: stored, matched against the clock, and obeyed by a running cycle."""
import sys
import time
from datetime import datetime, timedelta

import jobbot.__main__ as cli
from jobbot import pause


def test_windows_are_stored_and_matched(tmp_path, monkeypatch):
    monkeypatch.setattr(pause, "PAUSE_PATH", tmp_path / "pause.json")
    assert pause.paused_until() is None
    now = datetime.now().replace(second=0, microsecond=0)
    pause.add(now - timedelta(minutes=5), now + timedelta(hours=2))
    assert pause.paused_until() == now + timedelta(hours=2)
    assert pause.paused_until(now + timedelta(hours=3)) is None
    pause.clear()
    assert pause.paused_until() is None


def test_overnight_window_and_expired_windows_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(pause, "PAUSE_PATH", tmp_path / "pause.json")
    day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    pause.add(day.replace(hour=22), day.replace(hour=6))          # 22:00 -> 06:00 next day
    start, end = pause.windows()[-1]
    assert end - start == timedelta(hours=8)
    pause.add(day - timedelta(days=3), day - timedelta(days=2))    # already over: kept only until the next add
    pause.add(day.replace(hour=12), day.replace(hour=13))
    assert all(e > datetime.now() for _, e in pause.windows()[:-1])


def test_a_running_cycle_stops_when_a_pause_begins(tmp_path, monkeypatch):
    monkeypatch.setattr(pause, "PAUSE_PATH", tmp_path / "pause.json")
    now = datetime.now()
    pause.add(now - timedelta(minutes=1), now + timedelta(minutes=10))
    t = time.monotonic()
    code = cli._run_cycle([sys.executable, "-c", "import time; print('applying'); time.sleep(60)"])
    assert code == cli.PAUSED and time.monotonic() - t < 30
