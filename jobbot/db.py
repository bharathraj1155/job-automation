"""SQLite store for every job seen and what happened to it."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

from .config import DB_PATH

# Job statuses
NEW = "new"                      # found, not scored yet
SKIPPED = "skipped"              # failed the match rules
QUEUED = "queued"                # passed the match rules, waiting to apply
APPLIED = "applied"
NEEDS_ANSWERS = "needs_answers"  # a question had no answer; retried once answers.yaml is filled
MANUAL = "manual"                # company site the bot does not support; apply yourself
DUPLICATE = "duplicate"          # same company + title already applied on another site
FAILED = "failed"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY,
    site            TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    url             TEXT NOT NULL,
    apply_url       TEXT,
    title           TEXT NOT NULL,
    company         TEXT NOT NULL,
    location        TEXT,
    experience_text TEXT,
    description     TEXT,
    fingerprint     TEXT NOT NULL,
    score           REAL,
    reasons         TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
    status_detail   TEXT,
    applied_via     TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    first_seen      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    applied_at      TEXT,
    meta            TEXT,            -- site-specific JSON (apply type, skills, ...)
    UNIQUE (site, external_id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);
CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs (fingerprint);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    job_id  INTEGER REFERENCES jobs (id),
    kind    TEXT NOT NULL,
    detail  TEXT,
    at      TEXT NOT NULL
);

-- Forms a job asks you to fill (see form_requests.py); one row per form link.
CREATE TABLE IF NOT EXISTS form_requests (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER REFERENCES jobs (id),
    url         TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL,           -- job description | apply link | page after applying | job text
    context     TEXT,                    -- the words around the link
    found_at    TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'open',   -- open | filled | dismissed
    updated_at  TEXT
);
"""

_COMPANY_NOISE = re.compile(
    r"\b(private|pvt|limited|ltd|llp|inc|corp|corporation|co|india|technologies|technology|"
    r"solutions|services|software|systems)\b"
)


_TITLE_NOISE = re.compile(r"^(job opening|urgent opening|urgent hiring|we are hiring|hiring for|hiring|opening for|"
                          r"urgent requirement|requirement for|walk in|walkin)\s+")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def fingerprint(company: str, title: str) -> str:
    """Same job posted on several sites (or re-posted as "Job Opening: ...") gets the same fingerprint."""
    def clean(s: str) -> str:
        s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
        return " ".join(s.split())
    title = _TITLE_NOISE.sub("", clean(title))
    return f"{' '.join(_COMPANY_NOISE.sub(' ', clean(company)).split())}|{title.strip()}"


class Database:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Several site loops write at once: wait for locks instead of failing, and use WAL
        # so readers never block writers.
        self.conn = sqlite3.connect(path, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Brings databases created by an older version up to the current schema."""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        for name, sql_type in (("meta", "TEXT"),):
            if name not in have:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {sql_type}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def upsert_job(self, site: str, external_id: str, url: str, title: str, company: str,
                   **fields) -> tuple[int, bool]:
        """Saves a job. Returns (job id, True if it was not seen before)."""
        row = self.conn.execute(
            "SELECT id FROM jobs WHERE site = ? AND external_id = ?", (site, external_id)
        ).fetchone()
        if row:
            return row["id"], False
        now = _now()
        cols = {"site": site, "external_id": external_id, "url": url, "title": title,
                "company": company, "fingerprint": fingerprint(company, title),
                "first_seen": now, "updated_at": now, **fields}
        cur = self.conn.execute(
            f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(cols.values()),
        )
        self.conn.commit()
        return cur.lastrowid, True

    def get_job(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def applied_elsewhere(self, job_id: int) -> bool:
        """True when a job with the same company and title was already applied to."""
        return self.conn.execute(
            "SELECT 1 FROM jobs WHERE status = ? AND id != ? AND fingerprint = "
            "(SELECT fingerprint FROM jobs WHERE id = ?)",
            (APPLIED, job_id, job_id),
        ).fetchone() is not None

    def update_job(self, job_id: int, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE jobs SET {sets}, updated_at = ? WHERE id = ?",
                          (*fields.values(), _now(), job_id))
        self.conn.commit()

    def set_score(self, job_id: int, score: float, reasons: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET score = ?, reasons = ?, updated_at = ? WHERE id = ?",
            (score, reasons, _now(), job_id),
        )
        self.conn.commit()

    def set_status(self, job_id: int, status: str, detail: str | None = None,
                   applied_via: str | None = None) -> None:
        now = _now()
        self.conn.execute(
            "UPDATE jobs SET status = ?, status_detail = ?, updated_at = ?, "
            "applied_via = COALESCE(?, applied_via), "
            "applied_at = CASE WHEN ? = 'applied' THEN ? ELSE applied_at END, "
            "attempts = attempts + CASE WHEN ? IN ('applied', 'failed', 'needs_answers') THEN 1 ELSE 0 END "
            "WHERE id = ?",
            (status, detail, now, applied_via, status, now, status, job_id),
        )
        self.log_event(job_id, status, detail)

    def log_event(self, job_id: int | None, kind: str, detail: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events (job_id, kind, detail, at) VALUES (?, ?, ?, ?)",
            (job_id, kind, detail, _now()),
        )
        self.conn.commit()

    def applied_today(self, channel: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = ? AND applied_via = ? "
            "AND substr(applied_at, 1, 10) = ?",
            (APPLIED, channel, date.today().isoformat()),
        ).fetchone()[0]

    def jobs_with_status(self, *statuses: str, site: str | None = None) -> list[sqlite3.Row]:
        sql = f"SELECT * FROM jobs WHERE status IN ({', '.join('?' * len(statuses))})"
        args = list(statuses)
        if site:
            sql += " AND site = ?"
            args.append(site)
        return self.conn.execute(sql + " ORDER BY score DESC, first_seen", args).fetchall()

    def status_counts(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT site, status, COUNT(*) AS n FROM jobs GROUP BY site, status ORDER BY site, status"
        ).fetchall()
