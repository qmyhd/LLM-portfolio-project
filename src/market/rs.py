"""Relative-strength rating and rank: a percentile of weighted multi-horizon returns.

score = 0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252)   (3, 6, 9, 12 months;
r(n) = last close / the close n trading days earlier - 1, with that earlier bar found by
calendar date). Rating = 1 + round(98 * pr) where pr = (number of scores below this one +
0.5 * number equal) / number of names ranked.

THE NAMES RANKED are the symbols we store daily bars for (owner holdings, ideas and watchlist
names, plus SPY), NOT the whole US market. A name counts as half below itself, so the best of
N rates 1 + round(98 * (N - 0.5) / N): 97 in a list of 24, and 99 only from 98 names up. The
rank ("3 of 24") says the same thing without that ceiling, so the page shows both. Below
MIN_UNIVERSE names neither is given.
"""

from __future__ import annotations

import math
from datetime import date

from .indicators import period_return

WEIGHTS = ((63, 0.4), (126, 0.2), (189, 0.2), (252, 0.2))
MIN_UNIVERSE = 20


def rs_score(dates: list[date], closes: list[float]) -> float | None:
    """None unless there is a bar near every one of the four anchor dates."""
    total = 0.0
    for n, w in WEIGHTS:
        r = period_return(dates, closes, n)
        if r is None:
            return None
        total += w * r
    return total if math.isfinite(total) else None


def _ranked(score: float | None, others: list[float]) -> list[float] | None:
    """The usable scores of the other names, None when a rank would mean nothing."""
    if score is None:
        return None
    usable = [s for s in others if math.isfinite(s)]
    return usable if len(usable) + 1 >= MIN_UNIVERSE else None


def rs_rank(score: float | None, others: list[float]) -> tuple[int, int] | None:
    """(rank, names ranked), 1 = strongest. `others` excludes this symbol."""
    usable = _ranked(score, others)
    return None if usable is None else (1 + sum(1 for s in usable if s > score), len(usable) + 1)


def rs_rating(score: float | None, others: list[float]) -> int | None:
    """1..99 (see the module docstring for the ceiling). `others` excludes this symbol."""
    usable = _ranked(score, others)
    if usable is None:
        return None
    below = sum(1 for s in usable if s < score)
    equal = 1 + sum(1 for s in usable if s == score)
    return max(1, min(99, 1 + round(98 * (below + 0.5 * equal) / (len(usable) + 1))))
