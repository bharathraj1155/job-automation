"""One module per job site, plus what they share."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from playwright.sync_api import Error as PlaywrightError, Page

from ..config import DATA_DIR

DEBUG_DIR = DATA_DIR / "debug"


@dataclass
class ApplyResult:
    # applied | needs_answers | company_site | already_applied | dry_run_ok | failed
    outcome: str
    detail: str = ""
    question: str | None = None
    filled: list[tuple[str, str, str]] = field(default_factory=list)   # (question, answer, source)
    forms: list[str] = field(default_factory=list)   # form links the site showed after submitting


def save_debug(page: Page, site: str, reason: str) -> str:
    """Saves the page's HTML and a screenshot so a failure can be looked at later."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-")[:40]
    stem = DEBUG_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{site}-{slug}"
    try:
        stem.with_suffix(".html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(stem.with_suffix(".png")), full_page=False, timeout=15_000)
    except PlaywrightError:
        pass
    return stem.name
