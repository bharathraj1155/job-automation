from urllib.parse import parse_qs, urlparse

from jobbot.config import SearchRules
from jobbot.sites import naukri
from jobbot.sites.naukri import JobDetails, NaukriJob, html_to_text, search_url

# Shapes copied from Naukri's jobapi responses (values made up).
SEARCH_RESULT = {
    "jobId": "231026015207",
    "title": "AI Engineer - Fresher",
    "companyName": "Acme Labs",
    "jdURL": "/job-listings-ai-engineer-fresher-acme-labs-chennai-0-to-1-years-231026015207",
    "placeholders": [{"type": "experience", "label": "0-1 Yrs"},
                     {"type": "salary", "label": "2-3 Lacs PA"},
                     {"type": "location", "label": "Chennai"}],
    "experienceText": "0-1 Yrs",
    "jobDescription": "Work on <b>LLM</b> use cases<br>RAG &amp; agents",
    "tagsAndSkills": "Python,LLM, RAG",
    "companyApplyJob": False,
    "walkinJob": False,
    "questionnaireIdPresent": True,
}

JOB_DETAILS = {
    "description": "<p><strong>Key Responsibilities:</strong></p><ul><li>Build RAG pipelines</li><li>Python</li></ul>",
    "keySkills": {"other": [{"label": "Artificial Intelligence"}], "preferred": [{"label": "Python"}]},
    "locations": [{"label": "Chennai"}, {"label": "Bengaluru"}],
    "applyRedirectUrl": "https://careers.example.com/job/1",
    "walkIn": False,
}


def test_from_search():
    job = NaukriJob.from_search(SEARCH_RESULT)
    assert job.job_id == "231026015207"
    assert job.url.startswith("https://www.naukri.com/job-listings-")
    assert job.location == "Chennai" and job.experience_text == "0-1 Yrs"
    assert job.snippet == "Work on LLM use cases\nRAG & agents"
    assert job.skills == "Python, LLM, RAG"
    assert job.has_questions and not job.company_apply and not job.walkin


def test_job_details():
    d = JobDetails.from_api(JOB_DETAILS)
    assert "Build RAG pipelines" in d.description and "<" not in d.description
    assert d.location == "Chennai, Bengaluru"
    assert d.skills == "Artificial Intelligence, Python"
    assert d.company_apply and d.apply_redirect_url == "https://careers.example.com/job/1"


def test_experience_uses_numbers_when_label_is_a_level():
    raw = {**SEARCH_RESULT, "experienceText": "Mid level", "minimumExperience": "4", "maximumExperience": "8"}
    assert NaukriJob.from_search(raw).experience_text == "4-8 Yrs"
    assert JobDetails.from_api({**JOB_DETAILS, "minimumExperience": 0, "maximumExperience": 1}).experience_text == "0-1 Yrs"
    assert NaukriJob.from_search({**SEARCH_RESULT, "experienceText": "Mid level"}).experience_text == "Mid level"


def test_job_details_naukri_apply():
    d = JobDetails.from_api({**JOB_DETAILS, "applyRedirectUrl": None})
    assert not d.company_apply


def test_html_to_text():
    assert html_to_text("<p>a&nbsp;b</p><p></p><ul><li>c</li></ul>") == "a b\nc"


def test_search_url():
    rules = SearchRules(keywords=["AI/ML Engineer"], experience_years=0, posted_within_days=7)
    url = search_url("AI/ML Engineer", rules, ["Chennai", "Bengaluru"], remote=False, page_no=2)
    parsed = urlparse(url)
    assert parsed.path == "/ai-ml-engineer-jobs-2"
    q = parse_qs(parsed.query)
    assert q["k"] == ["AI/ML Engineer"] and q["l"] == ["chennai, bengaluru"]
    assert q["experience"] == ["0"] and q["jobAge"] == ["7"] and "wfhType" not in q

    remote = parse_qs(urlparse(search_url("AI Engineer", rules, [], remote=True)).query)
    assert remote["wfhType"] == ["2"] and "l" not in remote


def test_refusal_reads_naukris_reason():
    quota = {"message": "Daily quota of jobs exceeded", "statusCode": 403,
             "validationErrors": [{"field": "Apply Quota", "customErrorCode": 403009,
                                   "message": "Daily quota of jobs exceeded"}], "data": None}
    assert naukri.refusal(403, quota) == "Naukri daily quota reached: Daily quota of jobs exceeded"
    incomplete = {"statusCode": 400, "validationErrors": [
        {"field": "profile", "message": "Oops! You could not apply due to incomplete information"}]}
    assert naukri.refusal(400, incomplete) == \
        naukri.REFUSED_DETAIL + "Oops! You could not apply due to incomplete information"
    assert naukri.refusal(500, None) == naukri.REFUSED_DETAIL + "HTTP 500"
    assert naukri.refusal(200, {"applyStatus": {"123": 200}}) is None


def test_refused_skips_replies_that_are_not_json():
    class Reply:
        def __init__(self, status, body):
            self.status, self._body = status, body

        def json(self):
            if isinstance(self._body, Exception):
                raise self._body
            return self._body

    assert naukri._refused([Reply(200, ValueError("empty")), Reply(200, {"ok": 1})]) is None
    assert naukri._refused([Reply(200, {"ok": 1}), Reply(403, {"message": "Daily quota of jobs exceeded"})]) \
        .startswith(naukri.QUOTA_DETAIL)
