"""Pattern tags: TheStrat bar types, full-timeframe continuity, three-line strike."""

from __future__ import annotations

from .bars import MBar, monthly, weekly


def strat_type(prev: MBar, cur: MBar) -> str:
    """Bar type of `cur` against `prev`:
    '3'  outside: high > prev high AND low < prev low
    '2U' high > prev high, low >= prev low
    '2D' low < prev low, high <= prev high
    '1'  inside: high <= prev high AND low >= prev low (equal extremes count as inside)."""
    up = cur.h > prev.h
    dn = cur.l < prev.l
    if up and dn:
        return "3"
    if up:
        return "2U"
    if dn:
        return "2D"
    return "1"


def strat_sequence(bars: list[MBar], k: int = 3) -> list[str]:
    """Bar types of the last k bars (needs k+1 bars)."""
    if len(bars) < k + 1:
        return []
    return [strat_type(bars[j - 1], bars[j]) for j in range(len(bars) - k, len(bars))]


def candle_up(b: MBar) -> bool | None:
    """True green (close > open), False red (close < open), None doji."""
    if b.c > b.o:
        return True
    if b.c < b.o:
        return False
    return None


def strat_tags(daily: list[MBar]) -> dict:
    """Per timeframe (D, W, M): current bar type, last-3 sequence, candle colour of the
    current (possibly unfinished) bar. FTFC = 'bullish' if the D, W and M current candles are
    all green, 'bearish' if all red, else None. (TheStrat also uses Q and Y; we keep D/W/M.)
    The first week and month are dropped: the stored history may start inside them."""
    tfs = {"D": daily, "W": weekly(daily)[1:], "M": monthly(daily)[1:]}
    out: dict = {"timeframes": [], "ftfc": None}
    colours = []
    for k, bars in tfs.items():
        if len(bars) < 2:
            colours.append(None)
            continue
        c = candle_up(bars[-1])
        colours.append(c)
        out["timeframes"].append({
            "tf": k,
            "type": strat_type(bars[-2], bars[-1]),
            "sequence": strat_sequence(bars),
            "color": None if c is None else ("green" if c else "red"),
        })
    if all(c is True for c in colours):
        out["ftfc"] = "bullish"
    elif all(c is False for c in colours):
        out["ftfc"] = "bearish"
    return out


def three_line_strike_at(bars: list[MBar], i: int) -> str | None:
    """'bullish' / 'bearish' / None for the 4-bar pattern ending at index i.
    Bullish (three rising closes then a down bar that swallows them): bars i-3..i-1 are green
    with strictly rising closes; bar i is red with open >= close[i-1] and close <= open[i-3].
    Bearish is the mirror. (The reference chart labels the bullish form as a reversal warning.)"""
    if i < 3:
        return None
    a, b, c, d = bars[i - 3], bars[i - 2], bars[i - 1], bars[i]
    if all(x.c > x.o for x in (a, b, c)) and a.c < b.c < c.c and d.c < d.o:
        if d.o >= c.c and d.c <= a.o:
            return "bullish"
    if all(x.c < x.o for x in (a, b, c)) and a.c > b.c > c.c and d.c > d.o:
        if d.o <= c.c and d.c >= a.o:
            return "bearish"
    return None


def three_line_strike(bars: list[MBar], lookback: int = 5) -> dict | None:
    """Most recent strike within the last `lookback` bars: {kind, barsAgo, date}."""
    for ago in range(min(lookback, len(bars))):
        i = len(bars) - 1 - ago
        kind = three_line_strike_at(bars, i)
        if kind:
            return {"kind": kind, "barsAgo": ago, "date": bars[i].d.isoformat()}
    return None
