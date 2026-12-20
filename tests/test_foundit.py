from urllib.parse import parse_qs, urlparse

from jobbot.config import SearchRules
from jobbot.sites.foundit import (FounditJob, JobDetails, is_text_question, parse_search, question_text,
                                  read_can_apply, search_url)

SRP_URL = "https://www.foundit.in/srp/results?query=AI%20Engineer&locations=Remote"

# Shapes copied from Foundit's /middleware responses (values made up).
ORGANIC = {
    "id": "69000001",
    "jobId": 69000001,
    "title": "AI Engineer ",
    "companyName": "Acme Labs Private Limited",
    "locations": "Remote",
    "minimumExperience": {"years": 0},
    "maximumExperience": {"years": 2},
    "walkInVenue": {},
    "jobSource": "ORGANIC",
    "quickApplyJob": 1,
    "isApplied": False,
    "jdUrl": "/job/ai-engineer-acme-labs-private-limited-remote-69000001",
    "seoJdUrl": "/job/ai-engineer-acme-labs-private-limited-remote-69000001",
}
SCRAPED = {
    "id": "69000002",
    "jobId": 69000002,
    "title": "Python Developer",
    "companyName": "Example Corp",
    "locations": "Chennai, India",
    "minimumExperience": {"years": 0},
    "maximumExperience": {"years": 0},
    "walkInVenue": {},
    "jobSource": "SCRAPPING",
    "quickApplyJob": 0,
    "isApplied": False,
    "applyUrl": "https://careers.example.com/jobs/1",
    "redirectUrl": "https://careers.example.com/jobs/1",
    "jdUrl": "/job/python-developer-example-corp-chennai-69000002",
}
SEARCH = {
    "jobSearchStatus": 200,
    "jobSearchResponse": {
        "data": [ORGANIC, {"index": 6, "type": "banner"}, SCRAPED],
        "meta": {"paging": {"cursors": {"next": "15", "previous": "0"}, "total": 42, "limit": 15}},
    },
}
DETAIL = {
    "jobId": 69000001,
    "title": "AI Engineer",
    "description": "<p><strong>Responsibilities</strong></p><ul><li>Build RAG pipelines</li><li>Python &amp; LLMs</li></ul>",
    "locations": [{"city": "Remote", "country": "India"}],
    "itSkills": [{"id": "1", "text": "Python"}, {"id": "2", "text": "LangChain"}],
    "minimumExperience": {"years": 1},
    "maximumExperience": {"years": 3},
    "walkInVenue": {},
    "status": 1,
    "activeJob": True,
    "isJobActive": True,
    "isApplied": False,
    "quickApplyJob": 1,
}


def test_parse_search_skips_ads_and_reads_total():
    jobs, total = parse_search(SEARCH, SRP_URL)
    assert [j.job_id for j in jobs] == ["69000001", "69000002"] and total == 42
    job = jobs[0]
    assert job.title == "AI Engineer" and job.company == "Acme Labs Private Limited"
    assert job.url == "https://www.foundit.in/job/ai-engineer-acme-labs-private-limited-remote-69000001"
    assert job.srp_url == SRP_URL and job.location == "Remote"
    assert job.experience_text == "0-2 Yrs"
    assert not job.company_apply and not job.applied and not job.walkin and job.source == "ORGANIC"


def test_scraped_job_applies_on_company_site():
    job = FounditJob.from_search(SCRAPED, SRP_URL)
    assert job.company_apply and job.apply_url == "https://careers.example.com/jobs/1"
    assert job.experience_text == ""   # 0-0 means "not stated" on copied jobs


def test_walkin_and_applied_flags():
    job = FounditJob.from_search({**ORGANIC, "isApplied": True,
                                  "walkInVenue": {"addresses": [{"venue": "Office"}]}}, SRP_URL)
    assert job.applied and job.walkin


def test_job_details():
    d = JobDetails.from_api(DETAIL)
    assert d.title == "AI Engineer"
    assert "Build RAG pipelines" in d.description and "Python & LLMs" in d.description and "<" not in d.description
    assert d.location == "Remote" and d.skills == "Python, LangChain"
    assert d.experience_text == "1-3 Yrs"
    assert d.active and not d.applied and not d.company_apply and not d.walkin


def test_job_details_closed_or_external():
    assert not JobDetails.from_api({**DETAIL, "activeJob": False}).active
    assert not JobDetails.from_api({**DETAIL, "status": 0}).active
    ext = JobDetails.from_api({**DETAIL, "redirectUrl": "https://jobs.example.com/2"})
    assert ext.company_apply and ext.apply_url == "https://jobs.example.com/2"
    skills = JobDetails.from_api({**DETAIL, "itSkills": [], "skillsWithSynonyms": [{"value": "SQL"}]})
    assert skills.skills == "SQL"


def test_search_url():
    rules = SearchRules(keywords=["AI/ML Engineer"], locations=["Chennai", "Remote"], experience_years=0,
                        posted_within_days=7)
    url = search_url("AI/ML Engineer", rules, ["Chennai", "Bengaluru"], page_no=2)
    assert url.startswith("https://www.foundit.in/srp/results?")
    q = parse_qs(urlparse(url).query)
    assert q["query"] == ["AI/ML Engineer"] and q["locations"] == ["Chennai,Bengaluru"]
    assert q["jobFreshness"] == ["7"] and q["start"] == ["15"]
    assert "start" not in parse_qs(urlparse(search_url("x", rules, ["Remote"])).query)


def test_read_can_apply():
    assert read_can_apply({"canJobApplyStatus": 200, "canJobApplyResponse": {"result": {"job": {}}}}).kind == "applied"
    dup = read_can_apply({"canJobApplyStatus": 400, "canJobApplyResponse": {
        "errorCode": "DUPLICATE_APPLY", "errorMessage": "You have already applied to this job"}})
    assert dup.kind == "already_applied"
    qa = read_can_apply({"canJobApplyStatus": 400, "canJobApplyResponse": {"payload": {"result": {
        "next": "SCREENING_QUESTIONNAIRE",
        "screeningQuestionnaire": {"questions": [
            {"questionNumber": 1, "question": "Are you willing to relocate to <b>Chennai</b>?", "type": "radio"},
            {"questionNumber": 2, "question": "Current CTC?", "type": "textbox"}]}}}}})
    assert qa.kind == "questions" and len(qa.questions) == 2
    assert question_text(qa.questions[0]) == "Are you willing to relocate to Chennai?"
    assert not is_text_question(qa.questions[0]) and is_text_question(qa.questions[1])
    profile = read_can_apply({"canJobApplyStatus": 400, "canJobApplyResponse": {"payload": {"result": {
        "next": "INCOMPLETE_PROFILE", "nextActionRequired": {"actionType": "EDUCATION"}}}}})
    assert profile.kind == "profile" and "EDUCATION" in profile.detail
    assert read_can_apply({"canJobApplyStatus": 401}).kind == "login"
    assert read_can_apply({"canJobApplyStatus": 400, "canJobApplyResponse": {"payload": {"result": {
        "next": "MULTIPLE_PROFILES"}}}}).kind == "multiple_profiles"
