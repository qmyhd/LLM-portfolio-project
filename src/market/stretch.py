"""Stretch: distance from a moving average in ATR multiples."""

from __future__ import annotations


def stretch(close: float, avg: float | None, atr: float | None) -> float | None:
    """(close - SMA) / ATR(14). Positive above the average."""
    if avg is None or not atr:
        return None
    return (close - avg) / atr


def stretch_label(x: float | None, scale: float = 1.0) -> str | None:
    """Buckets on |x| / scale: <1 near, <2 extended, <4 very stretched, else extreme,
    with 'above' / 'below'. scale = 1 for the 20 SMA, 2 for the 50 SMA (it sits further
    away, so the same words need twice the multiple)."""
    if x is None:
        return None
    a = abs(x) / scale
    side = "above" if x >= 0 else "below"
    if a < 1:
        return "near"
    word = "extended" if a < 2 else "very stretched" if a < 4 else "extreme"
    return f"{side} ({word})"
