from jobbot import db as dbmod
from jobbot.db import Database, fingerprint


def test_fingerprint_ignores_company_suffixes():
    assert fingerprint("Acme Technologies Pvt. Ltd.", "AI Engineer") == fingerprint("ACME", "AI  Engineer")


def test_fingerprint_ignores_repost_prefixes():
    # Seen on Foundit: the same job re-posted with a "Job Opening:" prefix.
    assert fingerprint("Acme", "Job Opening: Python & Next.js Developer (Freshers)") == \
        fingerprint("Acme", "Python & Next.js Developer (Freshers)")
    assert fingerprint("Acme", "Hiring For MLops Engineer") == fingerprint("Acme", "MLops Engineer")


def test_upsert_status_and_daily_count(tmp_path):
    db = Database(tmp_path / "t.db")
    job_id, new = db.upsert_job("naukri", "123", "https://x", "AI Engineer", "Acme Pvt Ltd", location="Chennai")
    assert new
    assert db.upsert_job("naukri", "123", "https://x", "AI Engineer", "Acme Pvt Ltd") == (job_id, False)

    other_id, _ = db.upsert_job("linkedin", "abc", "https://y", "AI Engineer", "Acme")
    assert not db.applied_elsewhere(other_id)

    db.set_status(job_id, dbmod.APPLIED, applied_via="naukri")
    assert db.applied_today("naukri") == 1
    assert db.applied_today("linkedin") == 0
    assert db.applied_elsewhere(other_id)
    assert db.get_job(job_id)["attempts"] == 1
    db.close()
