"""Human-like delays and daily application limits."""
from __future__ import annotations

import random
import time

from .config import Limits
from .db import Database


def pause(delay_range: tuple[float, float]) -> None:
    time.sleep(random.uniform(*delay_range))


def remaining_today(db: Database, limits: Limits, channel: str) -> int:
    """Applications left today for a channel (naukri, linkedin, company_sites, ...)."""
    cap = limits.per_site_daily.get(channel, 0)
    return max(0, cap - db.applied_today(channel))
