"""Secrets in Windows Credential Manager via ``keyring``.

Each secret is stored with service name ``investment-agent/<name>`` (shown as the
target name in Credential Manager) and a fixed username. Values are never printed
or logged.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable

import keyring
import keyring.errors

SERVICE_PREFIX = "investment-agent/"
USERNAME = "investment-agent"

# Secrets the owner provides by hand (BUILD_PLAN Part B). Role passwords and the Gmail
# token are written by setup.ps1 and `agent auth gmail`, not listed here.
OWNER_SECRETS: dict[str, str] = {
    "pg-owner": "H3  PostgreSQL 17 superuser password",
    "anthropic": "H4  Anthropic API key (this project only)",
    "fred": "H5  FRED API key",
    "finnhub": "H5  Finnhub API key",
    "roic": "H5  roic.ai API key",
    "tiingo": "H5  Tiingo API token (daily prices; replaces Finnhub candles)",
    "discord": "H7  Discord bot token",
    "snaptrade-client-id": "H8  SnapTrade client ID",
    "snaptrade-consumer-key": "H8  SnapTrade consumer key",
    "backup-key": "H10 Backup encryption passphrase",
}


class MissingSecret(RuntimeError):
    """A required secret is absent or empty. Never fall back to a default."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"Missing secret '{SERVICE_PREFIX}{name}'. "
            f"Store it with: uv run agent secrets set {name}"
        )
        self.name = name


def service_name(name: str) -> str:
    if not name or "/" in name or name.strip() != name:
        raise ValueError(f"invalid secret name: {name!r}")
    return SERVICE_PREFIX + name


def get_secret(name: str) -> str:
    try:
        value = keyring.get_password(service_name(name), USERNAME)
    except keyring.errors.KeyringError:
        # No usable credential store counts as missing: fail closed, never fall back.
        raise MissingSecret(name) from None
    if value is None or not value.strip():
        raise MissingSecret(name)
    return value


def has_secret(name: str) -> bool:
    try:
        get_secret(name)
    except MissingSecret:
        return False
    return True


def set_secret(name: str, value: str) -> None:
    value = value.strip()
    if not value:
        raise ValueError("refusing to store an empty secret")
    keyring.set_password(service_name(name), USERNAME, value)


def prompt_and_set(name: str, prompt: Callable[[str], str] = getpass.getpass) -> None:
    label = OWNER_SECRETS.get(name, name)
    set_secret(name, prompt(f"{label} (input hidden): "))


def status_lines() -> list[str]:
    lines = []
    for name, label in OWNER_SECRETS.items():
        mark = "set    " if has_secret(name) else "MISSING"
        lines.append(f"{mark}  {SERVICE_PREFIX}{name:<24} {label}")
    return lines
