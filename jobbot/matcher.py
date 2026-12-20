"""Rule-based job matching: hard filters first, then a 0-100 score."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from .config import MatchRules

TITLE_POINTS = 30
RELATED_POINTS = 15         # a nearby role (software developer, data analyst...)
SKILL_POINTS = 70
FRESHER_POINTS = 25         # a role match that is open to freshers
CORE_FRESHER_SCORE = 90     # your core role, open to freshers: apply even when the listing names no skills


@dataclass
class JobPosting:
    title: str
    company: str
    location: str = ""
    description: str = ""
    experience_text: str = ""   # e.g. "0-2 Yrs" when the site shows it separately
    seniority: str = ""         # e.g. LinkedIn's "Entry level", "Mid-Senior level"


@dataclass
class MatchResult:
    accepted: bool
    score: float
    reasons: list[str] = field(default_factory=list)
    rejected_by: str | None = None

    def summary(self) -> str:
        head = "ACCEPT" if self.accepted else f"REJECT ({self.rejected_by})"
        return f"{head} score={self.score:.0f}: " + "; ".join(self.reasons)


@lru_cache(maxsize=1024)
def _term_pattern(term: str) -> re.Pattern:
    # Whole-word match that also works for terms like "c++" or "sr."
    return re.compile(r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z0-9])")


def find_terms(text: str, terms: list[str]) -> list[str]:
    text = text.lower()
    return [t for t in terms if _term_pattern(t).search(text)]


_RANGE = re.compile(r"(\d{1,2}(?:\.\d)?)\s*(?:-|to|–)\s*(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?)", re.I)
_PLUS = re.compile(r"(\d{1,2}(?:\.\d)?)\s*\+\s*(?:years?|yrs?)", re.I)
_MIN = re.compile(r"(?:minimum|min\.?|at least|atleast)\s*(?:of\s*)?(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?)", re.I)
_PLAIN = re.compile(r"(\d{1,2}(?:\.\d)?)\s*(?:years?|yrs?)\s*(?:of\s+)?(?:\w+\s+){0,3}experience", re.I)
# "candidates with up to 3 years of experience" is a ceiling, not a requirement
_UPTO = re.compile(r"(?:up\s*to|upto|maximum(?:\s+of)?|max\.?|not more than|less than|below)\s*"
                   r"\d{1,2}(?:\.\d)?\s*\+?\s*(?:years?|yrs?)", re.I)

# Words that say a job takes freshers. In the description only the unambiguous ones count
# ("internship experience preferred" in a full-time job is not an invitation).
_FRESHER_HEAD = re.compile(r"(?<![a-z])(?:freshers?|fresh graduates?|entry[\s-]level|new grads?|trainee|"
                           r"interns?|internship|campus|graduate)(?![a-z])", re.I)
_FRESHER_TEXT = re.compile(r"(?<![a-z])(?:freshers?|fresh graduates?|entry[\s-]level|new grads?)(?![a-z])", re.I)
_NO_FRESHERS = re.compile(r"(?<![a-z])(?:no freshers?|freshers?\s+(?:need not|cannot|can't|are not|not))", re.I)
_FRESHER_SENIORITY = {"entry level", "internship"}


_TITLE_YEARS = re.compile(r"(\d{1,2}(?:\.\d)?)\s*(?:-|to|–)?\s*(?:\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b", re.I)


def required_years(job: JobPosting) -> float | None:
    """Minimum years of experience the job asks for, or None if it does not say."""
    # Years in the title ("AI Data Engineer || 7+ Yrs") always count: some sites leave the
    # experience field empty. When title and field disagree, the higher minimum wins.
    in_title = [float(m.group(1)) for m in _TITLE_YEARS.finditer(job.title) if float(m.group(1)) <= 20]
    if job.experience_text:
        m = _RANGE.search(job.experience_text) or re.search(r"(\d{1,2}(?:\.\d)?)", job.experience_text)
        if m:
            return max([float(m.group(1)), *in_title])
    if in_title:
        return max(in_title)
    text, found = _UPTO.sub(" ", job.description), []
    for pattern in (_RANGE, _PLUS, _MIN, _PLAIN):
        found += [float(m.group(1)) for m in pattern.finditer(text)]
        text = pattern.sub(" ", text)  # so "1-3 years" is not read again as "3 years"
    found = [y for y in found if y <= 20]  # "25 years of excellence" is about the company
    # The largest minimum is the real bar; "2+ years Python, 5+ years overall" means 5.
    return max(found) if found else None


def stated_fresher(job: JobPosting, seniority: bool = True) -> str | None:
    """Why the title, experience field or LinkedIn seniority says the job takes freshers, else None.
    LinkedIn tags many 3+ year jobs "Entry level", so its tag never overrides years in the description."""
    if seniority and job.seniority.strip().lower() in _FRESHER_SENIORITY:
        return f"LinkedIn level is {job.seniority}"
    if re.match(r"\s*0\s*(?:-|to|–|years?|yrs?)", job.experience_text, re.I):
        return f"experience {job.experience_text.strip()}"
    if m := _FRESHER_HEAD.search(f"{job.title} {job.experience_text}"):
        return f"title says {m.group(0).lower()}"
    return None


def fresher_reason(job: JobPosting, years: float | None) -> str | None:
    """Why the job is open to freshers, or None. Any stated minimum above 0 years means it is not."""
    if years:
        return None
    if reason := stated_fresher(job):
        return reason
    if years == 0:
        return "description asks for 0 years"
    if not _NO_FRESHERS.search(job.description) and (m := _FRESHER_TEXT.search(job.description)):
        return f"description says {m.group(0).lower()}"
    return None


def evaluate(job: JobPosting, rules: MatchRules) -> MatchResult:
    full_text = f"{job.title}\n{job.description}"

    if find_terms(job.company, rules.company_blacklist):
        return MatchResult(False, 0, [f"company {job.company} is blacklisted"], "company")
    if hit := find_terms(job.title, rules.title_exclude):
        return MatchResult(False, 0, [f"title has {hit[0]!r}"], "title")
    if job.seniority and job.seniority.lower() in {s.lower() for s in rules.exclude_seniority}:
        return MatchResult(False, 0, [f"seniority is {job.seniority}"], "seniority")
    if hit := find_terms(full_text, rules.text_exclude):
        return MatchResult(False, 0, [f"text has {hit[0]!r}"], "text")
    if job.location.strip() and rules.allowed_locations and not find_terms(job.location, rules.allowed_locations):
        return MatchResult(False, 0, [f"location {job.location!r} not allowed"], "location")
    if (hit := find_terms(job.location, rules.exclude_locations)) and not find_terms(job.location, ["india", "remote"]):
        return MatchResult(False, 0, [f"location {job.location!r} is abroad ({hit[0]})"], "location")
    years = required_years(job)
    if years and stated_fresher(job, seniority=False) and not job.experience_text \
            and not _TITLE_YEARS.search(job.title):
        # The title says fresher/intern/trainee; years found only in the description are about
        # something else ("3 years of Python preferred", a company's history).
        years = 0
    if years is not None and years > rules.max_required_years:
        return MatchResult(False, 0, [f"needs {years:g}+ years"], "experience")

    reasons = []
    core_hits = find_terms(job.title, rules.title_include)
    related_hits = [] if core_hits else find_terms(job.title, rules.title_related)
    title_score = TITLE_POINTS if core_hits else RELATED_POINTS if related_hits else 0
    if core_hits or related_hits:
        reasons.append(f"title has {(core_hits or related_hits)[0]!r}")

    matched = [s for s in rules.skills if find_terms(full_text, s.terms)]
    weight = sum(s.weight for s in matched)
    skill_score = SKILL_POINTS * min(1.0, weight / rules.full_skill_weight) if rules.full_skill_weight else 0
    reasons.append("skills: " + (", ".join(s.name for s in matched) or "none"))
    if years is not None:
        reasons.append(f"needs {years:g} yrs")

    score = title_score + skill_score
    # A role match that takes freshers is what you are looking for: it gets a bonus, and your core
    # roles get a near-top score even when the listing is too short to name any skills.
    fresher = fresher_reason(job, years) if (core_hits or related_hits) else None
    if fresher:
        reasons.append(f"fresher ({fresher})")
        score += FRESHER_POINTS
        if core_hits:
            score = max(score, CORE_FRESHER_SCORE)
    score = round(min(score, 100), 1)
    accepted = score >= rules.min_score
    return MatchResult(accepted, score, reasons, None if accepted else "score")
