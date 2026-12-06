import pytest

from agent import setup


def test_folders_created_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "home"))
    first = setup.SetupReport()
    setup.ensure_folders(first)
    assert len(first.changes) == 1 + len(setup.DATA_DIRS)
    second = setup.SetupReport()
    setup.ensure_folders(second)
    assert second.changes == []


def test_missing_config_is_created_from_example_and_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    report = setup.SetupReport()
    with pytest.raises(setup.SetupIncomplete, match="Edit"):
        setup.ensure_config(report)
    assert (tmp_path / "config.yaml").read_text() == (
        setup.REPO_ROOT / "config.example.yaml"
    ).read_text()
    # second call: config exists, nothing to do
    again = setup.SetupReport()
    setup.ensure_config(again)
    assert again.changes == []


def test_cli_reports_setup_needing_attention(tmp_path, monkeypatch, capsys):
    from agent.cli import main

    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    assert main(["setup"]) == 1
    assert "setup needs attention" in capsys.readouterr().out
