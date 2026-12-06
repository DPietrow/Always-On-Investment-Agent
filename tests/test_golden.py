"""H12 golden sets: scoring the owner's tagging labels."""

import pytest


@pytest.mark.db
def test_rescore_applies_owner_rulings_and_keeps_original(migrated_dsn, tmp_path):
    import csv
    import datetime as dt

    import psycopg

    from agent.evals.golden import tagging_rescore

    now = dt.datetime.now(dt.UTC)
    with psycopg.connect(migrated_dsn) as c:
        docs = [
            c.execute(
                "INSERT INTO text.documents (source, doc_type, available_at, known_at, title,"
                " trust_tier) VALUES ('t', 'news', %s, %s, %s, 2) RETURNING doc_id",
                (now, now, f"doc {i}"),
            ).fetchone()[0]
            for i in range(3)
        ]
        for d, rel in zip(docs, (1.0, 1.0, 0.6), strict=True):
            c.execute(
                "INSERT INTO text.doc_tickers (doc_id, ticker, relevance) VALUES (%s, 'AAPL', %s)",
                (d, rel),
            )
        sheet = tmp_path / "tagging_sample.csv"
        with sheet.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["doc_id", "ticker", "correct (y/n)", "adjudicated (y/n)"])
            w.writerow([docs[0], "AAPL", "y", ""])
            w.writerow([docs[1], "AAPL", "n", "y"])  # owner conceded to the tagger
            w.writerow([docs[2], "AAPL", "y", ""])  # demoted to a mention: a lost correct tag
        s = tagging_rescore(c, sheet)
        c.rollback()
    assert s["kept"] == 2 and s["lost_correct"] == 1 and s["adjudicated"] == 1
    assert s["precision"] == 1.0 and s["precision_original"] == 0.5
