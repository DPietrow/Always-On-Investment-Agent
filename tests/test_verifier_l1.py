"""P3.3: Layer 1 catches 100% of 50+ seeded errors and fails none of 20+ clean reports."""

import collections

import pytest

from agent.evals import seeded
from agent.evals.verifier_l1 import feedback, passed, verify_l1

CLEAN, CORRUPTED = seeded.corpus(20)


def test_corpus_sizes():
    assert len(CLEAN) >= 20 and len(CORRUPTED) >= 50


@pytest.mark.parametrize("i", range(len(CLEAN)))
def test_no_false_failures_on_clean_reports(i):
    packet, report = CLEAN[i]
    results = verify_l1(report, packet)
    assert passed(results), feedback(results)


def test_every_seeded_error_is_caught():
    missed = collections.Counter()
    for kind, packet, report in CORRUPTED:
        if passed(verify_l1(report, packet)):
            missed[kind] += 1
    assert not missed, f"missed: {dict(missed)}"


@pytest.mark.parametrize(
    ("kind", "check"),
    [
        ("number_swap", "numbers"),
        ("foreign_citation", "citations"),
        ("fake_ticker", "tickers"),
        ("constraint_violation", "constraints"),
        ("missing_risk", "picks"),
        ("single_source", "picks"),
        ("news_unknown_ticker", "tickers"),
    ],
)
def test_each_error_fails_the_right_check(kind, check):
    _, packet, report = next(c for c in CORRUPTED if c[0] == kind)
    failed = {r.name for r in verify_l1(report, packet) if not r.passed}
    assert check in failed


def test_invented_open_questions_fail_format():
    packet, report = CLEAN[0]
    bad = report.model_copy(
        update={
            "open_questions": [
                {"question": "Should we follow the newsletter?", "answer": "No.", "cites": []}
            ]
        }
    )
    bad = type(report).model_validate(bad.model_dump())
    failed = {r.name for r in verify_l1(bad, packet) if not r.passed}
    assert failed == {"format"}


def test_feedback_lists_only_failures():
    _, packet, report = next(c for c in CORRUPTED if c[0] == "foreign_citation")
    text = feedback(verify_l1(report, packet))
    assert text.startswith("- citations:") and "numbers" not in text


def test_scaled_figures_and_period_labels():
    from agent.evals.verifier_l1 import _numbers

    assert _numbers("insider net selling of -$89 million and 91.1M shares") == [89e6, 91.1e6]
    assert _numbers("its 60-day return was 11.4% over the 2-year window") == [11.4]
    assert _numbers("revenue of $2.5 billion, up 7%") == [2.5e9, 7.0]


def test_l1_v3_number_forms():
    import pytest as _pt

    from agent.evals.verifier_l1 import _numbers

    assert _numbers("revenue of US$478.8b and net income of $132.2B") == _pt.approx(
        [478.8e9, 132.2e9]
    )
    assert _numbers("up 14.5% over 60 days and 7.67% over the past 20 trading days") == [
        14.5,
        7.67,
    ]
    assert _numbers("the 5m chart") == []  # lowercase m without a currency sign: not money


def test_scale_words_in_any_case_and_trillions():
    """Run 14 (2026-12-12): "$561 billion backlog" failed although a packet headline read
    "$561 Billion Backlog"; the capitalised word wasn't read as a scale."""
    from agent.evals.verifier_l1 import _matches, _numbers

    headline = _numbers("Alphabet Stocks Fall 3.74% With a $561 Billion Backlog")
    assert _matches(_numbers("there is a $561 billion backlog")[0], headline)
    assert _numbers("a $0.5 trillion run rate and $2 Trillion") == [0.5e12, 2e12]
    assert _numbers("$3.2 BILLION and 40 Million shares") == [3.2e9, 40e6]
    assert _numbers("the 5m chart") == []  # unchanged: bare lowercase m isn't money


def test_filing_table_units_scale_the_numbers_after_them():
    """Dec 8 live report: "Cloud operating income rose to $11.1B from $3.6B" came from a 10-Q
    table "(in millions)" listing 3,594 and 11,121; the unit note was ignored, so a correct
    report failed. Numbers before a unit note, and invented figures, still don't match."""
    from agent.evals.verifier_l1 import _matches, _table_numbers

    text = (
        "Revenue grew 25%. The following table presents segment operating income (loss) "
        "(in millions): Google Cloud 3,594 11,121 8,597 26,533 Other Bets (1,426) (2,047)"
    )
    allowed = _table_numbers(text)
    assert _matches(11.1e9, allowed) and _matches(3.6e9, allowed) and _matches(26.5e9, allowed)
    assert not _matches(25e6, allowed)  # "25%" sits before the note: not a table figure
    assert not _matches(12.4e9, allowed)  # an invented figure still fails
    two = "Shares (in thousands): 2,500 Revenue (in billions): 3.2"
    assert _table_numbers(two) == [2.5e6, 3.2e9]  # each note scales only up to the next one


def test_pick_shortfall_numbers_are_checked():
    """The no-picks reason (2026-12-08) is prose like any other: its numbers must be in the
    packet."""
    packet, report = CLEAN[0]
    bad = report.model_copy(update={"pick_shortfall": "MSFT fell 37.25% this month."})
    failed = {r.name for r in verify_l1(bad, packet) if not r.passed}
    assert "numbers" in failed
    ok = report.model_copy(update={"pick_shortfall": "The evidence is mixed."})
    assert passed(verify_l1(ok, packet))


@pytest.mark.parametrize(
    "field", ["why_now", "management", "bear_case", "change_view", "not_picked"]
)
def test_buy_run_deep_dive_numbers_are_checked(field):
    """The buy-candidates deep-dive fields (2026-12-12) are prose like the thesis."""
    packet, report = next((p, r) for p, r in CLEAN if r.items)
    item = report.items[0]
    bad_item = item.model_copy(update={field: "Guidance implies 37.25% growth."})
    bad = report.model_copy(update={"items": [bad_item, *report.items[1:]]})
    assert "numbers" in {r.name for r in verify_l1(bad, packet) if not r.passed}
    ok_item = item.model_copy(update={field: "Management sounded confident."})
    assert passed(
        verify_l1(report.model_copy(update={"items": [ok_item, *report.items[1:]]}), packet)
    )


def test_a_named_stock_that_failed_the_screen_is_never_a_pick():
    """Single-stock run (owner request 2026-12-16): the stock is a candidate even when it
    fails a cap, so Layer 1 must reject it as a pick."""
    from agent.generate.packet import Packet, packet_hash
    from agent.generate.report import Report

    ex = [
        {"cite": "c1", "cluster_id": 1, "text": "a", "header": "h", "available_at": "2026-03-01"},
        {"cite": "c2", "cluster_id": 2, "text": "b", "header": "h", "available_at": "2026-03-01"},
    ]
    body = {
        "candidates": [{"ticker": "NVX", "excerpts": ex, "metrics": {}, "screen_passed": False}],
        "policy": {},
    }
    item = {
        "ticker": "NVX",
        "kind": "pick",
        "thesis": "t",
        "main_risk": "Customers may cut spending.",
        "confidence": "medium",
        "cites": ["c1", "c2"],
    }
    from agent.evals.verifier_l1 import check_picks

    report = Report.model_validate({"items": [item]})
    chk = check_picks(report, Packet(body, packet_hash(body)))
    assert not chk.passed and "failed the screen" in chk.evidence
    body["candidates"][0]["screen_passed"] = True
    assert check_picks(report, Packet(body, packet_hash(body))).passed
