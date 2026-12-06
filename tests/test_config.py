from pathlib import Path

import pytest
import yaml

from agent import config as cfg
from agent.secrets import MissingSecret

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")


def _example_dict() -> dict:
    return yaml.safe_load(EXAMPLE)


def test_example_config_validates():
    c = cfg.parse_config(EXAMPLE, "config.example.yaml")
    assert c.environment == "test"
    assert c.database.port == 5434
    assert c.active_channels == c.discord.test_channels


def test_live_environment_uses_live_channels():
    d = _example_dict()
    d["environment"] = "live"
    c = cfg.parse_config(yaml.safe_dump(d))
    assert c.active_channels == c.discord.channels


@pytest.mark.parametrize(
    "path",
    [("sec", "user_agent"), ("database", "port"), ("discord", "test_channels"), ("environment",)],
)
def test_missing_field_fails_closed(path):
    d = _example_dict()
    node = d
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    with pytest.raises(cfg.ConfigError) as exc:
        cfg.parse_config(yaml.safe_dump(d))
    assert ".".join(path) in str(exc.value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("environment",), "production"),
        (("timezone",), "UTC"),
        (("sec", "user_agent"), "no-email-here"),
        (("discord", "owner_user_id"), "not-a-snowflake"),
        (("database", "test_db"), "agent"),  # same as live_db
    ],
)
def test_invalid_values_rejected(path, value):
    d = _example_dict()
    node = d
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(yaml.safe_dump(d))


def test_unknown_field_rejected():
    d = _example_dict()
    d["database"]["password"] = "should never be in yaml"
    with pytest.raises(cfg.ConfigError) as exc:
        cfg.parse_config(yaml.safe_dump(d))
    assert "database.password" in str(exc.value)


def test_missing_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    with pytest.raises(cfg.ConfigError, match="not found"):
        cfg.load_config()


def test_load_from_agent_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(EXAMPLE, encoding="utf-8")
    assert cfg.load_config().broker.taxable_alias == "taxable"


def test_bad_yaml_fails_closed():
    with pytest.raises(cfg.ConfigError, match="YAML"):
        cfg.parse_config("a: [unclosed")


def test_missing_secret_fails_closed(monkeypatch):
    import keyring
    from keyring.backends.fail import Keyring as FailKeyring

    previous = keyring.get_keyring()
    keyring.set_keyring(FailKeyring())
    try:
        with pytest.raises(MissingSecret, match="investment-agent/anthropic"):
            cfg.AppConfig.secret("anthropic")
    finally:
        keyring.set_keyring(previous)


def test_backup_dir_expands_env(monkeypatch):
    monkeypatch.setenv("USERPROFILE", r"C:\Users\someone")
    c = cfg.parse_config(EXAMPLE)
    assert "someone" in str(c.backup_dir("local"))


@pytest.mark.local
def test_real_owner_config_validates():
    """The owner's real config.yaml validates (prints nothing from it)."""
    c = cfg.load_config()
    assert c.database.port > 0
