"""Jobs that ask you to fill a form: found, saved once, announced once, and shown first on your list."""
from jobbot import form_requests as fr
from jobbot import todo
from jobbot.db import APPLIED, MANUAL, QUEUED, SKIPPED, Database
from jobbot.run_company import TRIED


def test_finds_form_links_with_or_without_https():
    text = ("Interested Kindly fill the Below form: https://forms.gle/H6oCp2a7SojL9wzPA. Also see "
            "docs.google.com/forms/d/e/1FAIpQ-x_y/viewform?usp=sf_link, https://forms.office.com/r/AbC123 and "
            "https://acme.typeform.com/to/xYz9 (optional). Privacy: https://bit.ly/3LMn4CQ")
    assert fr.links(text) == ["https://forms.gle/H6oCp2a7SojL9wzPA",
                              "https://docs.google.com/forms/d/e/1FAIpQ-x_y/viewform?usp=sf_link",
                              "https://forms.office.com/r/AbC123", "https://acme.typeform.com/to/xYz9"]
    assert fr.links("email hr@forms.gle.example.com or visit https://www.acme.com/careers") == []
    assert fr.is_form("https://docs.google.com/forms/d/e/1FAIpQ/viewform")
    assert not fr.is_form("https://careers.acme.com/apply?src=forms.gle")


def _db(tmp_path):
    db = Database(tmp_path / "jobs.db")
    jobs = [  # (external id, title, status, description, apply url)
        ("1", "AI Engineer", APPLIED, "Apply here: https://forms.gle/aaa111 Thanks", None),
        ("2", "Data Scientist", MANUAL, "No link in this one.", "https://docs.google.com/forms/d/e/1FAI/viewform"),
        ("3", "Audio Annotator", SKIPPED, "Applications through the form only: https://forms.gle/zzz999", None),
        ("4", "ML Intern", MANUAL, "Fill the form and join our WhatsApp community.", None),
        ("5", "AI Engineer II", QUEUED, "Same form as job 1: forms.gle/aaa111", None),
        ("6", "Python Dev", MANUAL, "Once submitted you cannot submit the questionnaire again.", None),
    ]
    for ext, title, st, desc, apply_url in jobs:
        job_id, _ = db.upsert_job("naukri", ext, f"https://x/{ext}", title, "Acme", score=90 - int(ext),
                                  description=desc, apply_url=apply_url)
        db.set_status(job_id, st, TRIED + "the site needs a login or account; apply yourself" if st == MANUAL else None,
                      applied_via="naukri" if st == APPLIED else None)
    return db


def test_sweep_saves_each_form_once_and_tells_you_once(tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(fr, "notify", lambda new: told.append(new))
    db = _db(tmp_path)
    new = fr.sweep(db)
    assert sorted((n["title"], n["url"], n["source"]) for n in new) == [
        ("AI Engineer", "https://forms.gle/aaa111", fr.FROM_DESCRIPTION),
        ("Data Scientist", "https://docs.google.com/forms/d/e/1FAI/viewform", fr.FROM_APPLY_LINK),
        ("ML Intern", "https://x/4", fr.FROM_TEXT),
    ]   # the skipped job's form, the questionnaire wording and the second copy of job 1's form are left out
    assert len(told) == 1
    assert fr.sweep(db) == [] and len(told) == 1   # the next cycle finds nothing new


def test_forms_come_first_on_your_list_and_their_buttons_work(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "notify", lambda new: None)
    db = _db(tmp_path)
    fr.sweep(db)
    items = todo.forms(db) + todo.jobs(db)
    assert [(i["kind"], i["title"]) for i in items] == [
        ("form", "AI Engineer"), ("form", "Data Scientist"), ("form", "ML Intern"), ("job", "Python Dev")]
    assert items[0]["detail"].startswith("The bot already applied on naukri")
    data_scientist = items[1]

    assert todo.mark_form(db, data_scientist["id"], "filled")
    job = db.conn.execute("SELECT * FROM jobs WHERE external_id = '2'").fetchone()
    assert (job["status"], job["applied_via"]) == (APPLIED, todo.BY_YOU)
    assert [i["title"] for i in todo.forms(db)] == ["AI Engineer", "ML Intern"]

    assert todo.mark_form(db, data_scientist["id"], "undo")
    job = db.get_job(job["id"])
    assert (job["status"], job["applied_via"]) == (MANUAL, None)

    # A job the bot already applied to keeps its status: the form is only marked done.
    assert todo.mark_form(db, items[0]["id"], "skip")
    assert db.conn.execute("SELECT status FROM jobs WHERE external_id = '1'").fetchone()[0] == APPLIED
    assert not todo.mark_form(db, 999, "filled")


def test_the_company_site_shows_a_form_after_applying(tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(fr, "notify", lambda new: told.append(new))
    db = _db(tmp_path)
    job_id = db.conn.execute("SELECT id FROM jobs WHERE external_id = '6'").fetchone()[0]
    assert len(fr.save_from_page(db, job_id, ["https://forms.gle/next1"])) == 1
    assert fr.save_from_page(db, job_id, ["https://forms.gle/next1"]) == []
    assert len(told) == 1 and told[0][0]["source"] == fr.FROM_PAGE


def test_notification_text_stays_out_of_the_command_line(monkeypatch):
    calls = []
    monkeypatch.delenv("JOBBOT_NO_TOAST", raising=False)
    monkeypatch.setattr(fr.os, "name", "nt")
    monkeypatch.setattr(fr.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw["env"])))
    fr._toast('Form "x" & <y>', "AI Engineer at Acme", "https://forms.gle/a?b=1&c=2")
    cmd, env = calls[0]
    assert "Acme" not in " ".join(cmd)
    assert 'launch="https://forms.gle/a?b=1&amp;c=2"' in env["JOBBOT_TOAST_XML"]
    assert '<text>Form "x" &amp; &lt;y&gt;</text>' in env["JOBBOT_TOAST_XML"]
