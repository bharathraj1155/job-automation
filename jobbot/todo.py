"""Your "apply yourself" list: jobs the bot gave up on, best matches first, with a button to mark each done.

`python -m jobbot todo` serves the page on this PC only (127.0.0.1) and opens it in your browser.
The buttons write to the bot's database, so a job you mark is never tried again:
  I applied       -> applied (applied_via "you"; not counted against the bot's daily limits)
  Not interested  -> skipped
  Undo            -> back on the list
Forms a company asks you to fill (see form_requests.py) come first:
  I filled it     -> the form is done; a job the bot could not apply to counts as applied by you
  Not interested  -> the form is dismissed (and a job only you could apply to is skipped)
"""
from __future__ import annotations

import html
import json
import re
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import form_requests as fr
from .db import APPLIED, FAILED, MANUAL, SKIPPED, Database
from .run_company import TRIED

PORT = 8765
BY_YOU = "you"
UNDONE = TRIED + "back on your list"   # TRIED prefix: the company loop leaves it alone
FORM_REASON = "Fill the company's form"
FILLED_NOTE = "you filled the company's form"
SKIPPED_NOTE = "you marked it not interested"

# Why the bot stopped -> a short label you can filter on. First match wins.
REASONS = [
    (re.compile(r"needs an account|login or account", re.I), "Needs an account or login"),
    (re.compile(r"captcha|human check", re.I), "CAPTCHA"),
    (re.compile(r"no confirmation", re.I), "Maybe sent: check your email first"),
    (re.compile(r"required upload", re.I), "Needs an extra upload"),
    (re.compile(r"cannot read|no application form|no apply button|did not (open|lead)", re.I),
     "Form the bot can't use"),
    (re.compile(r"^failed:|no submit button|timeout", re.I), "The bot hit an error on the form"),
]


def plain(detail: str) -> str:
    """The bot's note without debug-file names and Playwright wording."""
    detail = re.sub(r"\s*\(\d{8}-\d{6}-[^)]*\)", "", detail)
    detail = re.sub(r"Locator\.\w+: Timeout \d+ms exceeded\.?", "the page stopped responding", detail)
    return detail.removeprefix("failed: ").strip()
# Not for you: the bot or another site handles these, or they are gone.
HIDDEN = re.compile(r"same posting as another job|easy apply job|job is closed", re.I)


def reason_label(detail: str) -> str:
    for pattern, label in REASONS:
        if pattern.search(detail):
            return label
    return "Other"


def jobs(db: Database) -> list[dict]:
    """Jobs the bot gave up on (one per posting), best score first, then newest."""
    rows = db.conn.execute(
        "SELECT * FROM jobs WHERE status = ? AND status_detail LIKE ? ORDER BY score DESC, first_seen DESC",
        (MANUAL, TRIED + "%")).fetchall()
    with_form = {f["job_id"] for f in fr.open_forms(db)}   # listed once, as a form
    out, seen = [], set()
    for r in rows:
        detail = (r["status_detail"] or "").removeprefix(TRIED)
        if HIDDEN.search(detail) or r["fingerprint"] in seen or r["id"] in with_form or db.applied_elsewhere(r["id"]):
            continue
        seen.add(r["fingerprint"])
        out.append({"kind": "job", "id": r["id"], "title": r["title"], "company": r["company"], "site": r["site"],
                    "location": r["location"] or "", "experience": r["experience_text"] or "",
                    "score": round(r["score"]) if r["score"] is not None else None,
                    "link": r["apply_url"] or r["url"], "reason": reason_label(detail), "detail": plain(detail),
                    "found": (r["first_seen"] or "")[:10]})
    return out


def forms(db: Database) -> list[dict]:
    """Forms companies ask you to fill, best score first."""
    out = []
    for f in fr.open_forms(db):
        note = f["context"] or f["source"]
        if f["status"] == APPLIED and f["applied_via"] != BY_YOU:
            note = f"The bot already applied on {f['applied_via'] or f['site']}; the company also wants this form. {note}"
        out.append({"kind": "form", "id": f["id"], "title": f["title"], "company": f["company"], "site": f["site"],
                    "location": f["location"] or "", "experience": f["experience_text"] or "",
                    "score": round(f["score"]) if f["score"] is not None else None,
                    "link": f["url"], "job_link": f["job_url"], "reason": FORM_REASON, "detail": note,
                    "found": (f["job_first_seen"] or "")[:10]})
    return out


def mark_form(db: Database, form_id: int, action: str) -> bool:
    row = db.conn.execute("SELECT * FROM form_requests WHERE id = ?", (form_id,)).fetchone()
    if row is None or action not in ("filled", "skip", "undo"):
        return False
    fr.set_state(db, form_id, {"filled": fr.FILLED, "skip": fr.DISMISSED, "undo": fr.OPEN}[action])
    job = db.get_job(row["job_id"]) if row["job_id"] else None
    if job is None:
        return True
    # Only a job the bot could not send itself changes; one it applied to, or still will, stays as it is.
    if action == "filled" and job["status"] in (MANUAL, FAILED):
        db.set_status(job["id"], APPLIED, FILLED_NOTE, applied_via=BY_YOU)
    elif action == "skip" and job["status"] in (MANUAL, FAILED):
        db.set_status(job["id"], SKIPPED, SKIPPED_NOTE)
    elif action == "undo" and job["status_detail"] in (FILLED_NOTE, SKIPPED_NOTE):
        db.conn.execute("UPDATE jobs SET applied_via = NULL, applied_at = NULL WHERE id = ?", (job["id"],))
        db.set_status(job["id"], MANUAL, TRIED + fr.ASKED)
    return True


def mark(db: Database, job_id: int, action: str) -> bool:
    row = db.get_job(job_id)
    if row is None:
        return False
    if action == "applied":
        db.set_status(job_id, APPLIED, "applied by you from the apply-yourself list", applied_via=BY_YOU)
    elif action == "skip":
        db.set_status(job_id, SKIPPED, SKIPPED_NOTE)
    elif action == "undo":
        db.conn.execute("UPDATE jobs SET applied_via = NULL, applied_at = NULL WHERE id = ?", (job_id,))
        db.set_status(job_id, MANUAL, UNDONE)
    else:
        return False
    return True


def page(items: list[dict], token: str) -> str:
    data = json.dumps(items).replace("</", "<\\/")
    return PAGE.replace("__DATA__", data).replace("__TOKEN__", html.escape(token))


class _Handler(BaseHTTPRequestHandler):
    token = ""

    def log_message(self, *args) -> None:   # keep the console quiet
        pass

    def _send(self, code: int, body: str, kind: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path not in ("/", "/index.html"):
            return self._send(404, "not found", "text/plain")
        db = Database()
        try:
            self._send(200, page(forms(db) + jobs(db), self.token), "text/html; charset=utf-8")
        finally:
            db.close()

    def do_POST(self) -> None:
        # Only this page may change the database: it carries a per-run token other sites can't read.
        if self.path != "/mark" or self.headers.get("X-Token") != self.token:
            return self._send(403, "forbidden", "text/plain")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            item_id, action, kind = int(body["id"]), str(body["action"]), str(body.get("kind", "job"))
        except (ValueError, KeyError, TypeError, AttributeError):
            return self._send(400, "bad request", "text/plain")
        db = Database()
        try:
            ok = (mark_form if kind == "form" else mark)(db, item_id, action)
        finally:
            db.close()
        self._send(200 if ok else 404, json.dumps({"ok": ok}), "application/json")


def serve(port: int = PORT, open_browser: bool = True) -> None:
    _Handler.token = secrets.token_urlsafe(16)
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), _Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"no free port between {port} and {port + 19}")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Your apply-yourself list: {url}  (close this window to stop it)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Apply yourself</title>
<style>
:root { --bg:#f6f6f4; --card:#fff; --fg:#1c1c1e; --muted:#6b6b70; --line:#e3e3e0; --accent:#0a66c2;
        --good:#1f7a3f; --chip:#ececea; --chip-on:#1c1c1e; --chip-on-fg:#fff; }
@media (prefers-color-scheme: dark) { :root { --bg:#111113; --card:#1b1b1e; --fg:#f1f1f1; --muted:#a0a0a6;
        --line:#2c2c30; --accent:#6cb4ff; --good:#5fd08a; --chip:#26262a; --chip-on:#f1f1f1; --chip-on-fg:#111; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width:860px; margin:0 auto; padding:28px 16px 64px; }
h1 { font-size:26px; margin:0; letter-spacing:-.01em; }
.sub { color:var(--muted); margin:4px 0 20px; }
.bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:16px; }
.chip { border:0; background:var(--chip); color:var(--fg); padding:6px 12px; border-radius:999px; font:inherit;
        font-size:13px; cursor:pointer; }
.chip[aria-pressed=true] { background:var(--chip-on); color:var(--chip-on-fg); }
input[type=search] { flex:1 1 200px; min-width:0; padding:8px 12px; border:1px solid var(--line); border-radius:10px;
        background:var(--card); color:var(--fg); font:inherit; }
.job { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px 16px; margin-bottom:10px;
       display:grid; grid-template-columns:52px 1fr; gap:4px 14px; }
.job.done { opacity:.5; }
.job.form { border-color:var(--accent); }
.score { grid-row:span 3; width:52px; height:52px; border-radius:12px; display:grid; place-items:center;
         font-weight:650; font-size:18px; background:var(--chip); }
.title { font-weight:600; font-size:16px; overflow-wrap:anywhere; }
.title a { color:inherit; text-decoration:none; } .title a:hover { color:var(--accent); text-decoration:underline; }
.meta { color:var(--muted); font-size:13px; overflow-wrap:anywhere; }
.why { font-size:13px; } .why b { font-weight:600; }
.actions { grid-column:2; display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }
.btn { border:1px solid var(--line); background:transparent; color:var(--fg); border-radius:9px; padding:6px 12px;
       font:inherit; font-size:14px; cursor:pointer; text-decoration:none; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.ok { color:var(--good); border-color:var(--good); }
.state { color:var(--good); font-size:13px; align-self:center; }
.empty { color:var(--muted); text-align:center; padding:48px 0; }
@media (max-width:520px) { .job { grid-template-columns:1fr; } .score { grid-row:auto; width:auto; height:auto;
        padding:2px 10px; justify-self:start; font-size:14px; } .actions { grid-column:1; } }
</style></head><body><main>
<h1>Apply yourself</h1>
<p class="sub" id="sub"></p>
<div class="bar" id="chips"></div>
<div class="bar"><input type="search" id="q" placeholder="Search title or company"></div>
<div id="list"></div>
</main>
<script>
const JOBS = __DATA__;
const TOKEN = "__TOKEN__";
const state = {};          // "job12" / "form3" -> "applied" | "filled" | "skip"
const key = j => j.kind + j.id;
let reason = "All";
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function chips() {
  const counts = {};
  JOBS.forEach(j => counts[j.reason] = (counts[j.reason] || 0) + 1);
  const names = ["All", ...Object.keys(counts).sort((a, b) => counts[b] - counts[a])];
  document.getElementById("chips").innerHTML = names.map(n =>
    `<button class="chip" aria-pressed="${n === reason}" data-r="${esc(n)}">${esc(n)} ${n === "All" ? JOBS.length : counts[n]}</button>`).join("");
}

function render() {
  const q = document.getElementById("q").value.toLowerCase();
  const shown = JOBS.filter(j => (reason === "All" || j.reason === reason)
      && (!q || (j.title + " " + j.company).toLowerCase().includes(q)));
  const left = JOBS.filter(j => !state[key(j)]).length;
  const formsLeft = JOBS.filter(j => j.kind === "form" && !state[key(j)]).length;
  document.getElementById("sub").textContent = (formsLeft ? `${formsLeft} forms companies ask you to fill come first. ` : "")
    + `${left} to do, best matches first. Open one, apply or fill it, then mark it.`;
  document.getElementById("list").innerHTML = shown.length ? shown.map(j => {
    const done = state[key(j)];
    const isForm = j.kind === "form";
    const doneText = {applied: "Marked applied", filled: "Marked filled", skip: "Marked not interested"}[done];
    const meta = [j.company, j.location, j.experience, `found on ${j.site} ${j.found}`].filter(Boolean).map(esc).join(" · ");
    const actions = done
      ? `<span class="state">${doneText}</span>
         <button class="btn" data-k="${j.kind}" data-id="${j.id}" data-a="undo">Undo</button>`
      : `<a class="btn primary" href="${esc(j.link)}" target="_blank" rel="noopener">${isForm ? "Open the form" : "Open & apply"}</a>
         ${isForm ? `<a class="btn" href="${esc(j.job_link)}" target="_blank" rel="noopener">See the job</a>` : ""}
         <button class="btn ok" data-k="${j.kind}" data-id="${j.id}" data-a="${isForm ? "filled" : "applied"}">${isForm ? "I filled it" : "I applied"}</button>
         <button class="btn" data-k="${j.kind}" data-id="${j.id}" data-a="skip">Not interested</button>`;
    return `<article class="job${done ? " done" : ""}${isForm ? " form" : ""}">
      <div class="score" title="match score">${j.score ?? "–"}</div>
      <div class="title"><a href="${esc(j.link)}" target="_blank" rel="noopener">${esc(j.title)}</a></div>
      <div class="meta">${meta}</div>
      <div class="why"><b>${esc(j.reason)}</b> <span class="meta">— ${esc(j.detail)}</span></div>
      <div class="actions">${actions}</div></article>`;
  }).join("") : `<p class="empty">Nothing here. The bot is handling everything else.</p>`;
}

async function act(kind, id, action) {
  const res = await fetch("/mark", {method: "POST", headers: {"Content-Type": "application/json", "X-Token": TOKEN},
                                    body: JSON.stringify({kind, id, action})});
  if (!res.ok) { alert("Could not save that. Is the list still running?"); return; }
  if (action === "undo") delete state[kind + id]; else state[kind + id] = action;
  render();
}

document.getElementById("chips").addEventListener("click", e => {
  const b = e.target.closest(".chip"); if (!b) return;
  reason = b.dataset.r; chips(); render();
});
document.getElementById("list").addEventListener("click", e => {
  const b = e.target.closest("button[data-a]"); if (b) act(b.dataset.k, Number(b.dataset.id), b.dataset.a);
});
document.getElementById("q").addEventListener("input", render);
chips(); render();
</script></body></html>"""
