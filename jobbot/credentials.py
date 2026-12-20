"""Site passwords and the Claude token, kept in Windows Credential Manager.

You type them once (`python -m jobbot set-login <site>`, `python -m jobbot set-claude-token`);
they never go into a file in this project. They show up in Windows as "jobbot-<name>"
entries under Control Panel > Credential Manager > Windows Credentials.
"""
from __future__ import annotations

import keyring

SERVICE = "jobbot-{}"


def set_login(site: str, username: str, password: str) -> None:
    keyring.set_password(SERVICE.format(site), "username", username)
    keyring.set_password(SERVICE.format(site), "password", password)


def get_login(site: str) -> tuple[str, str] | None:
    user = keyring.get_password(SERVICE.format(site), "username")
    password = keyring.get_password(SERVICE.format(site), "password")
    return (user, password) if user and password else None


def set_claude_token(token: str) -> None:
    keyring.set_password(SERVICE.format("claude"), "oauth_token", token)


def get_claude_token() -> str | None:
    return keyring.get_password(SERVICE.format("claude"), "oauth_token")
