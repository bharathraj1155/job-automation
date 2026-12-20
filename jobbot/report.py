"""Writes data/report.html: what the bot did, what is left for you, and anything to check."""
from __future__ import annotations

import html
from datetime import datetime

from .answers import AnswerBook
from .config import DATA_DIR, load_profile, load_rules
from .db import APPLIED, FAILED, MANUAL, NEEDS_ANSWERS, Database
from .form_requests import open_forms

REPORT_PATH = DATA_DIR / "report.html"


def _link(url: str | None, text: str) -> str:
    text = html.escape(text)
    return f'<a href="{html.escape(url)}" target="_blank">{text}</a>' if url else text


def _table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def write_report() -> str:
    db = Database()
    rules = load_rules()
    book = AnswerBook(load_profile())
    sites = ["linkedin", "naukri", "foundit", "indeed"]

    counts = []
    for site in sites:
        total = db.conn.execute("SELECT COUNT(*) FROM jobs WHERE site = ? AND status = ?", (site, APPLIED)).fetchone()[0]
        cap = rules.limits.per_site_daily.get(site, 0)
        counts.append([site.title(), f"{db.applied_today(site)} / {cap}", str(total)])

    applied = db.conn.execute(
        "SELECT * FROM jobs WHERE status = ? ORDER BY applied_at DESC LIMIT 300", (APPLIED,)).fetchall()
    manual = db.conn.execute(
        "SELECT * FROM jobs WHERE status = ? ORDER BY first_seen DESC LIMIT 300", (MANUAL,)).fetchall()
    failed = db.jobs_with_status(FAILED)
    waiting = book.unanswered()
    by_claude = [e for e in book.entries if str(e.get("filled", "")).startswith("automatically by Claude")]
    needs = db.jobs_with_status(NEEDS_ANSWERS)
    forms = open_forms(db)

    sections = [
        ("Today", _table(["Site", "Applied today / limit", "Applied in total"], counts)),
        (f"Forms companies ask you to fill ({len(forms)})",
         _table(["Found", "Job", "Company", "Form", "What the job says"],
                [[html.escape((f["found_at"] or "")[:10]), _link(f["job_url"], f["title"]), html.escape(f["company"]),
                  _link(f["url"], "Open the form"), html.escape(f["context"] or f["source"])] for f in forms])
         + "<p>Mark them done in your apply-yourself list (<code>python -m jobbot todo</code>).</p>"),
        (f"Questions waiting for you ({len(waiting)})",
         _table(["Question", "Options", "Seen at"],
                [[html.escape(str(e["question"])), html.escape(", ".join(map(str, e.get("options") or []))),
                  html.escape(str(e.get("seen_at", "")))] for e in waiting])
         + "<p>Answer these in <code>config/tobeanswered.yaml</code>; the jobs are retried automatically.</p>"),
        (f"Answers Claude filled in, please check ({len(by_claude)})",
         _table(["Question", "Answer", "When"],
                [[html.escape(str(e["question"])), html.escape(str(e["answer"])), html.escape(str(e["filled"]))]
                 for e in by_claude])),
        (f"Applied ({len(applied)} latest)",
         _table(["When", "Site", "Job", "Company", "Score"],
                [[html.escape((r["applied_at"] or "")[:16].replace("T", " ")), r["site"],
                  _link(r["url"], r["title"]), html.escape(r["company"]),
                  f"{r['score']:.0f}" if r["score"] is not None else ""] for r in applied])),
        (f"Apply yourself: company websites ({len(manual)})",
         _table(["Found", "Site", "Job", "Company"],
                [[html.escape((r["first_seen"] or "")[:10]), r["site"], _link(r["apply_url"] or r["url"], r["title"]),
                  html.escape(r["company"])] for r in manual])),
        (f"Stopped on a question ({len(needs)}) and failed ({len(failed)})",
         _table(["Status", "Site", "Job", "Company", "Detail"],
                [[r["status"], r["site"], _link(r["url"], r["title"]), html.escape(r["company"]),
                  html.escape((r["status_detail"] or "")[:160])] for r in [*needs, *failed]])),
    ]
    db.close()
    body = "".join(f"<h2>{title}</h2>{content}" for title, content in sections)
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>Job bot report</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root {{ --bg:#fff; --fg:#1d1d1f; --muted:#6e6e73; --line:#e5e5ea; --head:#f5f5f7; --link:#0a66c2; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#161618; --fg:#f2f2f2; --muted:#a1a1a6; --line:#2c2c2e; --head:#1f1f22; --link:#6cb4ff; }} }}
body {{ background:var(--bg); color:var(--fg); font:15px/1.5 system-ui, sans-serif; margin:0 auto; max-width:1100px; padding:24px 16px; }}
h1 {{ font-size:24px; margin:0 0 4px; }} h2 {{ font-size:18px; margin:32px 0 8px; }}
.muted, .empty {{ color:var(--muted); }} a {{ color:var(--link); }}
table {{ border-collapse:collapse; width:100%; font-size:14px; display:block; overflow-x:auto; }}
th, td {{ border-bottom:1px solid var(--line); padding:6px 8px; text-align:left; vertical-align:top; }}
th {{ background:var(--head); position:sticky; top:0; }}
code {{ background:var(--head); padding:1px 4px; border-radius:4px; }}
</style></head><body>
<h1>Job bot report</h1><p class="muted">Updated {datetime.now():%d %b %Y, %H:%M}</p>{body}</body></html>"""
    REPORT_PATH.write_text(page, encoding="utf-8")
    return str(REPORT_PATH)
