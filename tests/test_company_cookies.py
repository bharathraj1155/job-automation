"""Cookie banners on company pages (headless Brave; skipped if Brave is not installed)."""
import pytest
from playwright.sync_api import sync_playwright

from jobbot.browser import find_brave
from jobbot.sites import company

pytestmark = pytest.mark.skipif(find_brave() is None, reason="needs Brave")

# Shaped like the Poornatha / Zoho Recruit banner: generated class names, three buttons.
ZOHO_BANNER = """
<div class="x9f3k2"><h1>Technology & Operations Intern</h1><a href="#" role="button">I'm interested</a></div>
<div class="zr-a81bc">
  <p>We use cookies to improve your experience. Accept all, decline non-essential, or manage your preferences.</p>
  <button onclick="window.clicked='manage'">Manage cookies</button>
  <button onclick="window.clicked='accept'">Accept all</button>
  <button onclick="window.clicked='decline'">Decline non-essential</button>
</div>"""
ACCEPT_ONLY = """<div id="cookie-notice"><p>This site uses cookies.</p>
  <button onclick="window.clicked='accept'">Got it</button></div>"""
NO_BANNER = """<form><p>Apply with your resume</p><input type=email><button onclick="window.clicked='submit'">
  Accept terms</button></form>"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=str(find_brave()), headless=True)
        yield b
        b.close()


@pytest.mark.parametrize("html, clicked", [
    (ZOHO_BANNER, "decline"),    # optional cookies declined, never "Accept all"
    (ACCEPT_ONLY, "accept"),     # no way to decline: accepted so the page can be used
    (NO_BANNER, None),           # nothing that looks like a cookie banner is touched
])
def test_cookie_banner(browser, html, clicked):
    page = browser.new_page()
    page.set_content(f"<html><body>{html}</body></html>")
    company.handle_cookies(page)
    assert page.evaluate("() => window.clicked || null") == clicked
    page.close()
