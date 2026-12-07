""" "Working on it" messages for slow chat answers (owner request 2026-12-06)."""

from agent.chat.progress import Progress, describe


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(fetch_s=None):
    said, clock = [], Clock()
    est = (lambda ticker: fetch_s) if fetch_s is not None else None
    return Progress(said.append, est, clock=clock), said, clock


def test_describe_rounds_like_a_person():
    assert describe(4) == "about 10 seconds"
    assert describe(26) == "about 30 seconds"
    assert describe(70) == "about a minute"
    assert describe(150) == "about 2 minutes"


def test_quick_answer_gets_no_acknowledgement():
    p, said, clock = make()
    clock.t = 2.5
    p.before_tools([("latest_price", {"ticker": "ACMR"})], 2.5)  # 2.5 + 0.5 + 2 x 3 = 9 s
    p.finish()
    assert said == []


def test_research_over_threshold_acknowledged_once_with_estimate():
    p, said, clock = make()
    clock.t = 6
    p.before_tools([("search_text", {}), ("query_sql", {})], 6)  # 6 + 4 + 2 x 6 = 22 s
    clock.t = 14
    p.before_tools([("search_text", {})], 4)
    assert len(said) == 1
    assert said[0].startswith("Got it.") and "about 20 seconds" in said[0]


def test_download_named_with_its_wait():
    p, said, clock = make(fetch_s=50)
    clock.t = 4
    p.before_tools([("fetch_company_documents", {"ticker": "googl"})], 4)
    assert len(said) == 1
    assert "downloading" in said[0] and "GOOGL" in said[0] and "about a minute" in said[0]


def test_download_after_acknowledgement_gets_one_update():
    p, said, clock = make(fetch_s=50)
    clock.t = 6
    p.before_tools([("search_text", {})], 6)
    clock.t = 16
    p.before_tools([("fetch_company_documents", {"ticker": "GOOGL"})], 5)
    clock.t = 70
    p.before_tools([("fetch_company_documents", {"ticker": "GOOGL"})], 5)
    assert len(said) == 2 and said[1].startswith("Downloading GOOGL")


def test_known_company_fetch_is_not_a_long_wait():
    p, said, clock = make(fetch_s=8)
    clock.t = 3
    p.before_tools([("fetch_company_documents", {"ticker": "AAPL"})], 3)  # 3 + 8 + 2 x 3 = 17
    assert len(said) == 1 and "downloading" not in said[0]


def test_fallback_when_the_estimate_was_too_low():
    p, said, clock = make()
    clock.t = 2
    p.before_tools([("query_sql", {})], 2)  # estimated 8.5 s: no acknowledgement
    clock.t = 15
    p._fallback()  # the 15 s timer
    assert len(said) == 1 and said[0].startswith("Still working")
    p._fallback()
    assert len(said) == 1


def test_nothing_after_the_answer():
    p, said, _ = make(fetch_s=60)
    p.finish()
    p._fallback()
    p.before_tools([("fetch_company_documents", {"ticker": "X"})], 3)
    assert said == []


def test_a_failing_send_never_breaks_the_answer():
    def boom(text):
        raise RuntimeError("discord down")

    p = Progress(boom, lambda t: 60, clock=Clock())
    p.before_tools([("fetch_company_documents", {"ticker": "X"})], 3)  # no exception


def test_buy_candidates_run_acknowledged_with_its_estimate():
    said, clock = [], Clock()
    p = Progress(said.append, None, lambda: 170.0, clock=clock)
    clock.t = 3
    p.before_tools([("run_buy_candidates", {})], 3)  # 3 + 170 + 1 x 3
    assert len(said) == 1 and "buy-candidates" in said[0] and "about 3 minutes" in said[0]


def test_checking_runs_left_is_instant():
    said, clock = [], Clock()
    p = Progress(said.append, None, lambda: 170.0, clock=clock)
    clock.t = 3
    p.before_tools([("run_buy_candidates", {"check_only": True})], 3)
    p.finish()
    assert said == []
