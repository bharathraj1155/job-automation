"""Answers application questions from profile.yaml and answers.yaml.

Order of lookup:
  1. Built-in rules that read profile.yaml (name, email, CTC, notice period, ...).
  2. "Years of experience with X" from the skills section of profile.yaml.
  3. Fuzzy match against the questions in answers.yaml.
Anything else returns None. The caller then skips the job and records the
question in tobeanswered.yaml so you can answer it once; answered entries are
moved from there to answers.yaml the next time the answers are loaded.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable

import yaml
from rapidfuzz import fuzz, process

from .config import ANSWERS_PATH, TO_ANSWER_PATH, Profile, read_yaml

FUZZY_THRESHOLD = 88
OPTION_THRESHOLD = 85

FOREIGN_COUNTRIES = re.compile(
    r"\b(us|usa|united states|america|uk|united kingdom|canada|australia|germany|europe|eu|"
    r"singapore|uae|dubai|japan|ireland|netherlands|new zealand)\b"
)


@dataclass
class Answer:
    value: str
    source: str
    number: float | None = None   # set when the answer is numeric, for range options like "0-15 days"
    alternatives: tuple[str, ...] = ()   # other acceptable option texts, tried in order


def _clean_answer(a):
    """YAML gives true/false for an unquoted yes/no and numbers for 1; the bot wants text."""
    if isinstance(a, bool):
        return "Yes" if a else "No"
    if isinstance(a, list):
        return [_clean_answer(x) for x in a] or None
    return None if a is None else str(a)


# Short forms people use for skills -> the name used in profile.yaml (normalized).
COMMON_ALIASES = {
    "ai": "artificial intelligence", "ml": "machine learning", "genai": "generative ai", "gen ai": "generative ai",
    "llms": "llm", "large language models": "llm", "large language model": "llm", "js": "javascript",
    "ts": "typescript", "postgres": "postgresql", "sklearn": "scikit-learn", "scikit learn": "scikit-learn",
    "reactjs": "react", "react.js": "react", "nextjs": "next.js", "next js": "next.js", "node": "express.js",
    "nodejs": "express.js", "node.js": "express.js", "express": "express.js", "rest apis": "rest api",
    "apis": "rest api", "api": "rest api", "restful apis": "rest api", "html5": "html", "css3": "css",
    "agentic ai": "ai agents", "ai agent": "ai agents", "agents": "ai agents", "rag": "llm",
    "natural language processing": "nlp", "computer vision": "opencv", "github": "git",
    "prompting": "prompt engineering", "ai prompting": "prompt engineering", "tailwind": "tailwind css",
}
# Words around a skill name that are not part of it ("Python programming", "React projects").
_SKILL_FILLER = re.compile(r"\b(projects?|development|developing|tools?|frameworks?|technologies|technology|"
                           r"platforms?|libraries|library|concepts|the|any|programming|languages?|based|"
                           r"solutions?|applications?|apps?|hands-on|hands on|working|practical|using|with)\b")
# Experience that is about a setting, not a skill: left to answers.yaml / you.
_NOT_A_SKILL = re.compile(r"\b(industry|domain|field|sector|company|companies|environment|team|role|position|"
                          r"client|clients|customer|customers|startup|consulting|shift|shifts|healthcare|health care|"
                          r"hospital|banking|finance|bfsi|retail|sales|support|management)\b")
_WILLINGNESS = re.compile(
    r"^(?:are|would|will|is it)\s+(?:you\s+)?.{0,30}?\b(?:willing|comfortable|ok|okay|open|ready|interested|fine|"
    r"flexible|agreeable|available)\b|^can you\s+(?:work|join|relocate|commute|travel|start)\b")
_NOT_WILLINGNESS = re.compile(
    r"\b(licen[cs]e|passport|visa|certificat\w*|degree|document\w*|disab\w*|veteran|criminal|"
    r"salary|ctc|stipend|pay|paid|package|lpa|compensation|fee|fees|deposit|payment|charges?|cost|"
    r"reduce|reduction|cut|lower|less than)\b")
_INDUSTRY_YEARS = re.compile(r"^how many years of (.+?) experience do you (?:currently )?have$")
_AT_LEAST_YEARS = re.compile(
    r"^(?:do|have|are|did)\s+you\b.{0,40}?\b(\d+(?:\.\d+)?)\s*\+?\s*(?:or more\s+|plus\s+)?(?:years?|yrs?)\b")
_HAS_EXPERIENCE = re.compile(
    r"^(?:do|did|have|has)\s+you\s+.{0,40}?\b(?:experience|experienced|worked|work|exposure|knowledge|"
    r"hands-on|used|familiar|familiarity)\b.{0,25}?\b(?:with|in|on|using|of)\s+(.+)$")


def normalize(text: str) -> str:
    # "Last name* Required" (Kitron and other careers sites): the word after the * is a marker
    text = re.sub(r"\*\s*required\b", " ", text.lower()).replace("*", " ")
    text = re.sub(r"\(\s*(required|optional)\s*\)", " ", text)
    text = re.sub(r"[^a-z0-9+#.\- ]+", " ", text)
    return " ".join(text.split()).strip(" .-")


def _fmt_number(x: float) -> str:
    return f"{x:g}"


def _yes_no(flag: bool) -> str:
    return "Yes" if flag else "No"


# ------------------------------------------------------------- profile rules

Rule = tuple[re.Pattern, Callable[[Profile, str, bool], Answer | None]]


def _ans(value, source: str, number: float | None = None) -> Answer | None:
    if value is None:
        return None
    return Answer(str(value), source, number)


def _ctc(lpa: float | None, q: str, numeric: bool, source: str) -> Answer | None:
    if lpa is None:
        return None
    if re.search(r"lakh|lac|lpa|\blacs?\b", q):
        return Answer(_fmt_number(lpa), source, lpa)
    if re.search(r"per month|monthly", q):
        monthly = round(lpa * 100_000 / 12)
        return Answer(str(monthly), source, monthly)
    rupees = round(lpa * 100_000)
    return Answer(str(rupees) if numeric else f"{_fmt_number(lpa)} LPA", source, rupees)


def _authorized(p: Profile, q: str, numeric: bool) -> Answer | None:
    if FOREIGN_COUNTRIES.search(q):
        return None
    return _ans(_yes_no(p.work_authorization.authorized_in_india), "profile.work_authorization")


def _sponsorship(p: Profile, q: str, numeric: bool) -> Answer | None:
    if FOREIGN_COUNTRIES.search(q):
        return None
    return _ans(_yes_no(p.work_authorization.requires_sponsorship), "profile.work_authorization")


def _notice(p: Profile, q: str, numeric: bool) -> Answer | None:
    days = p.experience.notice_period_days
    if numeric or "days" in q:
        return _ans(days, "profile.notice_period", days)
    return _ans(p.experience.notice_period_text or (f"{days} days" if days is not None else None),
                "profile.notice_period", days)


def _office(p: Profile, q: str, numeric: bool) -> Answer | None:
    modes = set(p.preferences.work_modes)
    return _ans(_yes_no(bool(modes & {"onsite", "hybrid"})), "profile.work_modes")


def _work_location(p: Profile, q: str, numeric: bool) -> Answer | None:
    """"Willing to work out of our plant/office in X?": yes if you relocate or X is one of your cities."""
    if p.preferences.willing_to_relocate:
        return _ans("Yes", "profile.preferences")
    places = [loc.lower() for loc in p.preferences.preferred_locations] + [(p.personal.current_city or "").lower()]
    return _ans(_yes_no(any(pl and pl in q for pl in places)), "profile.preferences")


def _total_years(p: Profile, q: str, numeric: bool) -> Answer | None:
    if "month" in q:
        return _ans(p.experience.total_months, "profile.experience", p.experience.total_months)
    y = p.experience.total_years
    return _ans(_fmt_number(y), "profile.experience", y)


def _current_and_expected(p: Profile, q: str, numeric: bool) -> Answer | None:
    cur, exp = p.compensation.current_ctc_lpa, p.compensation.expected_ctc_lpa
    if cur is None or exp is None:
        return None
    return Answer(f"Current: {_fmt_number(cur)} LPA, Expected: {_fmt_number(exp)} LPA", "profile.compensation")


def _immediate_joiner(p: Profile, q: str, numeric: bool) -> Answer | None:
    days = p.experience.notice_period_days
    return None if days is None else _ans(_yes_no(days == 0), "profile.notice_period")


_DEGREE_LEVELS = {
    "bachelor": r"b\.?\s?tech|b\.?\s?e\b|bachelor|b\.?\s?sc|bca|b\.?\s?com|b\.?\s?a\b",
    "master": r"m\.?\s?tech|master|m\.?\s?sc|mca|mba|m\.?\s?e\b",
    "doctor": r"ph\.?\s?d|doctor",
}


def _has_degree(p: Profile, q: str, numeric: bool) -> Answer | None:
    level = next((lvl for lvl in _DEGREE_LEVELS if lvl in q), None)
    if not level:
        return None
    have = any(re.search(_DEGREE_LEVELS[level], e.degree.lower()) for e in p.education)
    return _ans(_yes_no(have), "profile.education")


def _latest_education(p: Profile):
    return max(p.education, key=lambda e: e.end_year or 0) if p.education else None


def _degree_education(p: Profile):
    """The main degree (B.Tech etc.), not short courses."""
    degrees = [e for e in p.education if re.search(r"b\.?\s?tech|b\.?e\b|bachelor|m\.?\s?tech|master|b\.?sc|m\.?sc|mca|bca", e.degree.lower())]
    return degrees[-1] if degrees else _latest_education(p)


def _r(pattern: str) -> re.Pattern:
    return re.compile(pattern)


PROFILE_RULES: list[Rule] = [
    (_r(r"^(your )?first name$|^given name$|^first$"), lambda p, q, n: _ans(p.personal.first_name, "profile.personal")),
    (_r(r"^(your )?(last name|surname|family name)$|^last$"), lambda p, q, n: _ans(p.personal.last_name, "profile.personal")),
    (_r(r"^(your )?(full )?name$|^candidate name$"), lambda p, q, n: _ans(p.personal.full_name, "profile.personal")),
    (_r(r"e-?mail"), lambda p, q, n: _ans(p.personal.email, "profile.personal")),
    (_r(r"country code|dialing code"), lambda p, q, n: _ans(p.personal.phone_country_code, "profile.personal")),
    (_r(r"phone|mobile|contact number|whatsapp"), lambda p, q, n: _ans(p.personal.phone, "profile.personal")),
    (_r(r"linkedin"), lambda p, q, n: _ans(p.personal.linkedin_url, "profile.personal")),
    (_r(r"github"), lambda p, q, n: _ans(p.personal.github_url, "profile.personal")),
    (_r(r"portfolio|personal website|^website$"), lambda p, q, n: _ans(p.personal.portfolio_url, "profile.personal")),
    (_r(r"pin ?code|postal code|zip"), lambda p, q, n: _ans(p.personal.pincode, "profile.personal")),
    (_r(r"^state$|state of residence"), lambda p, q, n: _ans(p.personal.current_state, "profile.personal")),
    (_r(r"^country$|country of residence"), lambda p, q, n: _ans(p.personal.country, "profile.personal")),
    (_r(r"current (location|city)|where are you (currently )?(located|based)|^city$|^location( city)?$|"
        r"^city( location)?$|city you live"),
     lambda p, q, n: _ans(p.personal.current_city, "profile.personal")),
    (_r(r"immediate(ly)? join|join immediately"), _immediate_joiner),
    (_r(r"notice period|how soon can you (join|start)|earliest (start|joining)|when can you (start|join)"), _notice),
    (_r(r"current.{0,25}\b(and|&|/)\b.{0,25}expected (ctc|salary|compensation|pay)"), _current_and_expected),
    (_r(r"(completed|have|hold|possess|earned|pursuing).{0,50}(bachelor|master|doctor)"), _has_degree),
    (_r(r"expected (ctc|salary|compensation|pay)|salary expectation|expected annual"),
     lambda p, q, n: _ctc(p.compensation.expected_ctc_lpa, q, n, "profile.compensation")),
    (_r(r"(current|present|last drawn).{0,15}\b(ctc|salary|compensation|pay|package)|current annual"),
     lambda p, q, n: _ctc(p.compensation.current_ctc_lpa, q, n, "profile.compensation")),
    (_r(r"relocat"), lambda p, q, n: _ans(_yes_no(p.preferences.willing_to_relocate), "profile.preferences")),
    (_r(r"sponsor"), _sponsorship),
    (_r(r"authori[sz]ed to work|legally (allowed|eligible|permitted) to work|eligible to work|work permit|right to work"),
     _authorized),
    (_r(r"(willing|ok|okay|comfortable|open|able|ready).{0,40}\b(work|working|join|report|based)\b.{0,40}"
        r"\b(office|plant|site|factory|campus|facility|warehouse|location)\b"), _work_location),
    (_r(r"work(ing)? from (the )?office|on-?site|hybrid|commute"), _office),
    (_r(r"currently (employed|working)|are you (currently )?working"),
     lambda p, q, n: _ans(_yes_no(p.experience.currently_employed), "profile.experience")),
    (_r(r"current (company|employer|organi[sz]ation)"), lambda p, q, n: _ans(p.experience.current_company, "profile.experience")),
    (_r(r"current (designation|title|role|job title)"), lambda p, q, n: _ans(p.experience.current_title, "profile.experience")),
    (_r(r"(year of (graduation|passing)|graduation year|passing year|passed out|year of completion)"),
     lambda p, q, n: (e := _degree_education(p)) and _ans(e.end_year, "profile.education", e.end_year)),
    # 10th/12th marks come from school_marks, never from your degree CGPA.
    (_r(r"\b(12th|twelfth|hsc|class (xii|12)|puc|higher secondary|intermediate)\b"),
     lambda p, q, n: _ans(_fmt_number(p.school_marks.twelfth), "profile.school_marks", p.school_marks.twelfth)
     if p.school_marks.twelfth is not None else None),
    (_r(r"\b(10th|tenth|sslc|ssc|class (x|10)|matriculation)\b"),
     lambda p, q, n: _ans(_fmt_number(p.school_marks.tenth), "profile.school_marks", p.school_marks.tenth)
     if p.school_marks.tenth is not None else None),
    (_r(r"cgpa|gpa|percentage|aggregate|grade"),
     lambda p, q, n: (e := _degree_education(p)) and _ans(e.grade, "profile.education")),
    (_r(r"(university|college|institut|school) (name|attended)|^(university|college)$|which (university|college)"),
     lambda p, q, n: (e := _degree_education(p)) and _ans(e.institution, "profile.education")),
    (_r(r"highest (degree|qualification|education)|^(degree|qualification|education)$"),
     lambda p, q, n: (e := _degree_education(p)) and _ans(e.degree, "profile.education")),
    (_r(r"gender"), lambda p, q, n: _ans(p.extra.get("gender"), "profile.extra")),
    (_r(r"date of birth|\bdob\b|birth date"), lambda p, q, n: _ans(p.extra.get("date_of_birth"), "profile.extra")),
    # Must come after skill-specific questions are handled (see AnswerBook.answer).
    (_r(r"(total|overall|relevant|professional|work) (years of )?experience|years of (total |overall |professional |work |relevant )?experience( do you have)?$|how many years (of )?experience"),
     _total_years),
]

_SKILL_YEARS = re.compile(
    r"(?:years?|yrs?)\b.{0,40}?\b(?:experience|exp|worked|working)\b.{0,20}?\b(?:with|in|on|using|of)\s+(?:the\s+)?(.+)$"
)
_SKILL_YEARS_ALT = re.compile(r"^(.+?)\s*[-:(]?\s*(?:years? of experience|experience in years|yrs? of exp)")


# ----------------------------------------------------------------- options

_NUM = re.compile(r"\d+(?:\.\d+)?")


def _option_range(option: str) -> tuple[float, float] | None:
    o = normalize(option)
    nums = [float(x) for x in _NUM.findall(o)]
    if "immediate" in o:
        return (0, 0)
    if not nums:
        return None
    if len(nums) >= 2:
        return (nums[0], nums[1])
    n = nums[0]
    if re.search(r"less|under|below|upto|up to|within|or less|<|maximum|max", o):
        return (0, n - 1e-9 if re.search(r"less than|under|below|<", o) else n)
    if re.search(r"more|above|over|\+|or more|>|minimum|at least", o):
        return (n + 1e-9 if re.search(r"more than|above|over|>", o) else n, math.inf)
    return (n, n)


def pick_option(answer: Answer, options: list[str]) -> str | None:
    """Maps an answer onto one of a dropdown's/radio group's options, or None."""
    want = normalize(answer.value)
    norm = {o: normalize(o) for o in options}
    for o, n in norm.items():
        if n == want:
            return o
    if want in ("yes", "no"):
        for o, n in norm.items():
            if n.split(" ")[0] == want or n in ({"true", "y"} if want == "yes" else {"false", "n"}):
                return o
    # A whole-token match ("+91" in "India (+91)") beats fuzzy matching, which would happily
    # pick "+93" for a phone number because "93" appears inside it.
    token = re.compile(r"(?<![\w+])" + re.escape(want) + r"(?!\w)")
    whole = [o for o, n in norm.items() if token.search(n)]
    if whole:
        return min(whole, key=len)
    if re.fullmatch(r"\+?[\d ]{5,}", want):
        return None   # a phone-like number: exact matches only
    if answer.number is not None:
        for o in options:
            r = _option_range(o)
            if r and r[0] <= answer.number <= r[1]:
                return o
    best = process.extractOne(want, norm, scorer=fuzz.WRatio, score_cutoff=OPTION_THRESHOLD)
    return best[2] if best else None


# ---------------------------------------------------------------- answer book

TO_ANSWER_HEADER = """\
# Questions the bot met and could not answer. Each job that asked one is skipped.
#
# Fill in `answer:` (for multiple-choice questions, copy one of the options). The next
# time the bot loads its answers it moves the entry to answers.yaml and retries the job.
# Leave it null to keep skipping such jobs.

"""


def _split_entries(text: str) -> list[tuple[bool, str]]:
    """The file as (is_entry, text) chunks: each top-level `- ` entry with its indented lines, and the rest."""
    chunks: list[tuple[bool, str]] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("- "):
            chunks.append((True, line))
        elif chunks and chunks[-1][0] and (line.startswith((" ", "\t")) or not line.strip()):
            chunks[-1] = (True, chunks[-1][1] + line)
        elif chunks and not chunks[-1][0]:
            chunks[-1] = (False, chunks[-1][1] + line)
        else:
            chunks.append((False, line))
    return chunks


def _is_answered(entry_text: str) -> bool:
    parsed = yaml.safe_load(entry_text) or [{}]
    return _clean_answer(parsed[0].get("answer")) is not None


def _move_entries(src: Path, dst: Path, answered: bool, header: str = "") -> None:
    """Moves the entries of `src` that are answered (or, with answered=False, still null) to the end of `dst`.

    Works on the text, so the comments inside an entry move with it.
    """
    if not src.exists():
        return
    chunks = _split_entries(src.read_text(encoding="utf-8"))
    moving = [t for is_entry, t in chunks if is_entry and _is_answered(t) == answered]
    if not moving:
        return
    before = dst.read_text(encoding="utf-8") if dst.exists() else header
    if before and not before.endswith("\n"):
        before += "\n"
    dst.write_text(before + "".join(t if t.endswith("\n") else t + "\n" for t in moving), encoding="utf-8")
    src.write_text("".join(t for is_entry, t in chunks if not (is_entry and t in moving)), encoding="utf-8")


class AnswerBook:
    def __init__(self, profile: Profile, path: Path = ANSWERS_PATH, skill_aliases: dict[str, str] | None = None,
                 use_ai: bool = False, pending_path: Path | None = None):
        self.profile = profile
        self.path = path
        # Questions waiting for an answer; next to answers.yaml unless given.
        self.pending_path = pending_path or (TO_ANSWER_PATH if path == ANSWERS_PATH
                                             else path.with_name(TO_ANSWER_PATH.name))
        self.skill_aliases = {normalize(a): normalize(name) for a, name in (skill_aliases or {}).items()}
        self.use_ai = use_ai   # ask Claude (jobbot/ai.py) when nothing on file answers a question
        self.reload()

    def reload(self) -> None:
        # Keep the two files apart: answered entries live in answers.yaml, unanswered in tobeanswered.yaml.
        _move_entries(self.path, self.pending_path, answered=False, header=TO_ANSWER_HEADER)
        _move_entries(self.pending_path, self.path, answered=True)
        entries = []
        for p in (self.path, self.pending_path):
            if p.exists():
                entries += read_yaml(p) or []
        for e in entries:
            e["answer"] = _clean_answer(e.get("answer"))
        self.entries = entries
        self.known = {}
        for e in entries:
            for q in [e.get("question"), *(e.get("also") or [])]:
                # A blank entry the bot added must never hide a real answer to the same wording.
                if q and (e.get("answer") is not None or self.known.get(normalize(q)) is None):
                    self.known[normalize(q)] = e.get("answer")
        self.answered = {q: a for q, a in self.known.items() if a is not None}
        self.skills = {normalize(k): v for k, v in self.profile.skills.items()}

    def answer(self, question: str, options: list[str] | None = None, numeric: bool = False,
               allow_ai: bool = True) -> Answer | None:
        """Best answer for a form question, or None if the bot should not guess.

        Your profile and answers.yaml come first; Claude is asked only when they have
        nothing (and only if `use_ai` is on), and its answer is saved for next time.
        """
        found = self._answer_from_files(question, options, numeric) or self._willingness(question, options)
        if found is not None or not (allow_ai and self.use_ai):
            return found
        from . import ai
        got = ai.ask(question, options, numeric)
        if got is None:
            return None
        self.record_answer(question, got.value, options)
        number = float(got.value) if _NUM.fullmatch(got.value) else None
        return Answer(got.value, "claude (saved to answers.yaml)", number)

    def _willingness(self, question: str, options: list[str] | None) -> Answer | None:
        """Yes to "Are you willing / comfortable / okay to ...?" when nothing on file answers it.

        You have said yes to every such question so far (relocating, shifts, bonds, 6-day weeks,
        startups). Never used for facts about you (licence, documents, degree) or money.
        """
        q = normalize(question)
        if not self.profile.preferences.yes_to_willingness or not _WILLINGNESS.search(q) or _NOT_WILLINGNESS.search(q):
            return None
        found = Answer("Yes", "preferences.yes_to_willingness")
        if not options:
            return found
        picked = pick_option(found, options)
        return Answer(picked, found.source) if picked else None

    def _answer_from_files(self, question: str, options: list[str] | None, numeric: bool) -> Answer | None:
        q = normalize(question)
        # A dial-code dropdown next to the phone box ("Mobile Phone" with options like "India (+91)").
        if options and re.search(r"phone|mobile|country code|dial", q) and \
                sum(bool(re.search(r"\+\d{1,4}\b", o)) for o in options) >= 3:
            picked = pick_option(Answer(self.profile.personal.phone_country_code, "profile.personal"), options)
            return Answer(picked, "profile.personal") if picked else None
        if not q:
            return None
        # "Artificial Intelligence (AI)" -> "Artificial Intelligence" for skill names.
        # Commas become "and" first: normalize() drops them, which would glue "AI, LLMs" into one name.
        q_skill = normalize(re.sub(r"\([^)]*\)", " ", question).replace(",", " and "))
        # Yes/No "Do you have 2+ years of X?" first: it also looks like "years of experience in X".
        if (at_least := self._at_least_years(q_skill)) is not None:
            candidates = [self._from_bank(q), at_least]
        elif (skill_q := self._skill_years(q_skill))[0]:
            candidates = [skill_q[1], self._from_bank(q)]   # a skill you answered in answers.yaml
        elif (industry := _INDUSTRY_YEARS.search(q_skill)) is not None:
            candidates = [self._from_bank(q), self._industry_years(industry.group(1))]
        else:
            is_experience_question, from_skills = self._has_experience(q_skill)
            if is_experience_question:
                candidates = [self._from_bank(q), from_skills]   # your explicit answer wins
            else:
                candidates = [self._from_profile(q, numeric), self._from_bank(q)]
        candidates = [c for c in candidates if c is not None]
        if not options:
            return candidates[0] if candidates else None
        # The first candidate that fits one of the options: "relevant experience in X?" with
        # Yes/No options must not stop at a profile answer of "0.5".
        for found in candidates:
            for value in (found.value, *found.alternatives):
                picked = pick_option(Answer(value, found.source, found.number), options)
                if picked is not None:
                    return Answer(picked, found.source, found.number)
        return None

    def skill_years(self, name: str) -> float | None:
        """Years for a skill name from profile.yaml (aliases and near-spellings allowed), else None."""
        name = " ".join(_SKILL_FILLER.sub(" ", normalize(name)).split())
        name = self.skill_aliases.get(name) or COMMON_ALIASES.get(name, name)
        # Whole-name similarity: a partial match would answer "PostgreSQL" with your SQL years.
        best = process.extractOne(name, self.skills.keys(), scorer=fuzz.ratio, score_cutoff=FUZZY_THRESHOLD)
        if best:
            return self.skills[best[0]]
        # "Python for Data Science" -> Python: a skill contained as whole word(s); never part of a
        # word, so "postgresql" still does not match "sql".
        contained = [years for skill, years in self.skills.items()
                     if len(skill) > 2 and re.search(r"(?<![a-z0-9])" + re.escape(skill) + r"(?![a-z0-9])", name)]
        return max(contained) if contained else None

    def _skill_years(self, q: str) -> tuple[bool, Answer | None]:
        """(True, answer) for "years of experience with <skill>" questions, else (False, None).

        A skill not in profile.yaml is answered with `unlisted_skill_years`; when that
        is null it gives (True, None) so the question is asked instead of being
        answered with total experience.
        """
        m = _SKILL_YEARS.search(q) or _SKILL_YEARS_ALT.search(q)
        if not m:
            return False, None
        skill = m.group(1).strip(" ?.")
        skill = re.sub(r"\b(do you have|you have|engineer|engineering|developer|specialist|expert|role)\b", "", skill)
        skill = " ".join(skill.split())
        if not skill or skill in ("the", "it", "years") or re.search(
                r"\b(total|overall|relevant|professional|work|your|how|what|number)\b", skill) or _NOT_A_SKILL.search(skill):
            return False, None  # total or industry experience, handled by the profile rules / answers.yaml
        unlisted = self.profile.unlisted_skill_years
        parts = [p.strip() for p in re.split(r"\band\b|\bor\b", skill) if p.strip()]
        if len(parts) > 1:
            # "AI and cloud": you need both, so the smaller; "Java or Python": either, so the larger.
            values = [self.skill_years(p) for p in parts]
            if any(v is None for v in values) and unlisted is None:
                return True, None
            values = [unlisted if v is None else v for v in values]
            years = max(values) if re.search(r"\bor\b", skill) else min(values)
            return True, Answer(_fmt_number(years), "profile.skills", years)
        years = self.skill_years(skill)
        if years is None:
            if unlisted is None:
                return True, None
            return True, Answer(_fmt_number(unlisted), "profile.unlisted_skill_years", unlisted)
        return True, Answer(_fmt_number(years), "profile.skills", years)

    def _industry_years(self, name: str) -> Answer | None:
        """LinkedIn's "How many years of <industry> experience do you currently have?"."""
        years = self.skill_years(name)   # "Machine Learning experience" is a skill, not an industry
        if years is None:
            years = self.profile.unlisted_skill_years   # an industry absent from your work: 0
        return None if years is None else Answer(_fmt_number(years), "profile.skills", years)

    def _at_least_years(self, q: str) -> Answer | None:
        """Yes/No for "Do you have 2+ years of (Python) experience ...?".

        Uses the years of the skills the question names (the highest), or your
        total paid experience when it names none.
        """
        m = _AT_LEAST_YEARS.search(q)
        if not m or not re.search(r"\b(experience|exp|worked|working|hands-on)\b", q):
            return None   # e.g. "a bond of 2 years" is not about experience
        wanted = float(m.group(1))
        named = [self.skills[k] for k in self.skills if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", q)]
        for alias, target in (*COMMON_ALIASES.items(), *self.skill_aliases.items()):
            if target in self.skills and re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", q):
                named.append(self.skills[target])
        have = max(named) if named else self.profile.experience.total_years
        return Answer(_yes_no(have >= wanted), "profile.skills" if named else "profile.experience")

    def _has_experience(self, q: str) -> tuple[bool, Answer | None]:
        """Yes/No for "Do you have experience with X (and Y)?" from the skills in profile.yaml.

        Only for technical skills: "experience in a fast-paced environment" is left alone.
        """
        m = _HAS_EXPERIENCE.search(q)
        if not m:
            return False, None
        tail = m.group(1).strip(" ?.")
        if _NOT_A_SKILL.search(tail):
            return False, None
        any_of = bool(re.search(r"\bor\b", tail))
        names = [" ".join(_SKILL_FILLER.sub(" ", part).split()) for part in re.split(r",|\band\b|\bor\b|/|&", tail)]
        names = [n for n in names if n]
        if not names or any(len(n.split()) > 4 for n in names):
            return False, None
        years = [self.skill_years(n) for n in names]
        unlisted = self.profile.unlisted_skill_years
        if any(y is None for y in years) and unlisted is None:
            return True, None
        have = [(y if y is not None else unlisted) > 0 for y in years]
        return True, Answer(_yes_no(any(have) if any_of else all(have)), "profile.skills")

    def _from_profile(self, q: str, numeric: bool) -> Answer | None:
        for pattern, get in PROFILE_RULES:
            if pattern.search(q):
                return get(self.profile, q, numeric) or None
        return None

    def _from_bank(self, q: str) -> Answer | None:
        if q in self.answered:
            return self._bank_answer(self.answered[q])
        best = process.extractOne(q, self.answered.keys(), scorer=fuzz.token_sort_ratio,
                                  score_cutoff=FUZZY_THRESHOLD)
        return self._bank_answer(self.answered[best[0]]) if best else None

    @staticmethod
    def _bank_answer(value: str | list[str]) -> Answer:
        values = value if isinstance(value, list) else [value]
        first = values[0]
        number = float(first) if _NUM.fullmatch(first.strip()) else None
        return Answer(first, "answers.yaml", number, tuple(values[1:]))

    def record_unknown(self, question: str, options: list[str] | None = None, seen_at: str = "") -> bool:
        """Appends a question to tobeanswered.yaml with `answer: null`. False if it is already on file."""
        q = normalize(question)
        if not q or q in self.known:
            return False
        if process.extractOne(q, self.known.keys(), scorer=fuzz.token_sort_ratio, score_cutoff=FUZZY_THRESHOLD):
            return False
        entry = {"question": question.strip().rstrip("*").strip(), "answer": None}
        if options:
            entry["options"] = options
        if seen_at:
            entry["seen_at"] = seen_at
        text = yaml.safe_dump([entry], allow_unicode=True, sort_keys=False, width=120)
        if not self.pending_path.exists():
            self.pending_path.write_text(TO_ANSWER_HEADER, encoding="utf-8")
        with self.pending_path.open("a", encoding="utf-8") as f:
            f.write(text)
        self.reload()
        return True

    def record_answer(self, question: str, answer: str, options: list[str] | None = None) -> None:
        """Appends an answer Claude gave, marked as such, so it is reused and you can review it."""
        entry = {"question": question.strip().rstrip("*").strip(), "answer": answer}
        if options:
            entry["options"] = options
        entry["filled"] = f"automatically by Claude on {date.today().isoformat()}; check it"
        text = yaml.safe_dump([entry], allow_unicode=True, sort_keys=False, width=120)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(text)
        self.reload()

    def unanswered(self) -> list[dict]:
        return [e for e in self.entries if e.get("question") and e.get("answer") is None]
