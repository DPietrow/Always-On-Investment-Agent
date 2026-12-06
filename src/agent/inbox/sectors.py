"""SEC SIC code -> sector ETF (benchmark per pick and macro tailwinds). Semiconductors map to
SMH (the plan's example sub-industry ETF); everything else to a Select Sector SPDR."""

from __future__ import annotations

RANGES: tuple[tuple[int, int, str], ...] = (
    (3674, 3674, "SMH"),
    (2830, 2836, "XLV"),
    (2840, 2844, "XLP"),
    (3570, 3579, "XLK"),
    (3660, 3669, "XLK"),
    (3711, 3716, "XLY"),
    (3720, 3729, "XLI"),
    (3760, 3769, "XLI"),
    (3840, 3851, "XLV"),
    (5411, 5411, "XLP"),
    (5912, 5912, "XLP"),
    (6500, 6599, "XLRE"),
    (6798, 6798, "XLRE"),
    (7011, 7011, "XLY"),
    (7370, 7379, "XLK"),
    (7800, 7899, "XLC"),
    (7900, 7999, "XLY"),
    (1000, 1099, "XLB"),
    (1300, 1399, "XLE"),
    (1400, 1499, "XLB"),
    (1500, 1799, "XLI"),
    (2000, 2199, "XLP"),
    (2200, 2399, "XLY"),
    (2400, 2499, "XLB"),
    (2500, 2599, "XLY"),
    (2600, 2699, "XLB"),
    (2700, 2799, "XLC"),
    (2800, 2899, "XLB"),
    (2900, 2999, "XLE"),
    (3000, 3399, "XLB"),
    (3400, 3499, "XLI"),
    (3500, 3599, "XLI"),
    (3600, 3699, "XLK"),
    (3700, 3799, "XLI"),
    (3800, 3899, "XLK"),
    (3900, 3999, "XLY"),
    (4000, 4799, "XLI"),
    (4800, 4899, "XLC"),
    (4900, 4999, "XLU"),
    (5000, 5199, "XLI"),
    (5200, 5999, "XLY"),
    (6000, 6799, "XLF"),
    (7000, 7999, "XLI"),
    (8000, 8099, "XLV"),
    (8700, 8799, "XLI"),
)


def sector_etf(sic: int | None) -> str | None:
    if sic is None:
        return None
    for lo, hi, etf in RANGES:  # specific ranges are listed first
        if lo <= sic <= hi:
            return etf
    return None


TECH_ETFS = {"XLK", "SMH"}  # the policy's "technology sector" cap counts both
