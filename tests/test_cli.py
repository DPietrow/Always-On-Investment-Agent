from agent import __version__
from agent.cli import main


def test_cli_no_args_prints_help(capsys):
    assert main([]) == 0
    assert "usage: agent" in capsys.readouterr().out


def test_version_is_exposed():
    assert __version__
