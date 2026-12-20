"""Every site's search must ask for fresher jobs (search.experience_years, 0)."""
from urllib.parse import parse_qs, urlparse

from jobbot.config import SearchRules, load_rules
from jobbot.matcher import JobPosting, evaluate
from jobbot.sites import foundit, indeed, naukri

RULES = SearchRules(keywords=["AI Engineer"], locations=["Chennai"], experience_years=0, posted_within_days=7)


def _query(url: str) -> dict:
    return parse_qs(urlparse(url).query)


def test_naukri_asks_for_zero_years():
    assert _query(naukri.search_url("AI Engineer", RULES, ["Chennai"], remote=False))["experience"] == ["0"]


def test_foundit_asks_for_zero_years():
    assert _query(foundit.search_url("AI Engineer", RULES, ["chennai"]))["experienceRanges"] == ["0~0"]


def test_indeed_asks_for_entry_level():
    assert indeed.search_params("AI Engineer", "Chennai", RULES, 0)["explvl"] == "ENTRY_LEVEL"


def test_linkedin_associate_and_above_rejected():
    # LinkedIn's search ignores its experience filter; seniority does the job instead.
    rules = load_rules().match
    jd = "Build LLM apps with Python, LangChain, RAG and FastAPI."
    for level in ("Associate", "Mid-Senior level", "Director"):
        assert evaluate(JobPosting("AI Engineer", "X", "Chennai", jd, seniority=level), rules).rejected_by == "seniority"
    for level in ("Entry level", "Internship"):
        assert evaluate(JobPosting("AI Engineer", "X", "Chennai", jd, seniority=level), rules).accepted
