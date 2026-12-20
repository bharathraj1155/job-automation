from jobbot import db as dbmod
from jobbot.db import Database
from jobbot.runner import NAUKRI_QUOTA, _naukri_quota_hit_today, requeue_failed


def _failed(db, site, external_id, detail):
    job_id, _ = db.upsert_job(site, external_id, "https://x/" + external_id, "AI Engineer " + external_id, "Acme")
    db.set_status(job_id, dbmod.FAILED, detail)
    return job_id


def test_requeue_retries_naukri_silent_apply_but_not_other_sites(tmp_path):
    db = Database(tmp_path / "t.db")
    naukri = _failed(db, "naukri", "1", "no confirmation after clicking Apply (debug)")
    company = _failed(db, "company", "2", "no confirmation after clicking Apply (debug)")
    assert requeue_failed(db, "naukri") == 1
    assert requeue_failed(db, "company") == 0
    assert db.get_job(naukri)["status"] == dbmod.QUEUED
    assert db.get_job(company)["status"] == dbmod.FAILED
    db.close()


def test_requeue_retries_linkedin_invalid_input_only(tmp_path):
    db = Database(tmp_path / "t.db")
    invalid = _failed(db, "linkedin", "1", "form not accepted: Invalid input\n\n3/20 (debug)")
    required = _failed(db, "linkedin", "2", "form not accepted: This field is required (debug)")
    assert requeue_failed(db, "linkedin") == 1
    assert db.get_job(invalid)["status"] == dbmod.QUEUED
    assert db.get_job(required)["status"] == dbmod.FAILED
    db.close()


def test_naukri_quota_event_blocks_today(tmp_path):
    db = Database(tmp_path / "t.db")
    assert not _naukri_quota_hit_today(db)
    db.log_event(None, NAUKRI_QUOTA, "3 Apply clicks in a row got no confirmation")
    assert _naukri_quota_hit_today(db)
    db.close()
