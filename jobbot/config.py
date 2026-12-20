"""Loads and validates the YAML files in config/."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel as _PydanticModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "jobbot.db"
PROFILE_PATH = CONFIG_DIR / "profile.yaml"
RULES_PATH = CONFIG_DIR / "rules.yaml"
ANSWERS_PATH = CONFIG_DIR / "answers.yaml"
TO_ANSWER_PATH = CONFIG_DIR / "tobeanswered.yaml"   # questions the bot met that have no answer yet


class BaseModel(_PydanticModel):
    # Lets you write `pincode: 600089` or `grade: 8.2` without quotes.
    model_config = ConfigDict(coerce_numbers_to_str=True)


# ---------------------------------------------------------------- profile.yaml

class Personal(BaseModel):
    first_name: str
    last_name: str
    email: str
    phone: str
    phone_country_code: str = "+91"
    current_city: str | None = None
    current_state: str | None = None
    country: str = "India"
    pincode: str | None = None
    linkedin_url: str | None = None
    github_url: str | None = None
    portfolio_url: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class Experience(BaseModel):
    total_years: float
    total_months: int
    currently_employed: bool
    current_company: str | None = None
    current_title: str | None = None
    notice_period_days: int | None = None
    notice_period_text: str | None = None


class Compensation(BaseModel):
    current_ctc_lpa: float | None = None
    expected_ctc_lpa: float | None = None


class Education(BaseModel):
    degree: str
    field: str | None = None
    institution: str
    start_year: int | None = None
    end_year: int | None = None
    grade: str | None = None


class SchoolMarks(BaseModel):
    tenth: float | None = None     # percentage
    twelfth: float | None = None


class WorkHistory(BaseModel):
    company: str
    title: str
    start: str
    end: str | None = None
    description: str = ""


class WorkAuthorization(BaseModel):
    authorized_in_india: bool = True
    requires_sponsorship: bool = False


class Preferences(BaseModel):
    willing_to_relocate: bool = True
    # "Are you willing / comfortable / okay to ...?" with no saved answer -> Yes (never for
    # facts like licences or documents, nor anything about money).
    yes_to_willingness: bool = True
    preferred_locations: list[str] = Field(default_factory=list)
    work_modes: list[str] = Field(default_factory=lambda: ["onsite", "hybrid", "remote"])


class Profile(BaseModel):
    personal: Personal
    headline: str = ""
    summary: str = ""
    resume_path: str
    experience: Experience
    compensation: Compensation = Field(default_factory=Compensation)
    education: list[Education] = Field(default_factory=list)
    school_marks: SchoolMarks = Field(default_factory=SchoolMarks)
    work_history: list[WorkHistory] = Field(default_factory=list)
    skills: dict[str, float] = Field(default_factory=dict)
    unlisted_skill_years: float | None = None
    languages: list[str] = Field(default_factory=list)
    work_authorization: WorkAuthorization = Field(default_factory=WorkAuthorization)
    preferences: Preferences = Field(default_factory=Preferences)
    extra: dict[str, str | None] = Field(default_factory=dict)

    @property
    def resume_file(self) -> Path:
        return ROOT / self.resume_path


# Fields most forms ask for. Missing ones make many applications stall.
IMPORTANT_FIELDS = {
    "personal.current_city": lambda p: p.personal.current_city,
    "personal.linkedin_url": lambda p: p.personal.linkedin_url,
    "experience.notice_period_text": lambda p: p.experience.notice_period_text,
    "compensation.current_ctc_lpa": lambda p: p.compensation.current_ctc_lpa,
    "compensation.expected_ctc_lpa": lambda p: p.compensation.expected_ctc_lpa,
}


def missing_fields(profile: Profile) -> list[str]:
    return [name for name, get in IMPORTANT_FIELDS.items() if get(profile) is None]


# ------------------------------------------------------------------ rules.yaml

ANYWHERE = {"anywhere", "india", "anywhere in india", "pan india", "all india"}


class SearchRules(BaseModel):
    keywords: list[str]
    locations: list[str] = Field(default_factory=list)
    experience_years: int = 0
    posted_within_days: int = 7

    @property
    def anywhere(self) -> bool:
        """"Anywhere" in locations: one India-wide search per keyword instead of one per city."""
        return any(loc.strip().lower() in ANYWHERE for loc in self.locations)

    @property
    def remote(self) -> bool:
        return any(loc.strip().lower() == "remote" for loc in self.locations)

    @property
    def cities(self) -> list[str]:
        """The cities to search; empty when searching anywhere."""
        return [] if self.anywhere else [loc for loc in self.locations if loc.strip().lower() != "remote"]


class SkillRule(BaseModel):
    name: str
    weight: float = 1.0
    aliases: list[str] = Field(default_factory=list)

    @property
    def terms(self) -> list[str]:
        return [self.name, *self.aliases]


class MatchRules(BaseModel):
    min_score: float = 45
    title_include: list[str] = Field(default_factory=list)
    title_related: list[str] = Field(default_factory=list)
    title_exclude: list[str] = Field(default_factory=list)
    text_exclude: list[str] = Field(default_factory=list)
    company_blacklist: list[str] = Field(default_factory=list)
    max_required_years: float = 2
    exclude_seniority: list[str] = Field(default_factory=list)
    allowed_locations: list[str] = Field(default_factory=list)
    exclude_locations: list[str] = Field(default_factory=list)
    full_skill_weight: float = 10
    skills: list[SkillRule] = Field(default_factory=list)

    def skill_aliases(self) -> dict[str, str]:
        """Alias -> skill name, e.g. "gen ai" -> "Generative AI"."""
        return {alias: s.name for s in self.skills for alias in s.aliases}


class Limits(BaseModel):
    per_site_daily: dict[str, int] = Field(default_factory=dict)
    action_delay_sec: tuple[float, float] = (1.2, 3.5)
    application_delay_sec: tuple[float, float] = (45, 120)
    challenge_timeout_sec: int = 600
    # Playwright's wait for one click, fill or text read, and for one page load (seconds).
    action_timeout_sec: int = 30
    page_load_timeout_sec: int = 60
    # A company-site job still busy after this long is hung (a page whose scripts freeze the
    # tab holds Playwright forever): its browser is closed, the job is logged and skipped.
    job_timeout_min: float = 10


class BrowserSettings(BaseModel):
    name: Literal["brave", "chrome"] = "brave"
    executable: str | None = None     # auto-detected when empty
    import_from_profile: str = "Default"   # your Brave profile folder to copy logins from


class Rules(BaseModel):
    search: SearchRules
    match: MatchRules
    limits: Limits
    browser: BrowserSettings = Field(default_factory=BrowserSettings)


def profile_dir(browser: str, site: str | None = None) -> Path:
    """The bot's own browser profile. Separate from your everyday browser profile.

    With `site`, that site's own copy (data/brave_profile_<site>), so several sites can
    run at once in separate windows; Brave cannot open one profile twice.
    """
    base = DATA_DIR / f"{browser}_profile"
    if site and (DATA_DIR / f"{browser}_profile_{site}").exists():
        return DATA_DIR / f"{browser}_profile_{site}"
    return base


# ---------------------------------------------------------------------- loaders

class _Loader(yaml.SafeLoader):
    """SafeLoader that keeps dates like 2003-06-26 as text, the way forms want them."""


_Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def read_yaml(path: Path):
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=_Loader)


def load_profile(path: Path = PROFILE_PATH) -> Profile:
    return Profile.model_validate(read_yaml(path))


def load_rules(path: Path = RULES_PATH) -> Rules:
    return Rules.model_validate(read_yaml(path))
