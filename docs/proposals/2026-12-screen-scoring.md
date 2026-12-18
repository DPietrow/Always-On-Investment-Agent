# Proposal: screen scoring v2 (DRAFT, not in effect)

Written December 18th, 2026 for the owner's review. Nothing here changes a score, a pick or a
policy limit. The rules in force are the v1 weights in `src/agent/generate/screen.py`.

## Decision asked for

1. **Shadow scoring: approved December 18th, 2026.** v2 is scored beside v1 and never used for
   picks (`src/agent/evals/shadow_scores.py`).
2. **Still open:** adopt v2 or not, once the project plan allows it. Plan 11.5 and 11.8 freeze signal
   weights until a group has 30 or more resolved picks. No live pick has resolved yet: the first
   was posted December 6th, 2026, so the earliest one-month result is January 6th, 2027.

Recommendation: no weight change before the 30-pick rule is met.

## What is wrong with v1

Measured on the live database on December 18th, 2026: 90 stocks passed the screen.

| Problem | Evidence |
|---|---|
| Theme points mostly count the word "tariff" | 51 stocks get the full theme point; 33 of them only because of tariff mentions. Tariffs can hurt a company as easily as help it. |
| A tiny analyst change earns a full point | 24 stocks earn it; for 22 of them the change is under 0.05. Apple's is 0.01. |
| Hard edges on beta and volatility | GOOGL scores 1.2 and GOOG 2.2. They are the same company, but GOOGL's beta is 1.27 and the preferred zone ends at 1.25. |
| A bad earnings miss costs nothing | 14 stocks missed by 5% or more and score the same as a stock with no surprise. |
| The insider point is never earned | 29 stocks have insider data and all 29 show net selling. |

## Proposed changes

| | v1 | v2 |
|---|---|---|
| **A. Themes** | All mentions / 5, at most 1 | Same, but leave out themes with no clear direction: `tariff-pass-through`, `consumer-trade-down`, `rate-cuts`. They still appear in reports. |
| **B. Analyst change** | 1 if above 0 | 0 below 0.02, then change / 0.10, at most 1 |
| **C. Beta and volatility** | 1 inside the preferred zone, 0 outside | 1 inside, then falling evenly to 0 at the hard cap (beta 1.25 to 1.4, volatility 35% to 45%) |
| **D. Earnings miss** | 0 | -0.5 for a miss of 5% or more |

The cutoffs (0.02, 0.10, 5%) are judgment calls, not fitted to returns. The hard caps and the
preferred zones in the policy stay as they are.

**Left alone: insider selling.** Executives often sell for planned or tax reasons, so a penalty
needs evidence first. Shadow results can show whether heavy selling matters.

## Effect on today's ranking

Same 90 stocks and inputs. Ranks come before share classes of one company are merged and before
portfolio limits are applied.

| Rules | Top 8 | Still in from v1's top 8 | AAPL | GOOG | GOOGL |
|---|---|---|---|---|---|
| v1 | AAPL, AXP, SBUX, NUE, PG, JPM, GILD, T | 8 | 1st (4.5) | 38th (2.2) | 75th (1.2) |
| A only | AAPL, AXP, NUE, JPM, MSFT, SBUX, GS, T | 6 | 1st (4.1) | 22nd (2.2) | 61st (1.2) |
| B only | AAPL, CSCO, NUE, AXP, SBUX, MO, T, PH | 5 | 1st (3.5) | 30th (2.2) | 75th (1.2) |
| C only | AAPL, MSFT, CSCO, AXP, SBUX, NUE, TTWO, PG | 5 | 1st (4.5) | 42nd (2.2) | 47th (2.05) |
| D only | AAPL, AXP, SBUX, NUE, PG, GILD, T, MSFT | 7 | 1st (4.5) | 58th (1.7) | 82nd (0.7) |
| **A to D (v2)** | MSFT, GE, CSCO, AAPL, NUE, AXP, GS, STLD | 3 | 4th (3.1) | 36th (1.7) | 42nd (1.55) |

Five of the eight names change, so this is a large change. It shows that v1's order depends
heavily on the weak points above. It does **not** show that v2 picks better stocks.

## How to judge it

- Each daily report's eligible stocks are scored under v1, v2 and A to D one at a time, from the
  same inputs. It starts with the report of December 17th, 2026: before the signals fix of
  December 16th most stocks had no signals, so earlier reports can't be compared fairly.
- The monthly scoreboard compares the top 8 of each on excess return vs SPY at 1 and 3 months.
  Intervals are computed over months, not reports: reports days apart share most of their
  return window, so counting each one would overstate the certainty.
- Adopt only the parts that hold up, as a reviewed change to `screen.py` with a new packet version.
- Keep v1 if the results can't be told apart, except where the owner prefers a rule on principle.

Risk: these problems were found by looking at one question (Apple vs Google) on one day, so the
fixes could suit that day. That is why they need shadow results first.

## Questions for the owner

1. The plan lets scoring **thresholds** change monthly, once process scores are stable, without
   the 30-pick rule. A, B's 0.02 minimum and C could be read as thresholds. This draft treats
   them all as weights, the stricter reading. Do you agree?
2. What counts as a "group" for the 30 picks: all live picks, or picks per signal?
3. Beta below 0.8 earns nothing in v1 or v2. Is that still what you want, given your preference
   for low-to-mid volatility?
