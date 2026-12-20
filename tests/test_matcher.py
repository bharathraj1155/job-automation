from jobbot.config import load_rules
from jobbot.matcher import JobPosting, evaluate, required_years

RULES = load_rules().match

GOOD_JD = """We are hiring an AI Engineer to build LLM applications with Python, LangChain
and FastAPI. Experience with RAG, prompt engineering and Docker is a plus. 0-2 years of experience."""


def test_good_fit_is_accepted():
    result = evaluate(JobPosting("AI Engineer", "Acme", "Chennai", GOOD_JD), RULES)
    assert result.accepted, result.summary()
    assert result.score >= 80


def test_senior_title_rejected():
    result = evaluate(JobPosting("Senior AI Engineer", "Acme", "Chennai", GOOD_JD), RULES)
    assert not result.accepted and result.rejected_by == "title"


def test_sr_dot_title_rejected():
    assert evaluate(JobPosting("Sr. ML Engineer", "Acme", "Chennai", GOOD_JD), RULES).rejected_by == "title"


def test_any_indian_city_passes_but_abroad_is_rejected():
    for city in ["Pune", "Mumbai", "Gurugram, Haryana", "Kolkata"]:
        assert evaluate(JobPosting("AI Engineer", "Acme", city, GOOD_JD), RULES).accepted, city
    for place in ["New York, United States", "London, England, United Kingdom", "Dubai, UAE"]:
        assert evaluate(JobPosting("AI Engineer", "Acme", place, GOOD_JD), RULES).rejected_by == "location", place
    assert evaluate(JobPosting("AI Engineer", "Acme", "Remote, United States / India", GOOD_JD), RULES).accepted


def test_city_lists_still_work():
    from jobbot.config import SearchRules
    from jobbot.sites.linkedin import linkedin_cities
    rules = SearchRules(keywords=["x"], locations=["Chennai", "bangalore", "Bengaluru", "Remote", "Gurugram", "Gurgaon"])
    assert not rules.anywhere and rules.remote
    assert linkedin_cities(rules.cities) == ["Chennai", "bangalore", "Gurugram"]
    assert SearchRules(keywords=["x"], locations=["Anywhere", "Remote"]).cities == []


def test_empty_location_passes():
    assert evaluate(JobPosting("AI Engineer", "Acme", "", GOOD_JD), RULES).accepted


def test_too_much_experience_rejected():
    jd = GOOD_JD.replace("0-2 years", "5+ years")
    assert evaluate(JobPosting("AI Engineer", "Acme", "Remote", jd), RULES).rejected_by == "experience"


def test_unrelated_job_scores_low():
    jd = "Looking for a Java Spring Boot developer with Angular and Oracle."
    result = evaluate(JobPosting("Java Developer", "Acme", "Chennai", jd), RULES)
    assert not result.accepted and result.rejected_by == "score"


def test_years_in_title_count():
    # Seen on Foundit: experience field empty, years only in the title.
    job = JobPosting("AI Data Engineer || 7+ Yrs || Pan India", "innova esi", "", "LangChain, RAG, Python")
    assert required_years(job) == 7
    assert evaluate(job, RULES).rejected_by == "experience"
    assert required_years(JobPosting("Python Developer (0-2 years)", "x", experience_text="0-2 Yrs")) == 0
    assert required_years(JobPosting("Sr Engineer 5+ yrs", "x", experience_text="0-2 Yrs")) == 5


def test_core_role_for_freshers_scores_high_without_skills():
    # Naukri listings are often too short to name skills; a fresher AI role must still be applied to.
    for job in [JobPosting("Jr AI Engineer", "Tekclan", "Chennai", "", experience_text="0-3 Yrs"),
                JobPosting("Intern - AI", "Valeo", "Chennai", ""),
                JobPosting("Machine Learning Engineer", "x", "", "", seniority="Entry level"),
                JobPosting("Python Developer", "x", "", "Freshers welcome to apply.")]:
        result = evaluate(job, RULES)
        assert result.accepted and result.score >= 90, result.summary()


def test_related_role_for_freshers_is_accepted():
    job = JobPosting("Software Developer", "x", "Chennai", "Python, SQL", experience_text="0-3 Yrs")
    result = evaluate(job, RULES)
    assert result.accepted and "fresher" in result.summary(), result.summary()
    assert evaluate(JobPosting("Data Analyst", "x", "", "SQL", experience_text="0-2 Yrs"), RULES).accepted


def test_fresher_bonus_needs_a_role_match():
    # Fresher jobs outside your roles get no bonus (support, sales-ish, SOC...).
    for title in ["Support Specialist", "Associate SOC Analyst", "Jr Executive - Vessel Performance"]:
        job = JobPosting(title, "x", "", "Python, SQL", experience_text="0-2 Yrs")
        assert not evaluate(job, RULES).accepted, title


def test_experienced_role_gets_no_fresher_bonus():
    job = JobPosting("AI Engineer", "x", "", "", experience_text="1-3 Yrs")
    result = evaluate(job, RULES)
    assert "fresher" not in result.summary() and result.score < 90


def test_freshers_title_beats_years_in_description():
    jd = ("Open to fresh graduates and professionals with 0-3 years of experience. "
          "Freshers, recent graduates, and candidates with up to 3 years of experience are eligible.")
    job = JobPosting("Generative AI Engineer - Freshers 2026/27 (Computer Science or AI Only)", "Digitals AI", "", jd)
    result = evaluate(job, RULES)
    assert result.accepted and result.score >= 90, result.summary()
    job = JobPosting("Generative AI Engineer - Freshers", "x", "", "3 years of Python experience preferred")
    assert evaluate(job, RULES).accepted


def test_freshers_not_wanted_is_not_fresher():
    job = JobPosting("Python Developer", "x", "", "Freshers need not apply. Strong Django skills.")
    assert "fresher" not in evaluate(job, RULES).summary()


def test_required_years_parsing():
    assert required_years(JobPosting("x", "y", description="candidates with up to 3 years of experience")) is None
    assert required_years(JobPosting("x", "y", experience_text="0-2 Yrs")) == 0
    assert required_years(JobPosting("x", "y", description="1-3 years of experience")) == 1
    assert required_years(JobPosting("x", "y", description="2+ years Python, minimum 4 years overall")) == 4
    assert required_years(JobPosting("x", "y", description="A company with 25 years of experience")) is None
    assert required_years(JobPosting("x", "y", description="Freshers welcome")) is None
