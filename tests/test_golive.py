"""Phase 8 support: pre-publication scan, Layer 1 live pass rate, sample-size exit."""

import datetime as dt
import subprocess

import psycopg
import pytest

from agent import golive
from agent.clock import at_et


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603,S607


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    return tmp_path


def _track(repo, name, text):
    p = repo / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    _git(repo, "add", name)


# built at runtime so this file itself never contains an unlisted account number or address
FAKE_ACCT = "Z" + "5" * 8
FAKE_MAIL = "real.person" + "@" + "gmail.com"


def test_scan_flags_real_data_but_not_fixtures(repo):
    _track(repo, "ok.py", "FIXTURE = 'X12345678'  # synthetic\nmail = 'a@example.com'\n")
    _track(repo, "leak.py", f"acct = '{FAKE_ACCT}'\nowner = '{FAKE_MAIL}'\nid = '4242424242'\n")
    _track(repo, "data/positions.csv", "Symbol,Quantity\n")
    findings = golive.repo_scan(repo, ["4242424242"])
    assert findings == [
        "data/positions.csv: data file tracked",
        "leak.py:1: account-number shape",
        "leak.py:2: e-mail address",
        "leak.py:3: owner identifier from config.yaml",
    ]
    assert not any("4242424242" in f or FAKE_ACCT in f for f in findings)  # never the value


def test_import_account_numbers(tmp_path):
    (tmp_path / "History_for_Account_X12345678.csv").write_text("x")
    (tmp_path / "Portfolio_Positions_Mar-13-2026.csv").write_text("x")
    assert golive.import_account_numbers(tmp_path) == ["X12345678"]


@pytest.mark.db
def test_l1_pass_rate_and_exit_status(migrated_dsn):
    now = at_et(dt.date(2026, 9, 1), 12)
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs CASCADE")
        for i in range(20):
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
                " ('report', '2026-05-01', %s, %s) RETURNING run_id",
                ("live" if i < 19 else "simulated", now),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO agent.verifier_scores (run_id, layer, check_name, passed,"
                " verifier_version, created_at) VALUES (%s, 1, 'numbers', %s, 'l1', %s)",
                (rid, i != 0, now),
            )
            for kind, ex in (("pick", 0.01), ("control", 0.02)):
                if i < 16:
                    for k in range(2):  # 32 per arm in total
                        rec = c.execute(
                            "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
                            " VALUES (%s, %s, %s, %s) RETURNING rec_id",
                            (rid, f"T{k}", kind, now),
                        ).fetchone()[0]
                        c.execute(
                            "INSERT INTO agent.outcomes (rec_id, horizon, benchmark, excess,"
                            " measured_at) VALUES (%s, '3m', 'SPY', %s, %s)",
                            (rec, ex, now),
                        )
        rate, n = golive.l1_pass_rate(c)
        assert n == 19 and rate == pytest.approx(18 / 19)  # simulated runs don't count
        st = golive.exit_status(c)
        assert (st.llm_n, st.control_n) == (32, 32) and st.sample_reached
        assert st.llm_beats_control is False  # kill criterion: simplify to rules + summaries
        c.rollback()


@pytest.mark.db
def test_on_demand_picks_are_left_out_of_the_kill_criterion(migrated_dsn):
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    now = at_et(dt.date(2026, 9, 1), 12)
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs CASCADE")
        for job in ("buy-candidates", ON_DEMAND_BUY_JOB):
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
                " (%s, '2026-05-01', 'live', %s) RETURNING run_id",
                (job, now),
            ).fetchone()[0]
            rec = c.execute(
                "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
                " VALUES (%s, 'T', 'pick', %s) RETURNING rec_id",
                (rid, now),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO agent.outcomes (rec_id, horizon, benchmark, excess, measured_at)"
                " VALUES (%s, '3m', 'SPY', 0.05, %s)",
                (rec, now),
            )
        assert golive.exit_status(c).llm_n == 1  # only the scheduled run's pick
        c.rollback()
