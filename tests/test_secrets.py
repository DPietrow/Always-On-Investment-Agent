import keyring
import pytest
from keyring.backend import KeyringBackend

from agent import secrets
from agent.cli import main


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


@pytest.fixture
def ring():
    previous = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


def test_missing_secret_fails_closed(ring):
    with pytest.raises(secrets.MissingSecret) as exc:
        secrets.get_secret("fred")
    assert "investment-agent/fred" in str(exc.value)


def test_blank_secret_counts_as_missing(ring):
    ring.store[("investment-agent/fred", secrets.USERNAME)] = "   "
    with pytest.raises(secrets.MissingSecret):
        secrets.get_secret("fred")


def test_set_and_get_round_trip(ring):
    secrets.set_secret("fred", "  fake-value-123  ")
    assert secrets.get_secret("fred") == "fake-value-123"
    assert ring.store == {("investment-agent/fred", "investment-agent"): "fake-value-123"}


def test_refuses_empty_value(ring):
    with pytest.raises(ValueError):
        secrets.set_secret("fred", "  ")


@pytest.mark.parametrize("bad", ["", "a/b", " pad"])
def test_rejects_bad_names(bad):
    with pytest.raises(ValueError):
        secrets.service_name(bad)


def test_status_never_prints_values(ring, capsys):
    secrets.set_secret("anthropic", "fake-anthropic-value")
    assert main(["secrets", "status"]) == 0
    out = capsys.readouterr().out
    assert "fake-anthropic-value" not in out
    assert "set      investment-agent/anthropic" in out
    assert "MISSING  investment-agent/fred" in out


def test_prompt_and_set_uses_prompt_function(ring):
    prompts = []
    secrets.prompt_and_set("fred", prompt=lambda p: prompts.append(p) or "fake-fred")
    assert secrets.get_secret("fred") == "fake-fred"
    assert "hidden" in prompts[0]


def test_default_prompt_is_getpass():
    import getpass
    import inspect

    default = inspect.signature(secrets.prompt_and_set).parameters["prompt"].default
    assert default is getpass.getpass


def test_cli_set_stores_without_echo(ring, monkeypatch, capsys):
    monkeypatch.setattr(
        secrets, "prompt_and_set", lambda name: secrets.set_secret(name, "fake-token")
    )
    assert main(["secrets", "set", "discord"]) == 0
    assert secrets.get_secret("discord") == "fake-token"
    assert "fake-token" not in capsys.readouterr().out


def test_cli_set_rejects_unknown_name(ring):
    assert main(["secrets", "set", "nope"]) == 2
