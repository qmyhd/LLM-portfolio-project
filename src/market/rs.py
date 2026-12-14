"""Relative-strength rating, 1..99, a percentile of weighted multi-horizon returns.

score = 0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252)   (3, 6, 9, 12 months of
trading days; r(n) = close / close n bars ago - 1). Rating = 1 + round(98 * pr) where
pr = (number of universe scores below this one + 0.5 * number equal) / universe size.

UNIVERSE LIMITATION: the percentile is taken across the symbols we store daily bars for
(owner holdings, ideas and watchlist names, plus SPY), NOT the whole US market, so a 99 here
means "top of the names this journal tracks". Below MIN_UNIVERSE symbols no rating is given.
"""

from __future__ import annotations

from .indicators import period_return

WEIGHTS = ((63, 0.4), (126, 0.2), (189, 0.2), (252, 0.2))
MIN_UNIVERSE = 20


def rs_score(closes: list[float]) -> float | None:
    if len(closes) < 253:
        return None
    total = 0.0
    for n, w in WEIGHTS:
        r = period_return(closes, n)
        if r is None:
            return None
        total += w * r
    return total


def rs_rating(score: float | None, universe_scores: list[float]) -> int | None:
    if score is None or len(universe_scores) < MIN_UNIVERSE:
        return None
    below = sum(1 for s in universe_scores if s < score)
    equal = sum(1 for s in universe_scores if s == score)
    pr = (below + 0.5 * equal) / len(universe_scores)
    return max(1, min(99, 1 + round(98 * pr)))
