"""Pause windows: times when the bot must not apply (`python -m jobbot pause 15:00 17:00`).

Stored in data/pause.json, so they hold across restarts: a loop that starts inside a window
waits for it to end, and a run that is going when a window begins is stopped.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .config import DATA_DIR

PAUSE_PATH = DATA_DIR / "pause.json"


def windows() -> list[tuple[datetime, datetime]]:
    try:
        raw = json.loads(PAUSE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for w in raw if isinstance(raw, list) else []:
        try:
            out.append((datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _save(items: list[tuple[datetime, datetime]]) -> None:
    PAUSE_PATH.write_text(json.dumps([{"start": s.isoformat(timespec="minutes"), "end": e.isoformat(timespec="minutes")}
                                      for s, e in items], indent=2), encoding="utf-8")


def add(start: datetime, end: datetime) -> None:
    """Adds a window and drops the ones already over."""
    if end <= start:
        end += timedelta(days=1)   # "22:00 06:00" runs overnight
    now = datetime.now()
    _save([w for w in windows() if w[1] > now] + [(start, end)])


def clear() -> None:
    _save([])


def paused_until(now: datetime | None = None) -> datetime | None:
    """End of the pause window `now` falls in (the latest, if windows overlap), else None."""
    now = now or datetime.now()
    ends = [e for s, e in windows() if s <= now < e]
    return max(ends) if ends else None
