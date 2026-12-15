import math

import pytest

from src.learning.stats import brier, effective_n, fit_platt, log_loss, reliability, wilson, wilson_rate


def test_wilson_known_value():
    # 62 of 100: the textbook Wilson 95% interval is about (0.522, 0.709).
    iv = wilson(62, 100)
    assert iv.low == pytest.approx(0.5221, abs=1e-3)
    assert iv.high == pytest.approx(0.7093, abs=1e-3)


def test_wilson_edges():
    assert wilson(0, 0).low == 0.0 and wilson(0, 0).high == 1.0
    zero = wilson(0, 10)
    assert zero.low == 0.0 and 0.2 < zero.high < 0.35
    full = wilson(10, 10)
    assert full.high == 1.0 and 0.65 < full.low < 0.8
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_wilson_narrows_with_n():
    assert (wilson(60, 100).high - wilson(60, 100).low) > (wilson(600, 1000).high - wilson(600, 1000).low)


def test_effective_n_and_wilson_at_a_fractional_n():
    assert effective_n([]) == 0.0 and effective_n([1] * 12) == 12.0 and effective_n([30]) == 1.0
    assert effective_n([20] + [1] * 20) == pytest.approx(1600 / 420)
    assert wilson_rate(0.62, 100) == wilson(62, 100)
    assert wilson_rate(0.62, 0) == wilson(0, 0)
    assert wilson_rate(0.62, 10.5).low < wilson_rate(0.62, 100).low
    with pytest.raises(ValueError):
        wilson_rate(1.2, 10)


def test_brier_and_log_loss():
    assert brier([]) is None and log_loss([]) is None
    assert brier([(1.0, 1), (0.0, 0)]) == 0.0
    assert brier([(0.5, 1), (0.5, 0)]) == pytest.approx(0.25)
    assert log_loss([(0.5, 1), (0.5, 0)]) == pytest.approx(math.log(2))
    assert math.isfinite(log_loss([(0.0, 1)]))  # clipped, never inf


def test_reliability_bins():
    pairs = [(0.05, 0), (0.15, 0), (0.95, 1), (0.92, 1), (0.91, 0), (1.0, 1)]
    bins = reliability(pairs, bins=5)
    assert len(bins) == 5
    assert bins[0].n == 2 and bins[0].observed == 0.0
    assert bins[4].n == 4 and bins[4].observed == pytest.approx(0.75)
    assert bins[2].n == 0 and bins[2].observed is None


def test_platt_learns_direction_and_is_bounded():
    scores = [0.1, 0.2, 0.3, 0.4, 0.6, 0.7, 0.8, 0.9] * 5
    ys = [0, 0, 0, 1, 0, 1, 1, 1] * 5
    cal = fit_platt(scores, ys)
    assert cal.a > 0
    assert 0 < cal(0.1) < cal(0.5) < cal(0.9) < 1


def test_platt_flattens_an_uninformative_score():
    # Parser confidence that says nothing about outcomes should calibrate to about the base rate.
    scores = [0.85, 0.9, 0.95] * 40
    ys = ([1, 0, 1, 0, 0] * 24)[:120]
    cal = fit_platt(scores, ys)
    base = sum(ys) / len(ys)
    for s in (0.85, 0.9, 0.95):
        assert cal(s) == pytest.approx(base, abs=0.08)
