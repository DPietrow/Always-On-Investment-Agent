"""Portfolio integration (Phase 6): broker sync, CSV import, reconciliation, adoption.

Only the taxable account is ever stored, by alias. Account numbers, institution ids and free-text
descriptions (which can embed account references) are dropped at parse time.
"""

import re

CASH_TICKER = "$CASH"
# Anything that looks like an account number: 6+ digits, optionally a letter prefix, or the
# dashed brokerage form (123-456789-1).
ACCOUNT_LIKE = re.compile(r"\b[A-Z]?\d{6,}\b|\b\d{3}-\d{6}-\d\b")


def scrub(text: str | None) -> str | None:
    return None if text is None else ACCOUNT_LIKE.sub("<acct>", text)
