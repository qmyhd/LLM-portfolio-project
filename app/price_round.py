"""Rounding for per-share prices.

A flat round(x, 2) turns a sub-cent holding (SHIB at 0.00000891) into 0.0. A price of $1 or
more keeps today's 2 decimals; below $1 it keeps `sig` significant digits, so a nonzero
price never becomes 0. Dollar totals and percentages keep their own rounding.
Round only what is sent: derive day change, P/L and totals from the unrounded price.
"""

import math
from typing import Any


def round_price(x: Any, places: int = 2, sig: int = 4) -> float | None:
    """Per-share price rounded for the wire; None for None, NaN, infinity or non-numbers."""
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    if f == 0.0 or abs(f) >= 1:
        return round(f, places)
    return float(f"{f:.{sig}g}")
