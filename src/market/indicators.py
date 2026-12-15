"""Moving averages, ATR, ADX, ranges and volume stats. All take bars oldest-first and
return None when there is not enough history (never a partial-window number)."""

from __future__ import annotations

from bisect import bisect_left
from datetime import date, timedelta

from src.trade_story.prices import MAX_REF_GAP_DAYS

from .bars import MBar


def sma_at(closes: list[float], n: int, i: int) -> float | None:
    """SMA(n) at index i: mean of closes[i-n+1 .. i]."""
    if i < n - 1 or i >= len(closes):
        return None
    return sum(closes[i - n + 1 : i + 1]) / n


def sma_series(closes: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) < n:
        return out
    s = sum(closes[:n])
    out[n - 1] = s / n
    for i in range(n, len(closes)):
        s += closes[i] - closes[i - n]
        out[i] = s / n
    return out


def pct_above(price: float, avg: float | None) -> float | None:
    """price / avg - 1 (fraction; negative when below)."""
    if avg is None or avg == 0:
        return None
    return price / avg - 1


def true_range(bars: list[MBar]) -> list[float]:
    """TR[0] = high - low; TR[i] = max(h-l, |h - prevClose|, |l - prevClose|)."""
    out = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b.h - b.l)
        else:
            pc = bars[i - 1].c
            out.append(max(b.h - b.l, abs(b.h - pc), abs(b.l - pc)))
    return out


def wilder(values: list[float], n: int) -> list[float | None]:
    """Wilder smoothing: seed = mean of the first n values, then x = (prev*(n-1) + v) / n."""
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    x = sum(values[:n]) / n
    out[n - 1] = x
    for i in range(n, len(values)):
        x = (x * (n - 1) + values[i]) / n
        out[i] = x
    return out


def atr_series(bars: list[MBar], n: int = 14) -> list[float | None]:
    """ATR(n) = Wilder-smoothed true range. TR[0] is excluded from the seed (it has no
    previous close), so the first ATR sits at index n."""
    tr = true_range(bars)
    out: list[float | None] = [None] * len(bars)
    if len(bars) <= n:
        return out
    sm = wilder(tr[1:], n)
    for i, v in enumerate(sm):
        out[i + 1] = v
    return out


def adx_series(bars: list[MBar], n: int = 14) -> list[float | None]:
    """ADX(n), Wilder. +DM = up move if up > down and up > 0; -DM mirrored; DI = 100 *
    smoothed DM / smoothed TR; DX = 100 * |+DI - -DI| / (+DI + -DI); ADX = Wilder smoothing
    of DX (seeded with the mean of the first n DX)."""
    m = len(bars)
    out: list[float | None] = [None] * m
    if m < 2 * n + 1:
        return out
    tr = true_range(bars)[1:]
    pdm, mdm = [], []
    for i in range(1, m):
        up = bars[i].h - bars[i - 1].h
        dn = bars[i - 1].l - bars[i].l
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    s_tr, s_p, s_m = wilder(tr, n), wilder(pdm, n), wilder(mdm, n)
    dx: list[float | None] = []
    for t, p, q in zip(s_tr, s_p, s_m, strict=False):
        if t is None or t == 0:
            dx.append(None)
            continue
        pdi, mdi = 100 * p / t, 100 * q / t
        dx.append(0.0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi))
    first = next((k for k, v in enumerate(dx) if v is not None), None)
    if first is None:
        return out
    vals = [v for v in dx[first:] if v is not None]
    sm = wilder(vals, n)
    for k, v in enumerate(sm):
        out[first + k + 1] = v
    return out


def avg_range_pct(bars: list[MBar], n: int = 20) -> float | None:
    """Mean over the last n bars of (high - low) / low."""
    if len(bars) < n:
        return None
    w = bars[-n:]
    if any(b.l <= 0 for b in w):
        return None
    return sum((b.h - b.l) / b.l for b in w) / n


def range_pct(b: MBar) -> float | None:
    return (b.h - b.l) / b.l if b.l > 0 else None


def rel_volume(bars: list[MBar], n: int = 20) -> float | None:
    """Last bar's volume / mean volume of the n bars before it. None when the last volume is
    missing (0)."""
    if len(bars) < n + 1 or bars[-1].v <= 0:
        return None
    avg = sum(b.v for b in bars[-n - 1 : -1]) / n
    return bars[-1].v / avg if avg > 0 else None


def avg_volume(bars: list[MBar], n: int = 20) -> float | None:
    if len(bars) < n + 1:
        return None
    return sum(b.v for b in bars[-n - 1 : -1]) / n


def dollar_volume(bars: list[MBar], n: int = 20) -> tuple[float | None, float | None]:
    """(last close * volume, mean of close * volume over the n bars before it). The first is
    None when the last volume is missing (0)."""
    if not bars:
        return None, None
    today = bars[-1].c * bars[-1].v if bars[-1].v > 0 else None
    if len(bars) < n + 1:
        return today, None
    prev = bars[-n - 1 : -1]
    return today, sum(b.c * b.v for b in prev) / n


def close_location(bars: list[MBar], n: int = 20) -> float | None:
    """Where closes sat in each day's range over the last n bars, weighted by volume:
    sum(v * (c - l) / (h - l)) / sum(v). 0 = every close at the low, 1 = at the high. It is
    not a count of buy and sell orders. Bars with h == l count as 0.5."""
    if len(bars) < n:
        return None
    w = bars[-n:]
    tv = sum(b.v for b in w)
    if tv <= 0:
        return None
    s = 0.0
    for b in w:
        loc = 0.5 if b.h == b.l else (b.c - b.l) / (b.h - b.l)
        s += b.v * loc
    return s / tv


def high_window(bars: list[MBar], days: int = 365) -> list[MBar]:
    """Bars dated within `days` calendar days of the last bar."""
    since = bars[-1].d - timedelta(days=days)
    return [b for b in bars if b.d >= since]


def pct_from_high(bars: list[MBar]) -> tuple[float | None, str | None]:
    """(close / highest high of the past year - 1, since). `bars` must hold no hole. `since` is
    the first bar's date when the history is shorter than a year, else None. Needs 60 bars."""
    if len(bars) < 60:
        return None, None
    w = high_window(bars)
    short = (w[0].d - (bars[-1].d - timedelta(days=365))).days > MAX_REF_GAP_DAYS
    return bars[-1].c / max(b.h for b in w) - 1, w[0].d.isoformat() if short else None


def nearest_index(dates: list[date], target: date) -> int | None:
    """The bar closest to `target` (the earlier one on a tie), None when none is within
    MAX_REF_GAP_DAYS of it."""
    k = bisect_left(dates, target)
    near = [i for i in (k - 1, k) if 0 <= i < len(dates)]
    if not near:
        return None
    i = min(near, key=lambda i: abs((dates[i] - target).days))
    return i if abs((dates[i] - target).days) <= MAX_REF_GAP_DAYS else None


def anchor_index(dates: list[date], n: int) -> int | None:
    """The bar `n` trading days before the last one, found by calendar date (252 trading days =
    365 days) so that missing bars cannot move it. None when no bar is near that date."""
    if not dates:
        return None
    return nearest_index(dates, dates[-1] - timedelta(days=round(n * 365 / 252)))


def period_return(dates: list[date], closes: list[float], n: int) -> float | None:
    """Last close / close at `anchor_index(n)` - 1."""
    i = anchor_index(dates, n)
    return None if i is None or closes[i] <= 0 else closes[-1] / closes[i] - 1
