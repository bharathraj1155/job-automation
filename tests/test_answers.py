import pytest

from jobbot.answers import Answer, AnswerBook, pick_option
from jobbot.config import load_profile

# Your real profile with fixed skill numbers, so editing profile.yaml never breaks the tests.
PROFILE = load_profile().model_copy(deep=True)
PROFILE.skills = {"Python": 1, "SQL": 0.5, "LLM": 0.5, "Generative AI": 0.5, "LangChain": 0.5,
                  "scikit-learn": 0.5, "Machine Learning": 1, "FastAPI": 0.5, "React": 0.5,
                  "Artificial Intelligence": 1}
PROFILE.unlisted_skill_years = None
PROFILE.compensation.current_ctc_lpa, PROFILE.compensation.expected_ctc_lpa = 3, 4


ANSWERS = """
- question: How did you hear about this job?
  also:
    - How did you hear about us?
  answer: Job portal
- question: Are you willing to work in rotational shifts?
  answer: null
- question: Do you have a valid passport?
  answer: yes
"""


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "answers.yaml"
    path.write_text(ANSWERS, encoding="utf-8")
    return AnswerBook(PROFILE, path)


def test_skill_alias_and_role_words(tmp_path):
    from jobbot.config import load_rules
    b = AnswerBook(PROFILE, tmp_path / "none.yaml", skill_aliases=load_rules().match.skill_aliases())
    # Asked by Infosys's chatbot on Naukri.
    assert b.answer("How many years of experience do you have in Gen ai engineer?").value == "0.5"
    assert b.answer("How many years of experience do you have in Python developer?").value == "1"
    assert b.answer("How many years of experience do you have in Java developer?") is None


@pytest.mark.parametrize("question, options, expected", [
    # All seen in LinkedIn Easy Apply forms.
    ("What is your current and Expected CTC?", None, None),   # filled in below
    ("Are you an Immediate Joiner? If yes Mention Below.", ["Yes", "No"], "Yes"),
    ("Have you completed the following level of education: Bachelor's Degree?", ["Yes", "No"], "Yes"),
    ("Have you completed the following level of education: Master's Degree?", ["Yes", "No"], "No"),
    ("How many years of work experience do you have with Python (Programming Language)?", None, "1"),
    ("How many years of work experience do you have with Scikit Learn?", None, "0.5"),
    ("How many years of work experience do you have with PostgreSQL?", None, None),   # not SQL
])
def test_linkedin_questions(tmp_path, question, options, expected):
    from jobbot.config import load_rules
    profile = PROFILE.model_copy(deep=True)
    profile.compensation.current_ctc_lpa, profile.compensation.expected_ctc_lpa = 3, 4
    profile.unlisted_skill_years = None
    b = AnswerBook(profile, tmp_path / "none.yaml", skill_aliases=load_rules().match.skill_aliases())
    found = b.answer(question, options)
    if question.startswith("What is your current and Expected"):
        assert found.value == "Current: 3 LPA, Expected: 4 LPA"
    elif expected is None:
        assert found is None
    else:
        assert found.value == expected


def test_skill_with_bracket_falls_back_to_answers_file(tmp_path):
    path = tmp_path / "answers.yaml"
    path.write_text("- question: How many years of experience do you have in Artificial Intelligence?\n"
                    "  answer: 1\n", encoding="utf-8")
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = None
    b = AnswerBook(profile, path)
    # Asked by Luxoft on LinkedIn; LinkedIn had pre-filled an old "2".
    assert b.answer("How many years of work experience do you have with Artificial Intelligence (AI)?").value == "1"


def test_location_city(book):
    assert book.answer("Location (city)").value == "Chennai"


def test_unlisted_skill_years(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = 0
    b = AnswerBook(profile, tmp_path / "none.yaml")
    assert b.answer("How many years of work experience do you have with PostgreSQL?").value == "0"


@pytest.mark.parametrize("question, unlisted, expected", [
    ("Do you have working experience in AI, LLMs, and Generative AI?", None, "Yes"),
    ("Have you worked hands-on with PyTorch and Hugging Face Transformers?", 0, "No"),
    ("Have you worked hands-on with PyTorch and Hugging Face Transformers?", None, None),   # ask you
    ("Do you have experience with React or Angular?", 0, "Yes"),
    ("Do you have experience with Python and MySQL?", 0, "No"),
    ("Do you have knowledge of scikit learn?", None, "Yes"),
    ("Do you have experience working in a fast-paced environment?", 0, None),   # not a skill
])
def test_has_experience_from_skills(tmp_path, question, unlisted, expected):
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = unlisted
    found = AnswerBook(profile, tmp_path / "none.yaml").answer(question, ["Yes", "No"])
    assert (found.value if found else None) == expected


def test_relevant_experience_falls_back_to_answers_file(tmp_path):
    path = tmp_path / "answers.yaml"
    path.write_text("- question: Do you have relevant experience in AI Consulting Projects ?\n  answer: 'Yes'\n",
                    encoding="utf-8")
    # "relevant experience" also matches the total-experience rule ("0.5"), which is not an option.
    assert AnswerBook(PROFILE, path).answer("Do you have relevant experience in AI Consulting Projects ?",
                                             ["Yes", "No"]).value == "Yes"


def test_school_marks_are_not_degree_cgpa(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.education[0].grade = "8.5"
    profile.school_marks.tenth, profile.school_marks.twelfth = None, None
    b = AnswerBook(profile, tmp_path / "none.yaml")
    assert b.answer("What was your 12th percentage?") is None
    assert b.answer("10th marks (%)") is None
    assert b.answer("Graduation CGPA").value == "8.5"
    profile.school_marks.tenth, profile.school_marks.twelfth = 84, 64
    b = AnswerBook(profile, tmp_path / "none.yaml")
    assert b.answer("What was your 12th percentage?").value == "64"
    assert b.answer("SSLC / 10th marks (%)").value == "84"
    assert b.answer("HSC percentage").value == "64"


@pytest.mark.parametrize("question, expected", [
    # Seen on LinkedIn (round 2), with the general rules they led to.
    ("How many years of Banking experience do you currently have?", "0"),
    ("How many years of Machine Learning experience do you currently have?", "1"),
    ("Do you have 2+ years of professional experience building AI or ML systems used in real operations "
     "(not counting internships or academic projects)?", "No"),
    ("Do you have 1+ years of experience in Python?", "Yes"),
    ("Do you have 3 or more years of experience with Python?", "No"),
    ("Are you willing to work out of our plant in Chennai?", "Yes"),
    ("Are you willing to sign a bond of 2 years?", "Yes"),   # willingness, not an experience question
])
def test_round_two_rules(tmp_path, question, expected):
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = 0
    profile.experience.total_years = 0.5
    found = AnswerBook(profile, tmp_path / "none.yaml").answer(question, ["Yes", "No"] if expected in ("Yes", "No", None) else None)
    assert (found.value if found else None) == expected


def test_skill_inside_longer_phrase(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = 0
    b = AnswerBook(profile, tmp_path / "none.yaml")
    # Asked by MathCo on LinkedIn.
    q = "How many years of hands-on experience do you have with Python for Data Science (Pandas, NumPy, Scikit-learn)?"
    assert b.answer(q).value == "1"
    assert b.answer("How many years of work experience do you have with PostgreSQL?").value == "0"


def test_years_for_several_skills(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.unlisted_skill_years = 0
    b = AnswerBook(profile, tmp_path / "none.yaml")
    # Asked by PwC on Naukri: needs both, cloud is 0.
    assert b.answer("How many years of experience in Ai and cloud (any cloud Aws/azure/gcp)").value == "0"
    assert b.answer("How many years of experience do you have in Java or Python?").value == "1"
    assert b.answer("How many years of experience do you have in Python and SQL?").value == "0.5"


@pytest.mark.parametrize("question, options, expected", [
    ("Are you willing to work in night shifts?", ["Yes", "No"], "Yes"),
    ("Are you comfortable with a 3-month probation period?", ["Yes", "No"], "Yes"),
    ("Would you be open to travelling to client locations?", None, "Yes"),
    ("Is it okay for you to work from our Ambattur office?", ["Yes, I am okay", "No"], "Yes, I am okay"),
    ("Can you join within 15 days?", ["Yes", "No"], "Yes"),
    # Facts and money are never assumed:
    ("Are you willing to share a valid driving license?", ["Yes", "No"], None),
    ("Are you okay with a salary of 2.5 LPA?", ["Yes", "No"], None),
    ("Are you willing to pay a registration fee?", ["Yes", "No"], None),
    ("Are you comfortable with a CTC lower than your expectation?", ["Yes", "No"], None),
])
def test_yes_to_willingness(tmp_path, question, options, expected):
    found = AnswerBook(PROFILE, tmp_path / "none.yaml").answer(question, options)
    assert (found.value if found else None) == expected


def test_willingness_can_be_switched_off(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.preferences.yes_to_willingness = False
    assert AnswerBook(profile, tmp_path / "none.yaml").answer("Are you willing to work night shifts?") is None


def test_phone_dropdown_and_name_halves(tmp_path):
    b = AnswerBook(PROFILE, tmp_path / "none.yaml")
    codes = ["Afghanistan (+93)", "India (+91)", "United States (+1)", "Andorra (+376)"]
    assert b.answer("Mobile Phone", codes).value == "India (+91)"       # was "+93" via fuzzy matching
    assert b.answer("Mobile Phone").value == PROFILE.personal.phone      # a text box still gets the number
    assert b.answer("Phone", ["+93", "+91", "+1"]).value == "+91"
    assert b.answer("First").value == PROFILE.personal.first_name
    assert b.answer("Last").value == PROFILE.personal.last_name
    assert pick_option(Answer(PROFILE.personal.phone, "x"), ["+93", "+91"]) is None


def test_answer_alternatives(tmp_path):
    path = tmp_path / "answers.yaml"
    path.write_text("- question: Disability status\n"
                    "  answer: [I don't wish to answer, Decline to self identify]\n", encoding="utf-8")
    b = AnswerBook(PROFILE, path)
    assert b.answer("Disability status", ["Yes", "No", "Decline to self identify"]).value == "Decline to self identify"
    assert b.answer("Disability status").value == "I don't wish to answer"


def test_unquoted_yes_means_yes(book):
    assert book.answer("Do you have a valid passport?", ["Yes", "No"]).value == "Yes"


@pytest.mark.parametrize("question, expected", [
    ("First Name*", "Bharath raj"),
    ("Last name", "M"),
    ("Email address", "Bharathraj115518@gmail.com"),
    ("Mobile Number", "6380938676"),
    ("What is your notice period?", "Immediate"),
    ("Are you willing to relocate?", "Yes"),
    ("Do you require visa sponsorship?", "No"),
    ("Are you legally authorized to work in India?", "Yes"),
    ("How many years of experience do you have with Python?", "1"),
    ("How many years of work experience do you have with LangChain?", "0.5"),
    ("Total years of experience", "0.5"),
    ("Year of graduation", "2024"),
    ("How did you hear about us?", "Job portal"),
])
def test_known_answers(book, question, expected):
    found = book.answer(question)
    assert found is not None, question
    assert found.value == expected


@pytest.mark.parametrize("question", [
    "How many years of experience do you have with Java?",  # skill not in profile
    "Are you authorized to work in the United States?",     # only India is known
    "Do you have a valid driver's license?",                # a fact about you: never assumed
    "Why do you want to join us?",
])
def test_unknown_answers_return_none(book, question):
    assert book.answer(question) is None


def test_options_mapping(book):
    assert book.answer("Notice period", ["15 days or less", "1 month", "2 months"]).value == "15 days or less"
    assert book.answer("Willing to relocate?", ["Yes", "No"]).value == "Yes"
    years = book.answer("Years of experience in Python", ["Less than 1 year", "1-3 years", "3+ years"])
    assert years.value == "1-3 years"


def test_pick_option_without_match():
    assert pick_option(Answer("Maybe", "x"), ["Yes", "No"]) is None


def test_record_unknown_appends_once(book):
    assert book.record_unknown("Do you have a two-wheeler?", ["Yes", "No"], "Acme - AI Engineer")
    assert not book.record_unknown("Do you have a two wheeler?")
    assert [e["question"] for e in book.unanswered()][-1] == "Do you have a two-wheeler?"
    assert book.answer("Do you have a two-wheeler?") is None


def test_unanswered_live_in_their_own_file(book):
    pending = book.pending_path
    # The null entry from answers.yaml was moved out, comments and all.
    assert "rotational shifts" in pending.read_text(encoding="utf-8")
    assert "rotational shifts" not in book.path.read_text(encoding="utf-8")
    book.record_unknown("Do you have a two-wheeler?", ["Yes", "No"])
    assert "two-wheeler" not in book.path.read_text(encoding="utf-8")
    # Once answered there, it moves to answers.yaml and is used.
    pending.write_text(pending.read_text(encoding="utf-8").replace(
        "two-wheeler?\n  answer: null", "two-wheeler?\n  # filled by you\n  answer: 'Yes'"), encoding="utf-8")
    book.reload()
    assert book.answer("Do you have a two-wheeler?", ["Yes", "No"]).value == "Yes"
    assert "# filled by you" in book.path.read_text(encoding="utf-8")
    assert "two-wheeler" not in pending.read_text(encoding="utf-8")
    assert [e["question"] for e in book.unanswered()] == ["Are you willing to work in rotational shifts?"]


def test_unquoted_date_and_numbers_load_as_text(tmp_path):
    from jobbot.config import load_profile as load
    text = """
personal: {first_name: A, last_name: B, email: a@b.c, phone: 9999999999, pincode: 600089}
resume_path: r.pdf
experience: {total_years: 1, total_months: 12, currently_employed: false}
education: [{degree: B.Tech, institution: X, grade: 8.2}]
extra: {date_of_birth: 2003-06-26}
"""
    path = tmp_path / "profile.yaml"
    path.write_text(text, encoding="utf-8")
    p = load(path)
    assert p.extra["date_of_birth"] == "2003-06-26"
    assert p.personal.pincode == "600089"
    assert p.education[0].grade == "8.2"


def test_ctc_units(tmp_path):
    profile = PROFILE.model_copy(deep=True)
    profile.compensation.expected_ctc_lpa = 6
    b = AnswerBook(profile, tmp_path / "none.yaml")
    assert b.answer("Expected CTC (in Lakhs)").value == "6"
    assert b.answer("Expected CTC", numeric=True).value == "600000"
    assert b.answer("Expected salary").value == "6 LPA"


def test_required_marker_after_star_is_ignored():
    from jobbot.answers import normalize
    assert normalize("Last name* Required") == normalize("Last name")
    assert normalize("Is visa sponsorship required?") == "is visa sponsorship required"
