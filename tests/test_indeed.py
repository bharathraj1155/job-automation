import json
from urllib.parse import parse_qs, urlparse

from jobbot.config import SearchRules
from jobbot.sites.indeed import (EASILY_APPLY, applied_job_keys, extract_assignment, is_challenge,
                                 parse_details, parse_jobcards, search_url)

# Shaped like Indeed's mosaic-provider-jobcards data (values made up).
JOBCARDS = {
    "metaData": {"mosaicProviderJobCardsModel": {"results": [
        {"jobkey": "0a1b2c3d4e5f6071", "displayTitle": "AI Engineer", "company": "Acme &amp; Sons",
         "formattedLocation": "Chennai, Tamil Nadu", "remoteLocation": False, "indeedApplyable": True,
         "snippet": "<ul><li>Build LLM apps in Python</li></ul>", "formattedRelativeTime": "2 days ago"},
        {"jobkey": "1111222233334444", "title": "ML Engineer", "company": "Beta Labs",
         "formattedLocation": "Remote", "remoteLocation": True, "indeedApplyable": False,
         "thirdPartyApplyUrl": "https://example.com/apply/1"},
        {"title": "card without a key is ignored"},
    ]}}
}

SEARCH_HTML = ("<script>window.mosaic.providerData[\"mosaic-provider-jobcards\"]="
               + json.dumps(JOBCARDS) + ";window.mosaic.providerData[\"other\"]={};</script>")

INITIAL_DATA = {
    "jobInfoWrapperModel": {"jobInfoModel": {
        "expired": False,
        "jobInfoHeaderModel": {"jobTitle": "AI Engineer", "companyName": "Acme",
                               "formattedLocation": "Chennai, Tamil Nadu"},
        "jobMetadataHeaderModel": {"jobType": "Full-time"},
        "sanitizedJobDescription": "<p><b>Role:</b> AI Engineer</p><ul><li>0&ndash;2 years Python</li></ul>",
    }},
    "indeedApplyButtonContainer": {"indeedApplyButtonAttributes": {"jobId": "x"}},
}


def test_parse_jobcards():
    jobs = parse_jobcards(JOBCARDS)
    assert [j.job_id for j in jobs] == ["0a1b2c3d4e5f6071", "1111222233334444"]
    first, second = jobs
    assert first.title == "AI Engineer" and first.company == "Acme & Sons"
    assert first.indeed_apply and not first.remote
    assert first.url == "https://in.indeed.com/viewjob?jk=0a1b2c3d4e5f6071"
    assert first.snippet == "Build LLM apps in Python"
    assert not second.indeed_apply and second.remote
    assert second.external_url == "https://example.com/apply/1"


def test_parse_jobcards_handles_missing_data():
    assert parse_jobcards(None) == []
    assert parse_jobcards({"metaData": {}}) == []


def test_extract_assignment_reads_embedded_json():
    data = extract_assignment(SEARCH_HTML, 'window.mosaic.providerData["mosaic-provider-jobcards"]')
    assert [j.job_id for j in parse_jobcards(data)] == ["0a1b2c3d4e5f6071", "1111222233334444"]
    assert extract_assignment("<html></html>", "window._initialData") is None


def test_parse_details():
    d = parse_details(INITIAL_DATA)
    assert d.description.startswith("Role: AI Engineer")
    assert "0–2 years Python" in d.description
    assert d.job_type == "Full-time" and d.location == "Chennai, Tamil Nadu"
    assert d.indeed_apply is True and d.expired is False


def test_parse_details_company_site_and_expired():
    data = {"jobInfoWrapperModel": {"jobInfoModel": {"expired": True,
                                                     "sanitizedJobDescription": {"content": "<p>Text</p>"}}},
            "applyButtonLinkModel": {"href": "https://example.com"}}
    d = parse_details(data)
    assert d.description == "Text" and d.indeed_apply is False and d.expired is True
    assert parse_details(None).indeed_apply is None


def test_search_url_has_easily_apply_and_date_filters():
    rules = SearchRules(keywords=["AI Engineer"], locations=["Chennai"], posted_within_days=7)
    q = parse_qs(urlparse(search_url("AI Engineer", "Chennai", rules, start=10)).query)
    assert q["q"] == ["AI Engineer"] and q["l"] == ["Chennai"]
    assert q["fromage"] == ["7"] and q["sc"] == [EASILY_APPLY] and q["start"] == ["10"]
    assert "start" not in parse_qs(urlparse(search_url("AI Engineer", "Remote", rules)).query)


def test_is_challenge():
    assert is_challenge("Just a moment...", "")
    assert is_challenge("Security Check - Indeed.com", "")
    assert is_challenge("Indeed", "Additional Verification Required\nYour Ray ID for this request is x")
    assert not is_challenge("AI Engineer - Chennai - Indeed.com", "Apply now\nFull job description")


def test_applied_job_keys():
    page = ('<a href="https://in.indeed.com/viewjob?jk=98d316d339552feb&hl=en">A</a>'
            '<a href="https://in.indeed.com/viewjob?jk=f7c95f53b8c4479e&hl=en">B</a>'
            '<a href="https://in.indeed.com/viewjob?jk=98d316d339552feb">A again</a>')
    assert applied_job_keys(page) == ["98d316d339552feb", "f7c95f53b8c4479e"]
