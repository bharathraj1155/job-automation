"""The apply-yourself list: which jobs it shows, in what order, and what its buttons do."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from jobbot import todo
from jobbot.db import APPLIED, MANUAL, SKIPPED, Database
from jobbot.run_company import TRIED


def _db(tmp_path):
    db = Database(tmp_path / "jobs.db")
    jobs = [  # (external id, title, company, score, status detail)
        ("1", "AI Engineer", "Infosys", 90, TRIED + "this site needs an account; apply yourself"),
        ("2", "Data Scientist", "Philips", 70, TRIED + "the site shows a CAPTCHA / human check"),
        ("3", "AI Engineer", "Infosys", 60, TRIED + "the site needs a login or account; apply yourself"),  # same posting
        ("4", "ML Engineer", "Acme", 95, TRIED + "this is an Easy Apply job (the LinkedIn loop applies to it)"),
        ("5", "Python Dev", "Capgemini", 80, "applies on the company's site"),   # the bot has not tried it yet
        ("6", "GenAI Engineer", "TCS", 50, TRIED + "submitted, but the site showed no confirmation: check your email"),
    ]
    for ext, title, company, score, detail in jobs:
        job_id, _ = db.upsert_job("naukri", ext, f"https://x/{ext}", title, company, score=score,
                                  apply_url=f"https://apply/{ext}")
        db.set_status(job_id, MANUAL, detail)
    return db


def test_lists_only_jobs_the_bot_gave_up_on_best_first(tmp_path):
    db = _db(tmp_path)
    items = todo.jobs(db)
    assert [(i["title"], i["company"]) for i in items] == [
        ("AI Engineer", "Infosys"), ("Data Scientist", "Philips"), ("GenAI Engineer", "TCS")]
    assert [i["reason"] for i in items] == ["Needs an account or login", "CAPTCHA", "Maybe sent: check your email first"]
    assert items[0]["link"] == "https://apply/1"


def test_buttons_update_the_database(tmp_path):
    db = _db(tmp_path)
    first = todo.jobs(db)[0]["id"]
    assert todo.mark(db, first, "applied")
    row = db.get_job(first)
    assert row["status"] == APPLIED and row["applied_via"] == "you"
    assert db.applied_today("naukri") == 0          # your own applications don't use the bot's limit
    assert first not in [i["id"] for i in todo.jobs(db)]
    assert todo.mark(db, first, "undo")
    row = db.get_job(first)
    assert row["status"] == MANUAL and row["applied_via"] is None
    assert row["status_detail"].startswith(TRIED)   # the company loop will not retry it
    assert first in [i["id"] for i in todo.jobs(db)]
    assert todo.mark(db, first, "skip") and db.get_job(first)["status"] == SKIPPED
    assert not todo.mark(db, first, "delete") and not todo.mark(db, 99999, "applied")


def test_server_rejects_requests_without_the_page_token(tmp_path, monkeypatch):
    monkeypatch.setattr(todo, "Database", lambda: _db(tmp_path))
    todo._Handler.token = "secret"
    server = ThreadingHTTPServer(("127.0.0.1", 0), todo._Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "Apply yourself" in page and "Infosys" in page and '"secret"' in page
        req = urllib.request.Request(base + "/mark", data=json.dumps({"id": 1, "action": "applied"}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req)
            raise AssertionError("a request without the token was accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        req.add_header("X-Token", "secret")
        assert json.loads(urllib.request.urlopen(req).read())["ok"] is True
    finally:
        server.shutdown()
