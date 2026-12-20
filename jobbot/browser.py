"""Browser with a saved login session, plus CAPTCHA/OTP pauses.

The bot drives Brave (or Chrome, see `browser:` in rules.yaml) with its own
profile in data/<browser>_profile, never your everyday profile: Chromium
browsers refuse automation on their main profile, and the bot would fight you
for it. Your existing Brave logins are copied in with `import-brave`; for any
other site you log in once with `login <site>`. Passwords are never stored.

Run with a visible window: Naukri and Foundit answer headless browsers with
"Access Denied".
"""
from __future__ import annotations

import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page, sync_playwright

from .config import BrowserSettings, load_rules, profile_dir

BRAVE_USER_DATA = Path(os.environ.get("LOCALAPPDATA", "")) / "BraveSoftware" / "Brave-Browser" / "User Data"


@dataclass(frozen=True)
class Site:
    name: str
    login_url: str
    # A page that only works when signed in. If visiting it lands on a URL containing
    # any of `logged_out_markers`, the session is missing or expired.
    check_url: str
    logged_out_markers: tuple[str, ...]


SITES: dict[str, Site] = {
    "naukri": Site(
        "naukri",
        login_url="https://www.naukri.com/nlogin/login",
        check_url="https://www.naukri.com/mnjuser/homepage",
        logged_out_markers=("nlogin", "/login"),
    ),
    "linkedin": Site(
        "linkedin",
        login_url="https://www.linkedin.com/login",
        check_url="https://www.linkedin.com/feed/",
        logged_out_markers=("/login", "authwall", "/checkpoint", "/signup", "/uas/"),
    ),
    "indeed": Site(
        "indeed",
        login_url="https://secure.indeed.com/auth",
        check_url="https://profile.indeed.com/",
        logged_out_markers=("secure.indeed.com/auth", "/account/login"),
    ),
    "foundit": Site(
        "foundit",
        login_url="https://www.foundit.in/rio/login",
        check_url="https://www.foundit.in/seeker/dashboard",
        logged_out_markers=("/login", "/sign-out"),
    ),
}

_CHALLENGE_FRAMES = (
    'iframe[src*="recaptcha"]:not([src*="size=invisible"])',
    'iframe[src*="hcaptcha"]:not([src*="size=invisible"])',
    # An "invisible" CAPTCHA still opens a visible image puzzle when it doubts you.
    'iframe[src*="frame=challenge"]',
    'iframe[src*="recaptcha/api2/bframe"]',
    'iframe[title*="challenge" i]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[title*="captcha" i]',
)
_CHALLENGE_URL_MARKERS = ("/checkpoint/challenge", "/captcha", "/challenge")


class BrowserNotFound(RuntimeError):
    pass


class FileInUse(RuntimeError):
    pass


def find_brave() -> Path | None:
    for var in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        exe = Path(os.environ.get(var, "")) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
        if os.environ.get(var) and exe.is_file():
            return exe
    return None


@contextmanager
def open_browser(headless: bool = False, settings: BrowserSettings | None = None,
                 site: str | None = None, user_data_dir: Path | None = None) -> Iterator[BrowserContext]:
    """Opens the bot's browser profile in Brave or Chrome (the site's own copy when it has one).

    `user_data_dir` opens a different profile instead, e.g. an empty one to test logging in.
    """
    settings = settings or load_rules().browser
    user_data = user_data_dir or profile_dir(settings.name, site)
    user_data.mkdir(parents=True, exist_ok=True)
    options = dict(
        user_data_dir=str(user_data),
        headless=headless,
        viewport=None if not headless else {"width": 1366, "height": 850},
        args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
        locale="en-IN",
        timezone_id="Asia/Kolkata",
    )
    with sync_playwright() as pw:
        if settings.name == "brave":
            exe = Path(settings.executable) if settings.executable else find_brave()
            if not exe or not exe.is_file():
                raise BrowserNotFound("brave.exe not found; set browser.executable in rules.yaml")
            context = pw.chromium.launch_persistent_context(executable_path=str(exe), **options)
        else:
            try:
                context = pw.chromium.launch_persistent_context(channel="chrome", **options)
            except PlaywrightError:
                context = pw.chromium.launch_persistent_context(**options)
        _close_extra_tabs(context)
        try:
            yield context
        finally:
            try:
                _close_extra_tabs(context)
                context.close()
            except PlaywrightError:
                # The browser is already gone (crashed, or killed by a watchdog). Swallowing
                # this keeps the error that got us here visible instead of "BrowserContext.close".
                pass


def _close_extra_tabs(context: BrowserContext) -> None:
    """Keeps one tab. Brave restores the last session's tabs on every launch; left alone
    they pile up (old job pages, Naukri's apply pop-ups) and slow every page down."""
    for extra in context.pages[1:]:
        try:
            extra.close()
        except PlaywrightError:
            pass


def import_brave_logins(source_profile: str = "Default") -> Path:
    """Copies your Brave login cookies into the bot's Brave profile.

    Only the cookie database and `Local State` (which holds the key that decrypts
    the cookies for your Windows user) are copied: no passwords, history or
    bookmarks. Brave keeps the cookie file locked, so it must be fully closed.
    """
    src_cookies = BRAVE_USER_DATA / source_profile / "Network" / "Cookies"
    if not src_cookies.is_file():
        raise FileNotFoundError(f"No Brave cookies at {src_cookies}")
    try:
        data = src_cookies.read_bytes()
    except PermissionError:
        raise FileInUse("Brave is open. Close every Brave window (and Brave in the system tray), "
                        "then run this again.") from None

    dest = profile_dir("brave")
    dest_net = dest / "Default" / "Network"
    dest_net.mkdir(parents=True, exist_ok=True)
    dest_cookies = dest_net / "Cookies"
    try:
        dest_cookies.with_name("Cookies-journal").unlink(missing_ok=True)
        dest_cookies.write_bytes(data)
    except PermissionError:
        raise FileInUse("The bot's browser is open. Close it (or stop the bot), then run this again.") from None
    src_journal = src_cookies.with_name("Cookies-journal")
    if src_journal.is_file():
        shutil.copy2(src_journal, dest_cookies.with_name("Cookies-journal"))
    shutil.copy2(BRAVE_USER_DATA / "Local State", dest / "Local State")
    return dest


def first_page(context: BrowserContext) -> Page:
    return context.pages[0] if context.pages else context.new_page()


class BlockedError(RuntimeError):
    """The site's bot protection refused the page (Naukri and Foundit do this to headless browsers)."""


def is_blocked(page: Page) -> bool:
    try:
        return page.title().strip().lower() == "access denied"
    except PlaywrightError:   # the page was still navigating: not a block page
        return False


def is_logged_in(page: Page, site: Site) -> bool:
    try:
        page.goto(site.check_url, wait_until="domcontentloaded", timeout=45_000)
    except PlaywrightError:   # slow site: one more, longer try before giving up
        page.wait_for_timeout(5_000)
        page.goto(site.check_url, wait_until="domcontentloaded", timeout=90_000)
    page.wait_for_timeout(3_000)  # let client-side redirects finish
    if is_blocked(page):
        raise BlockedError(f"{site.name} returned Access Denied")
    return not any(marker in page.url for marker in site.logged_out_markers)


_USER_FIELD = ("input[type=email], input[name=session_key], input[id*=user i], input[name*=user i], "
               "input[placeholder*='email' i], input[placeholder*='username' i], input[placeholder*='phone' i]")
_PASSWORD_LOGIN = ("Login via Password", "Login with Password", "Use password", "Sign in with password")
_CONTINUE = ("Continue", "Next")


_OTP_LOGIN = ("Use OTP to Login", "Login with OTP", "Login via OTP", "Sign in with a code", "Email me a code")


def _click_first(page: Page, labels: tuple[str, ...], exact: bool = True) -> bool:
    for label in labels:
        for target in (page.get_by_role("button", name=label, exact=exact), page.get_by_text(label, exact=exact)):
            try:
                if target.count() and target.first.is_visible():
                    target.first.click()
                    page.wait_for_timeout(2_000)
                    return True
            except PlaywrightError:
                continue
    return False


def auto_login(context: BrowserContext, site: Site) -> bool:
    """Logs back in by itself. True when signed in afterwards.

    With a password stored by `set-login`: username + password. Without one: the site's
    "login with a code" option, using your profile email. Either way, a one-time code the site
    emails you is read from Gmail (signed in inside this browser profile; see email_otp.py).
    A CAPTCHA or a code that never arrives means False: the site is retried in a later cycle.
    """
    from .config import load_profile
    from .credentials import get_login
    from .email_otp import code_box, complete_with_email_code
    creds = get_login(site.name)
    page = first_page(context)
    try:
        page.goto(site.login_url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        if creds:
            username, password = creds
            _click_first(page, _PASSWORD_LOGIN)   # Foundit opens on OTP login
            page.locator(f"{_USER_FIELD} >> visible=true").first.fill(username)
            password_box = page.locator("input[type=password] >> visible=true")
            if not password_box.count():   # two-step forms ask for the username first
                _click_first(page, _CONTINUE)
            password_box.first.fill(password)
            password_box.first.press("Enter")
        else:
            # No password stored: log in with a code sent to your email, where the site offers it.
            _click_first(page, _OTP_LOGIN, exact=False)
            page.locator(f"{_USER_FIELD} >> visible=true").first.fill(load_profile().personal.email)
            if not _click_first(page, ("Send OTP", "Get OTP", "Continue", "Next", "Send code"), exact=False):
                page.keyboard.press("Enter")
                page.wait_for_timeout(2_000)
        deadline = time.monotonic() + 45
        code_tried = False
        while time.monotonic() < deadline and not _looks_signed_in(page.url, site):
            page.wait_for_timeout(1_000)
            if not code_tried and code_box(page) is not None:
                code_tried = True   # a one-time code (OTP / LinkedIn email PIN): read it from Gmail
                if not complete_with_email_code(context, page, site.name):
                    return False
                deadline = time.monotonic() + 30
                continue
            if code_box(page) is None and detect_challenge(page):
                print(f"  {site.name}: login shows a CAPTCHA / security check; retrying in a later cycle", flush=True)
                return False
        return is_logged_in(page, site)
    except PlaywrightError as e:
        print(f"  {site.name}: automatic login failed ({str(e).splitlines()[0]})", flush=True)
        return False


def _looks_signed_in(url: str, site: Site) -> bool:
    host = urlparse(url).hostname or ""
    domain = ".".join((urlparse(site.check_url).hostname or "").split(".")[-2:])
    return (host.endswith(domain) and not url.startswith(site.login_url)
            and not any(marker in url for marker in site.logged_out_markers))


def wait_for_login(context: BrowserContext, site: Site, timeout_sec: int = 600) -> bool:
    """Opens the login page and waits while you log in by hand.

    Never block on input() here: while Python is blocked, Playwright cannot
    service the browser, so popups such as "Sign in with Google" or OTP windows
    freeze ("Debugger paused in another tab"). Waiting through
    page.wait_for_timeout keeps it responsive.
    """
    page = first_page(context)
    page.goto(site.login_url, wait_until="domcontentloaded")
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            first_page(context).wait_for_timeout(2_000)
            candidate = next((p for p in context.pages if _looks_signed_in(p.url, site)), None)
            # Left the login pages: confirm on a page that needs a session. If that fails
            # (e.g. you opened the register page) it lands back on login and keeps waiting.
            if candidate and is_logged_in(candidate, site):
                return True
        except PlaywrightError:
            continue  # a tab closed or navigated mid-check
    return False


def detect_challenge(page: Page) -> str | None:
    """Returns a description if the page shows a CAPTCHA or security check, else None."""
    if any(marker in page.url for marker in _CHALLENGE_URL_MARKERS):
        return f"security check page ({page.url})"
    # Cloudflare's check hides its Turnstile iframe in a closed shadow root: go by title/text.
    try:
        if re.match(r"(just a moment|security check|attention required)", page.title().strip(), re.I) \
                or page.get_by_text("Additional Verification Required").count():
            return "Cloudflare human check"
    except PlaywrightError:
        pass
    for selector in _CHALLENGE_FRAMES:
        frame = page.locator(selector).first
        try:
            if frame.count() and frame.is_visible():
                box = frame.bounding_box()
                if box and box["height"] >= 50:
                    return "CAPTCHA on the page"
        except PlaywrightError:
            continue
    return None


def unattended() -> bool:
    """True when started by the scheduled task: never wait for a person, never beep."""
    return os.environ.get("JOBBOT_UNATTENDED") == "1"


def alert(message: str) -> None:
    """Prints a message and beeps so you notice even if the window is in the background."""
    print(f"\n>>> ACTION NEEDED: {message}", flush=True)
    if unattended():
        return
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1000, 300)
    except (ImportError, RuntimeError):
        print("\a", end="", flush=True)


def wait_for_human(page: Page, reason: str, timeout_sec: int,
                   done: Callable[[], bool] | None = None) -> bool:
    """Pauses until you clear a CAPTCHA/OTP in the browser window.

    `done` decides when the pause is over; by default, when no challenge is detected.
    Returns False if it was not cleared within `timeout_sec`.
    """
    if unattended():
        print(f"    {reason}: skipping (unattended mode; it is retried in a later cycle)", flush=True)
        return False
    done = done or (lambda: detect_challenge(page) is None)
    alert(f"{reason}. Solve it in the browser window; the bot waits up to {timeout_sec // 60} min.")
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        page.wait_for_timeout(3_000)
        try:
            if done():
                print("    Cleared, continuing.", flush=True)
                return True
        except PlaywrightError:
            continue  # page was navigating; check again
    print("    Not cleared in time, skipping.", flush=True)
    return False
