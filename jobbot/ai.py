"""Answers new form questions with Claude, via the Claude Code command line on this PC.

Used only when profile.yaml and answers.yaml have no answer. Claude sees your profile,
your saved answers and strict rules (only these facts, never invent skills, "not sure"
for personal facts). Its answers are saved to answers.yaml so they are reused and you
can review them. Sign-in: a long-lived token from `claude setup-token`, stored with
`python -m jobbot set-claude-token` (Windows Credential Manager).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import ANSWERS_PATH, DATA_DIR, PROFILE_PATH
from .credentials import get_claude_token

TIMEOUT_SEC = 150

RULES = """You fill in job application forms for one candidate (an AI engineer, fresher with 7 months of paid work).
Answer the question below using ONLY the candidate's facts that follow. Rules:
- Never claim a skill, tool, certificate, industry or experience that is not in the facts.
  Years for a skill or industry that is not listed are 0; "Do you have experience with X?" is "No" then.
- Be honest and modest; do not round experience up.
- If the question asks for a personal fact the facts do not contain (licence, documents, marks, family,
  health, addresses, IDs, references, availability dates not stated), answer with confident=false.
- If options are given, "answer" must be exactly one of the options, copied character for character.
- If the field takes a number, "answer" must be only a number.
- Free-text answers: 1 to 3 plain sentences in first person, no markdown.
Reply with ONLY this JSON, nothing else: {"answer": "...", "confident": true}"""


@dataclass
class AiAnswer:
    value: str
    confident: bool


def find_claude() -> Path | None:
    """The newest Claude Code executable: the desktop app's bundled copy or one on PATH."""
    on_path = shutil.which("claude")
    if on_path:
        return Path(on_path)
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Claude-Data"
    found = sorted(base.glob("*/claude-code/*/*/claude.exe"), key=lambda p: p.stat().st_mtime)
    return found[-1] if found else None


def available() -> bool:
    return find_claude() is not None and get_claude_token() is not None


def _facts() -> str:
    profile = PROFILE_PATH.read_text(encoding="utf-8")
    answers = ANSWERS_PATH.read_text(encoding="utf-8") if ANSWERS_PATH.exists() else ""
    return f"## profile.yaml\n{profile}\n\n## answers.yaml (questions already answered)\n{answers}"


def ask(question: str, options: list[str] | None = None, numeric: bool = False) -> AiAnswer | None:
    """Claude's answer, or None if Claude is not set up, fails, or is not confident."""
    exe, token = find_claude(), get_claude_token()
    if not exe or not token:
        return None
    field = (f"Options (pick exactly one): {json.dumps(options, ensure_ascii=False)}" if options
             else "The field takes a number only." if numeric else "Free-text field.")
    prompt = f"{RULES}\n\n# Candidate facts\n{_facts()}\n\n# Question\n{question}\n{field}"
    workdir = DATA_DIR / "ai"
    workdir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token}
    try:
        run = subprocess.run([str(exe), "-p", "--output-format", "json", "--max-turns", "1"],
                             input=prompt, capture_output=True, text=True, encoding="utf-8",
                             timeout=TIMEOUT_SEC, cwd=workdir, env=env)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if run.returncode != 0:
        return None
    try:
        text = json.loads(run.stdout).get("result", "")
        reply = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except (ValueError, AttributeError):
        return None
    value = str(reply.get("answer", "")).strip()
    if not value or not reply.get("confident", False):
        return None
    if options and value not in options:
        return None
    if numeric and not re.fullmatch(r"\d+(\.\d+)?", value):
        return None
    return AiAnswer(value, True)
