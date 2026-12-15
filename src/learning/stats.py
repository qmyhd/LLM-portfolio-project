"""Small-sample statistics: Wilson intervals, Brier score, log loss, reliability bins, Platt scaling.

Everything here is pure Python (math only) so it can run anywhere the app runs.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

Z95 = 1.959963984540054
EPS = 1e-12


@dataclass(frozen=True)
class Interval:
    low: float
    high: float


def wilson(hits: int, n: int, z: float = Z95) -> Interval:
    """Wilson score interval for a proportion. n == 0 gives the uninformative (0, 1)."""
    if n < 0 or hits < 0 or hits > n:
        raise ValueError(f"bad counts: hits={hits} n={n}")
    return wilson_rate(hits / n if n else 0.0, n, z)


def wilson_rate(p: float, n: float, z: float = Z95) -> Interval:
    """Wilson interval for an observed rate worth `n` independent samples (n may be fractional)."""
    if not 0 <= p <= 1 or n < 0:
        raise ValueError(f"bad rate: p={p} n={n}")
    if n == 0:
        return Interval(0.0, 1.0)
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    low = 0.0 if p == 0 else max(0.0, centre - half)
    high = 1.0 if p == 1 else min(1.0, centre + half)
    return Interval(low, high)


def effective_n(cluster_sizes: Iterable[int]) -> float:
    """How many independent samples clustered ones are worth if each cluster moves as one.

    Kish's (sum of sizes)^2 / (sum of squared sizes). It assumes full correlation inside a
    cluster, so it errs toward too few; equal clusters give exactly the number of clusters."""
    sizes = list(cluster_sizes)
    return sum(sizes) ** 2 / sum(m * m for m in sizes) if sizes else 0.0


def brier(pairs: Iterable[tuple[float, int]]) -> float | None:
    """Mean squared error of probability p against outcome y in {0, 1}."""
    pairs = list(pairs)
    if not pairs:
        return None
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def log_loss(pairs: Iterable[tuple[float, int]]) -> float | None:
    """Mean negative log-likelihood of binary outcomes (natural log), clipped at EPS."""
    pairs = list(pairs)
    if not pairs:
        return None
    total = 0.0
    for p, y in pairs:
        p = min(max(p, EPS), 1 - EPS)
        total -= math.log(p) if y else math.log(1 - p)
    return total / len(pairs)


@dataclass(frozen=True)
class Bin:
    low: float
    high: float
    n: int
    mean_p: float | None
    observed: float | None
    interval: Interval


def reliability(pairs: Iterable[tuple[float, int]], bins: int = 5) -> list[Bin]:
    """Equal-width reliability table on [0, 1]: predicted vs observed rate per bin."""
    if bins < 1:
        raise ValueError("bins must be >= 1")
    buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
    for p, y in pairs:
        i = min(int(p * bins), bins - 1) if p >= 0 else 0
        buckets[i].append((p, y))
    out = []
    for i, b in enumerate(buckets):
        n = len(b)
        hits = sum(y for _, y in b)
        out.append(
            Bin(
                low=i / bins,
                high=(i + 1) / bins,
                n=n,
                mean_p=(sum(p for p, _ in b) / n) if n else None,
                observed=(hits / n) if n else None,
                interval=wilson(hits, n),
            )
        )
    return out


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1 / (1 + math.exp(-x))
    e = math.exp(x)
    return e / (1 + e)


@dataclass(frozen=True)
class Platt:
    """p = sigmoid(a * score + b). Fit on (score, outcome) pairs."""

    a: float
    b: float

    def __call__(self, score: float) -> float:
        return _sigmoid(self.a * score + self.b)


def fit_platt(scores: Sequence[float], ys: Sequence[int], *, iters: int = 50, ridge: float = 1e-3) -> Platt:
    """Two-parameter logistic calibration by Newton-Raphson, with a small ridge for stability.

    Uses Platt's smoothed targets ((n+ + 1)/(n+ + 2), 1/(n- + 2)) so a perfectly separable
    small sample does not run the slope to infinity."""
    if len(scores) != len(ys) or not scores:
        raise ValueError("scores and ys must be equal-length and non-empty")
    n_pos = sum(1 for y in ys if y)
    n_neg = len(ys) - n_pos
    t_pos = (n_pos + 1) / (n_pos + 2)
    t_neg = 1 / (n_neg + 2)
    ts = [t_pos if y else t_neg for y in ys]
    a, b = 0.0, math.log((n_pos + 1) / (n_neg + 1))
    for _ in range(iters):
        g_a = g_b = 0.0
        h_aa = h_ab = h_bb = 0.0
        for s, t in zip(scores, ts, strict=False):
            p = _sigmoid(a * s + b)
            d = p - t
            w = p * (1 - p)
            g_a += d * s
            g_b += d
            h_aa += w * s * s
            h_ab += w * s
            h_bb += w
        g_a += ridge * a
        h_aa += ridge
        h_bb += ridge
        det = h_aa * h_bb - h_ab * h_ab
        if abs(det) < EPS:
            break
        da = (h_bb * g_a - h_ab * g_b) / det
        db = (h_aa * g_b - h_ab * g_a) / det
        a, b = a - da, b - db
        if abs(da) < 1e-9 and abs(db) < 1e-9:
            break
    return Platt(a, b)
