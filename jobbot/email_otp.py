"""Reads a one-time login code from your Gmail, for the bot's automatic re-login.

Gmail must be signed in inside the bot's Brave profile for that site (data/brave_profile_<site>).
The code is read from the newest matching email in the last 15 minutes and typed into the
site's code box. Only used by browser.auto_login, for your own accounts.
"""
from __future__ import annotations

import re
import time
from urllib.parse import quote

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page

GMAIL = "https://mail.google.com/mail/u/0/"
# Who sends each site's codes (Gmail search terms).
SENDERS = {
    "naukri": "from:(naukri.com)",
    "linkedin": "from:(linkedin.com)",
    "foundit": "from:(foundit.in OR monsterindia.com)",
    "indeed": "from:(indeed.com)",
}
CODE = re.compile(r"(?:otp|code|pin|verification)[^0-9]{0,60}?\b(\d{4,8})\b|\b(\d{4,8})\b[^0-9]{0,40}?(?:is your|otp|code)",
                  re.I)
CODE_BOX = ("input[autocomplete='one-time-code'], input[name*=otp i], input[id*=otp i], input[name*=pin i], "
            "input[id*=pin i], input[name*=code i], input[id*=code i], input[placeholder*=otp i], "
            "input[placeholder*=code i], input[aria-label*=code i], input[aria-label*=otp i]")


def code_box(page: Page):
    """The visible one-time-code input on the page, or None."""
    box = page.locator(f"{CODE_BOX} >> visible=true")
    try:
        return box.first if box.count() else None
    except PlaywrightError:
        return None


def gmail_signed_in(context: BrowserContext) -> bool:
    tab = context.new_page()
    try:
        tab.goto(GMAIL, wait_until="domcontentloaded", timeout=60_000)
        tab.wait_for_timeout(5_000)
        return tab.url.startswith(GMAIL)
    except PlaywrightError:
        return False
    finally:
        tab.close()


def fetch_code(context: BrowserContext, site: str, timeout_s: float = 120) -> str | None:
    """Newest login code from `site` in Gmail (last 15 minutes), waiting up to `timeout_s` for it."""
    query = f"{SENDERS.get(site, site)} newer_than:15m"
    tab = context.new_page()
    try:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            tab.goto(f"{GMAIL}#search/{quote(query)}", wait_until="domcontentloaded", timeout=60_000)
            tab.wait_for_timeout(6_000)
            if not tab.url.startswith(GMAIL):
                return None   # Gmail is not signed in in this profile
            rows = tab.locator("tr.zA")   # message rows in Gmail's list view, newest first
            if rows.count():
                rows.first.click()
                tab.wait_for_timeout(4_000)
                match = CODE.search(tab.locator("body").inner_text()[:20000])
                if match:
                    return match.group(1) or match.group(2)
            tab.wait_for_timeout(10_000)   # the email may still be on its way
        return None
    except PlaywrightError:
        return None
    finally:
        tab.close()


def complete_with_email_code(context: BrowserContext, page: Page, site: str) -> bool:
    """If the page asks for a one-time code, fetches it from Gmail and submits it."""
    box = code_box(page)
    if box is None:
        # Some sites offer "Send OTP to email" / "Email me a code" first.
        for label in ("Send OTP to email", "Email me a code", "Send code to email", "Send OTP", "Get OTP"):
            button = page.get_by_role("button", name=re.compile(re.escape(label), re.I))
            if button.count() and button.first.is_visible():
                button.first.click()
                page.wait_for_timeout(3_000)
                break
        box = code_box(page)
    if box is None:
        return False
    code = fetch_code(context, site)
    if not code:
        print(f"  {site}: no login code found in Gmail", flush=True)
        return False
    box.fill(code)
    box.press("Enter")
    page.wait_for_timeout(5_000)
    return True
