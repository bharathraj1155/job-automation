from jobbot.config import SearchRules, load_rules
from jobbot.forms import Field, whole_number
from jobbot.matcher import JobPosting, evaluate
from jobbot.sites.linkedin import parse_details, parse_search, search_params

# Shaped like LinkedIn's jobs-guest responses (values made up).
SEARCH_HTML = """<!DOCTYPE html>
<li>
  <div class="base-card base-search-card job-search-card" data-entity-urn="urn:li:jobPosting:4481647351">
    <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/ai-engineer-4481647351?position=1"></a>
    <div class="base-search-card__info">
      <h3 class="base-search-card__title">
        AI Engineer
      </h3>
      <h4 class="base-search-card__subtitle">
        <a class="hidden-nested-link" href="https://www.linkedin.com/company/x">Dun &amp; Bradstreet</a>
      </h4>
      <div class="base-search-card__metadata">
        <span class="job-search-card__location">
          Chennai, Tamil Nadu, India
        </span>
        <time class="job-search-card__listdate" datetime="2026-10-23">1 day ago</time>
      </div>
    </div>
  </div>
</li>
<li>
  <div class="base-card" data-entity-urn="urn:li:jobPosting:4480023020">
    <h3 class="base-search-card__title">ML Engineer</h3>
    <h4 class="base-search-card__subtitle"><a>LOGZ</a></h4>
  </div>
</li>"""

DETAILS_HTML = """
<div class="description__text"><section class="show-more-less-html" data-max-lines="5">
<div class="show-more-less-html__markup"><p><strong>Role:</strong> AI/ML Engineer</p><ul><li>3&ndash;5 years Python</li></ul>
</div></section></div>
<ul class="description__job-criteria-list">
  <li><h3 class="description__job-criteria-subheader"> Seniority level </h3>
      <span class="description__job-criteria-text description__job-criteria-text--criteria"> Entry level </span></li>
  <li><h3 class="description__job-criteria-subheader"> Employment type </h3>
      <span class="description__job-criteria-text description__job-criteria-text--criteria"> Full-time </span></li>
</ul>"""


def test_parse_search():
    jobs = parse_search(SEARCH_HTML)
    assert [j.job_id for j in jobs] == ["4481647351", "4480023020"]
    first = jobs[0]
    assert first.title == "AI Engineer" and first.company == "Dun & Bradstreet"
    assert first.location == "Chennai, Tamil Nadu, India" and first.posted == "2026-10-23"
    assert first.url == "https://www.linkedin.com/jobs/view/4481647351/"
    assert jobs[1].location == ""


def test_parse_details():
    d = parse_details(DETAILS_HTML)
    assert d.seniority == "Entry level" and d.employment_type == "Full-time"
    assert "AI/ML Engineer" in d.description and "3–5 years Python" in d.description


def test_search_params():
    rules = SearchRules(keywords=["AI Engineer"], posted_within_days=7)
    p = search_params("AI Engineer", "Chennai, India", remote=False, rules=rules, start=10)
    assert p["f_AL"] == "true" and p["f_TPR"] == "r604800" and p["start"] == 10 and "f_WT" not in p
    assert search_params("AI Engineer", "India", remote=True, rules=rules, start=0)["f_WT"] == "2"


def test_seniority_filter():
    rules = load_rules().match
    jd = "Build LLM apps with Python, LangChain, RAG and FastAPI. 0-1 years."
    assert evaluate(JobPosting("AI Engineer", "X", "Chennai", jd, seniority="Mid-Senior level"), rules).rejected_by == "seniority"
    assert evaluate(JobPosting("AI Engineer", "X", "Chennai", jd, seniority="Entry level"), rules).accepted


def test_description_experience_beats_entry_level_tag():
    rules = load_rules().match
    d = parse_details(DETAILS_HTML)
    result = evaluate(JobPosting("AI/ML Engineer", "NeuraNx", "Chennai", d.description, seniority=d.seniority), rules)
    assert result.rejected_by == "experience"


def test_field_placeholders_and_rounding():
    f = Field("select", "English?", True, "Select an option", ["Select an option", "None", "Professional"])
    assert f.is_empty and f.choices == ["None", "Professional"]
    assert whole_number("0.5") == "1" and whole_number("1") == "1" and whole_number("2.4") == "2"
