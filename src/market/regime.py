"""Macro regime: a growth / inflation "quad" classifier (STUB: pure function, no fetcher wired).

Quads are defined by the DIRECTION OF CHANGE of year-over-year growth and inflation:
    growth up   + inflation down -> Q1 Goldilocks
    growth up   + inflation up   -> Q2 Reflation
    growth down + inflation up   -> Q3 Stagflation
    growth down + inflation down -> Q4 Deflation

Free data (FRED CSV, no key: https://fred.stlouisfed.org/graph/fredgraph.csv?id=<ID>):
    growth    : INDPRO (industrial production index, monthly); alternates PAYEMS (payrolls),
                RSAFS (retail sales), GDPC1 (real GDP, quarterly, slow)
    inflation : CPIAUCSL (CPI, monthly); alternates PCEPILFE (core PCE), T5YIFR / T10YIE
                (market-implied, daily)
Both are published with a lag of weeks, so the quad describes the recent past, not a nowcast.
Daily, lag-free alternatives from bars we already store: growth ~ relative trend of a cyclical
basket vs a defensive basket, inflation ~ trend of TIP vs IEF. Not implemented.

Method: yoy[t] = level[t] / level[t-12] - 1 (monthly series); the YoY series is smoothed with
a 3-month mean; direction = sign(smoothed yoy[now] - smoothed yoy[now - LOOKBACK]) with
LOOKBACK = 3 months. A change smaller than DEADBAND (0.1 percentage point) is "flat" and the
function then returns None for the quad rather than guess.
"""

from __future__ import annotations

from datetime import date

LOOKBACK = 3
DEADBAND = 0.001
QUADS = {
    (True, False): "Goldilocks",
    (True, True): "Reflation",
    (False, True): "Stagflation",
    (False, False): "Deflation",
}
FRED_SERIES = {"growth": "INDPRO", "inflation": "CPIAUCSL"}


def parse_fred_csv(text: str) -> list[tuple[date, float]]:
    """Parse a FRED fredgraph.csv body (header + 'YYYY-MM-DD,value' rows; '.' = missing)."""
    out = []
    for line in text.strip().splitlines()[1:]:
        d, _, v = line.partition(",")
        try:
            out.append((date.fromisoformat(d.strip()), float(v)))
        except ValueError:
            continue
    return out


def yoy(levels: list[float]) -> list[float | None]:
    return [None if i < 12 or levels[i - 12] == 0 else levels[i] / levels[i - 12] - 1 for i in range(len(levels))]


def _smooth(xs: list[float | None], n: int = 3) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(xs)):
        w = xs[max(0, i - n + 1) : i + 1]
        out.append(None if len(w) < n or any(x is None for x in w) else sum(w) / n)  # type: ignore[arg-type]
    return out


def direction(levels: list[float]) -> bool | None:
    """True = YoY rate accelerating, False = decelerating, None = flat or too short."""
    s = _smooth(yoy(levels))
    if len(s) <= LOOKBACK or s[-1] is None or s[-1 - LOOKBACK] is None:
        return None
    delta = s[-1] - s[-1 - LOOKBACK]
    if abs(delta) < DEADBAND:
        return None
    return delta > 0


def classify_quad(growth_levels: list[float], inflation_levels: list[float]) -> dict:
    """{quad, growthUp, inflationUp}. Inputs are monthly index levels, oldest first
    (>= 12 + 3 + 2 points each). quad is None when either direction is flat or unknown."""
    g, i = direction(growth_levels), direction(inflation_levels)
    return {"quad": None if g is None or i is None else QUADS[(g, i)], "growthUp": g, "inflationUp": i}
