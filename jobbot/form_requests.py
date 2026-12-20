"""Jobs that ask you to fill a form ("Kindly fill this Google Form: forms.gle/..."): saved and shown to you.

After every cycle `sweep` reads the jobs that passed your rules: links to form sites (Google Forms,
Microsoft Forms, Typeform, Jotform, Tally, Zoho, Airtable, SurveyMonkey) in the description or as the
apply link, and wording such as "fill the form" without a link. Each form is saved once in the
form_requests table, a Windows notification tells you, and it goes to the top of your apply-yourself
list (`python -m jobbot todo`). The company loop also saves form links shown after it applies.
"""
from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime
from xml.sax.saxutils import escape

from .browser import alert
from .db import APPLIED, DUPLICATE, FAILED, MANUAL, NEEDS_ANSWERS, QUEUED, Database

# Form-builder links. The scheme is optional: descriptions often say just "forms.gle/abc".
_END = r"[^\s\"'<>()\[\]{},]+"
FORM_LINK = re.compile(
    r"(?<![\w.@/])(?:https?://)?(?:"
    r"forms\.gle/[\w-]+"
    r"|docs\.google\.com/forms/" + _END +
    r"|forms\.(?:office|microsoft)\.com/" + _END +
    r"|(?:[\w-]+\.)?typeform\.com/to/[\w-]+"
    r"|(?:form\.|www\.|eu\.)?jotform\.com/(?:form/)?\d+"
    r"|tally\.so/r/[\w-]+"
    r"|forms\.zohopublic\.(?:com|in)/" + _END +
    r"|zfrmz\.(?:com|in)/[\w-]+"
    r"|airtable\.com/(?:app\w+/)?shr\w+"
    r"|(?:www\.)?surveymonkey\.com/r/[\w-]+"
    r")", re.I)
# "Kindly fill the below form", "fill out the Google form", "Google Form" ...
ASKS = re.compile(r"\b(?:fill|filling|fill-up|complete|submit)\s+(?:out\s+|in\s+|up\s+)?(?:the\s+|this\s+|our\s+|"
                  r"below\s+|a\s+|given\s+|following\s+|attached\s+)?(?:below\s+)?(?:google\s+|application\s+)?form\b"
                  r"|\bgoogle\s+form\b", re.I)
# Only jobs that passed your rules; skipped ones (wrong role, too senior) are not worth a form.
WANTED = (QUEUED, APPLIED, MANUAL, NEEDS_ANSWERS, FAILED, DUPLICATE)
OPEN, FILLED, DISMISSED = "open", "filled", "dismissed"
FROM_DESCRIPTION, FROM_APPLY_LINK, FROM_PAGE, FROM_TEXT = (
    "job description", "apply link", "page after applying", "job text (no link: open the job)")
FROM_CHAT = "a question in Naukri's apply chat"
ASKED = "the company asks you to fill its form"   # status note of a job whose apply link is a form
TOAST_APP = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
MAX_TOASTS = 3     # more new forms than this at once: one summary notification


def clean(link: str) -> str:
    link = link.rstrip(".,;:!?*")
    return link if re.match(r"https?://", link, re.I) else "https://" + link


def links(text: str) -> list[str]:
    """Form links in `text`, in order, each once."""
    out: list[str] = []
    for m in FORM_LINK.finditer(text or ""):
        link = clean(m.group(0))
        if link not in out:
            out.append(link)
    return out


def is_form(url: str | None) -> bool:
    """True when the link itself opens a form."""
    return bool(url and FORM_LINK.match(url.strip()))


def context(text: str, start: int) -> str:
    """The sentence around a match, for the list ("Kindly fill your details in the google form below")."""
    snippet = " ".join(text[max(0, start - 120): start + 80].split())
    return snippet[:200]


def save(db: Database, job_id: int | None, url: str, source: str, note: str = "") -> int | None:
    """Saves a form once (by link). Returns its id when it is new."""
    now = datetime.now().isoformat(timespec="seconds")
    cur = db.conn.execute(
        "INSERT OR IGNORE INTO form_requests (job_id, url, source, context, found_at, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (job_id, url, source, note, now, OPEN, now))
    db.conn.commit()
    if not cur.rowcount:
        return None
    db.log_event(job_id, "form_request", url)
    return cur.lastrowid


def find_in_job(row) -> list[tuple[str, str, str]]:
    """(link, source, context) for each form a job asks for."""
    text = row["description"] or ""
    found = []
    if is_form(row["apply_url"]):
        found.append((clean(row["apply_url"]), FROM_APPLY_LINK, ""))
    for m in FORM_LINK.finditer(text):
        link = clean(m.group(0))
        if all(link != f[0] for f in found):
            found.append((link, FROM_DESCRIPTION, context(text, m.start())))
    if not found:
        m = ASKS.search(text)
        if m:
            found.append((row["apply_url"] or row["url"], FROM_TEXT, context(text, m.start())))
    return found


def sweep(db: Database, notify_you: bool = True) -> list[dict]:
    """Saves the forms in jobs that passed your rules; tells you about the new ones."""
    rows = db.conn.execute(
        f"SELECT * FROM jobs WHERE status IN ({', '.join('?' * len(WANTED))}) "
        "AND (description IS NOT NULL OR apply_url IS NOT NULL)", WANTED).fetchall()
    new = []
    for row in rows:
        for link, source, note in find_in_job(row):
            if save(db, row["id"], link, source, note):
                new.append({"url": link, "title": row["title"], "company": row["company"], "source": source})
    if new and notify_you:
        notify(new)
    return new


def save_from_page(db: Database, job_id: int, found: list[str], source: str = FROM_PAGE) -> list[dict]:
    """Forms the company site showed (after applying, or as its apply link); tells you about the new ones."""
    row = db.get_job(job_id)
    new = [{"url": u, "title": row["title"], "company": row["company"], "source": source}
           for u in found if save(db, job_id, u, source)]
    if new:
        notify(new)
    return new


def links_on_page(page) -> list[str]:
    """Form links in a browser page's text and its link targets."""
    from playwright.sync_api import Error as PlaywrightError
    try:
        text = page.evaluate("() => (document.body ? document.body.innerText : '') + '\\n' + "
                             "[...document.querySelectorAll('a[href]')].map(a => a.href).join('\\n')")
    except PlaywrightError:
        return []
    return links(text)


def open_forms(db: Database) -> list:
    """Forms you have not filled or dismissed, for jobs still wanted, best match first."""
    return db.conn.execute(
        "SELECT f.*, j.title, j.company, j.site, j.location, j.experience_text, j.score, j.status, "
        "j.applied_via, j.url AS job_url, j.first_seen AS job_first_seen FROM form_requests f JOIN jobs j ON j.id = f.job_id "
        "WHERE f.state = ? AND j.status != 'skipped' ORDER BY j.score DESC, f.found_at DESC", (OPEN,)).fetchall()


def set_state(db: Database, form_id: int, state: str):
    db.conn.execute("UPDATE form_requests SET state = ?, updated_at = ? WHERE id = ?",
                    (state, datetime.now().isoformat(timespec="seconds"), form_id))
    db.conn.commit()
    return db.conn.execute("SELECT * FROM form_requests WHERE id = ?", (form_id,)).fetchone()


def notify(new: list[dict]) -> None:
    """A line in the log, plus a Windows notification (click it to open the form)."""
    for f in new:
        alert(f"{f['company']} asks you to fill a form for \"{f['title']}\": {f['url']}")
    if len(new) <= MAX_TOASTS:
        for f in new:
            _toast("A company asks you to fill a form", f"{f['title']} at {f['company']}. Click to open the form.",
                   f["url"])
    else:
        _toast(f"{len(new)} companies ask you to fill a form",
               "They are at the top of your list: open 'Apply yourself' on your desktop.", None)


def _toast(title: str, text: str, url: str | None) -> None:
    if os.name != "nt" or os.environ.get("JOBBOT_NO_TOAST") == "1":
        return
    launch = f' activationType="protocol" launch="{escape(url, {chr(34): "&quot;"})}"' if url else ""
    xml = (f"<toast{launch}><visual><binding template=\"ToastGeneric\"><text>{escape(title)}</text>"
           f"<text>{escape(text)}</text></binding></visual></toast>")
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
        "$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml($env:JOBBOT_TOAST_XML);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:JOBBOT_TOAST_APP)"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")
    # The text travels in environment variables, never in the command line.
    env = {**os.environ, "JOBBOT_TOAST_XML": xml, "JOBBOT_TOAST_APP": TOAST_APP}
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                       capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass
