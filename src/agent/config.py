"""Configuration: ``%USERPROFILE%\\.investment-agent\\config.yaml`` validated with pydantic.

Fails closed: a missing file, field or secret raises a clear error and nothing falls back to
a default. Secrets never live in the YAML; they come from Credential Manager via
:mod:`agent.secrets`.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent import secrets

SNOWFLAKE = r"^\d{17,20}$"


class ConfigError(RuntimeError):
    """The config file is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DatabaseConfig(_Strict):
    host: str
    port: int = Field(ge=1, le=65535)
    owner_user: str
    live_db: str
    test_db: str

    @field_validator("live_db", "test_db")
    @classmethod
    def _distinct_name(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", v):
            raise ValueError("database names must be lowercase identifiers")
        return v


class SecConfig(_Strict):
    user_agent: str

    @field_validator("user_agent")
    @classmethod
    def _declared(cls, v: str) -> str:
        if not re.fullmatch(r".+\s+\S+@\S+\.\S+", v.strip()):
            raise ValueError("SEC requires 'Full Name email@domain' as the User-Agent")
        return v.strip()


class DiscordChannels(_Strict):
    daily_report: str = Field(pattern=SNOWFLAKE)
    chat: str = Field(pattern=SNOWFLAKE)
    proposals: str = Field(pattern=SNOWFLAKE)
    log: str = Field(pattern=SNOWFLAKE)


class DiscordConfig(_Strict):
    server_name: str
    guild_id: str = Field(pattern=SNOWFLAKE)
    owner_user_id: str = Field(pattern=SNOWFLAKE)
    channels: DiscordChannels
    test_channels: DiscordChannels


class BrokerConfig(_Strict):
    taxable_account_name: str
    taxable_alias: str


class BackupConfig(_Strict):
    local_dir: str
    offsite_dir: str


TICKER = r"^[A-Z][A-Z0-9.\-]{0,9}$"


class UniverseConfig(_Strict):
    benchmarks: list[Annotated[str, Field(pattern=TICKER)]]
    watchlist: list[Annotated[str, Field(pattern=TICKER)]]
    fred_series: list[Annotated[str, Field(pattern=r"^[A-Z0-9_]+$")]]
    history_start: dt.date
    # Discovery: top holdings of these sector ETFs (SEC N-PORT) join the candidate universe.
    discovery_etfs: list[Annotated[str, Field(pattern=TICKER)]] = Field(
        default_factory=lambda: [
            "XLK",
            "SMH",
            "XLB",
            "XLC",
            "XLE",
            "XLF",
            "XLI",
            "XLP",
            "XLRE",
            "XLU",
            "XLV",
            "XLY",
        ]
    )
    discovery_top_n: int = Field(default=10, ge=0, le=50)
    # Finnhub's crypto news feed (owner request 2026-12-12): market context and crypto-linked
    # stocks only; crypto itself is outside the investment policy.
    crypto_news: bool = False

    @property
    def tickers(self) -> list[str]:
        """Benchmarks + watchlist, de-duplicated, order preserved."""
        return list(dict.fromkeys([*self.benchmarks, *self.watchlist]))


class PolicyConfig(_Strict):
    """Investment policy limits (project plan Section 1). Values are the owner's decisions;
    tooling never changes them (monthly tuning is an owner-approved config edit)."""

    beta_cap: float = Field(gt=0)
    beta_preferred: tuple[float, float]
    vol_cap: float = Field(gt=0, lt=2)
    vol_preferred_max: float = Field(gt=0, lt=2)
    portfolio_beta_cap: float = Field(gt=0)
    single_stock_cap: float = Field(gt=0, le=1)
    tech_sector_cap: float = Field(gt=0, le=1)
    sub_industry_cap: float = Field(gt=0, le=1)
    min_position_usd: float = Field(gt=0)
    fallback_contribution_usd: float = Field(gt=0)
    picks_per_period: tuple[int, int]


class LLMConfig(_Strict):
    monthly_budget_usd: float = Field(gt=0)
    essential_jobs: list[str]


class AppConfig(_Strict):
    environment: Literal["test", "live"]
    timezone: Literal["America/New_York"]
    database: DatabaseConfig
    sec: SecConfig
    discord: DiscordConfig
    broker: BrokerConfig
    backup: BackupConfig
    universe: UniverseConfig
    policy: PolicyConfig
    llm: LLMConfig

    @field_validator("database")
    @classmethod
    def _dbs_differ(cls, v: DatabaseConfig) -> DatabaseConfig:
        if v.live_db == v.test_db:
            raise ValueError("live_db and test_db must differ")
        return v

    @cached_property
    def active_channels(self) -> DiscordChannels:
        """Test channels unless the environment is explicitly ``live``."""
        return self.discord.channels if self.environment == "live" else self.discord.test_channels

    def backup_dir(self, which: Literal["local", "offsite"]) -> Path:
        raw = self.backup.local_dir if which == "local" else self.backup.offsite_dir
        return Path(os.path.expandvars(_expand_windows_vars(raw)))

    @staticmethod
    def secret(name: str) -> str:
        """Fetch a secret; raises :class:`agent.secrets.MissingSecret` if absent."""
        return secrets.get_secret(name)


def _expand_windows_vars(text: str) -> str:
    """Expand ``%VAR%`` on every platform (``os.path.expandvars`` only does so on Windows)."""
    return re.sub(r"%([A-Za-z_][A-Za-z0-9_]*)%", lambda m: os.environ.get(m[1], m[0]), text)


def agent_home() -> Path:
    """Private data folder. ``AGENT_HOME`` overrides it (tests, CI, clean-user setup)."""
    override = os.environ.get("AGENT_HOME")
    if override:
        return Path(override)
    return Path(os.environ.get("USERPROFILE") or Path.home()) / ".investment-agent"


def config_path() -> Path:
    return agent_home() / "config.yaml"


def parse_config(text: str, source: str = "<string>") -> AppConfig:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{source}: not valid YAML ({e.__class__.__name__})") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{source}: expected a mapping at the top level")
    try:
        return AppConfig.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()
        )
        raise ConfigError(f"{source}: invalid config: {problems}") from None


def load_config(path: Path | None = None) -> AppConfig:
    path = path or config_path()
    if not path.is_file():
        raise ConfigError(
            f"Config file not found: {path}. Copy config.example.yaml there and fill it in."
        )
    return parse_config(path.read_text(encoding="utf-8"), source=str(path))
