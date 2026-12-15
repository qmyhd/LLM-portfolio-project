import math
import random
from datetime import date, timedelta

import pytest

from src.learning.markov import (
    FrequencyBaseline,
    MarkovChain,
    PersistenceBaseline,
    compare,
    split_by_date,
    split_sequence,
)

S = ["bear", "neutral", "bull"]


def _sample(P, n, start=0, seed=7):
    rng = random.Random(seed)
    x, out = start, [S[start]]
    for _ in range(n - 1):
        r, acc = rng.random(), 0.0
        for j, p in enumerate(P[x]):
            acc += p
            if r < acc:
                x = j
                break
        out.append(S[x])
    return out


STICKY = [[0.8, 0.15, 0.05], [0.1, 0.8, 0.1], [0.05, 0.15, 0.8]]


def test_counts_and_laplace_rows_sum_to_one():
    m = MarkovChain(S, alpha=1).fit([["bull", "bull", "bear"]])
    assert m.counts[("bull",)] == {"bull": 1, "bear": 1}
    # (1 + 1) / (2 + 3)
    assert m.prob("bull", "bull") == pytest.approx(2 / 5)
    assert m.prob("bull", "neutral") == pytest.approx(1 / 5)
    for row in m.matrix():
        assert sum(row) == pytest.approx(1.0)
    # An unseen row is uniform under Laplace, never zero.
    assert m.row("neutral") == pytest.approx([1 / 3] * 3)


def test_alpha_zero_unseen_row_is_uniform_not_nan():
    m = MarkovChain(S, alpha=0).fit([["bull", "bear"]])
    assert m.prob("bull", "bear") == 1.0
    assert m.row("neutral") == pytest.approx([1 / 3] * 3)


def test_unknown_state_rejected():
    with pytest.raises(ValueError):
        MarkovChain(S).fit([["bull", "moon"]])


def test_recovers_sticky_matrix_and_stationary():
    seq = _sample(STICKY, 20_000)
    m = MarkovChain(S, alpha=1).fit([seq])
    for i in range(3):
        for j in range(3):
            assert m.matrix()[i][j] == pytest.approx(STICKY[i][j], abs=0.02)
    pi = m.stationary()
    assert sum(pi) == pytest.approx(1.0)
    # pi P = pi
    P = m.matrix()
    for j in range(3):
        assert sum(pi[i] * P[i][j] for i in range(3)) == pytest.approx(pi[j], abs=1e-9)
    assert m.dwell()[0] == pytest.approx(5.0, abs=0.6)  # 1 / (1 - 0.8)


def test_n_step_converges_to_stationary():
    m = MarkovChain(S).fit([_sample(STICKY, 5000)])
    assert m.n_step("bull", 0) == [0.0, 0.0, 1.0]
    far = m.n_step("bull", 200)
    assert far == pytest.approx(m.stationary(), abs=1e-6)


def test_sticky_chain_beats_both_baselines_out_of_sample():
    seq = _sample(STICKY, 3000)
    train, test = split_sequence(seq, 0.7)
    c = compare([train], [test], S)
    assert c.n_test == len(test) - 1
    assert c.beats_both
    assert c.markov_log_loss < c.frequency_log_loss
    assert c.skill_vs_frequency > 0.2


def test_memoryless_data_gives_no_skill_vs_frequency():
    iid = [[0.2, 0.3, 0.5]] * 3
    seq = _sample(iid, 4000, seed=11)
    train, test = split_sequence(seq, 0.7)
    c = compare([train], [test], S)
    assert abs(c.skill_vs_frequency) < 0.01
    assert not c.beats_both


def test_order2_bic_prefers_order1_on_order1_data():
    seq = _sample(STICKY, 4000)
    m1 = MarkovChain(S, order=1).fit([seq])
    m2 = MarkovChain(S, order=2).fit([seq])
    assert m2.n_params == 18 and m1.n_params == 6
    assert m1.bic([seq]) < m2.bic([seq])


def test_order2_captures_two_step_pattern():
    seq = ["bear", "bear", "bull"] * 400  # after two bears always a bull
    train, test = split_sequence(seq, 0.7)
    c2 = compare([train], [test], S, order=2)
    c1 = compare([train], [test], S, order=1)
    assert c2.markov_log_loss < c1.markov_log_loss
    m2 = MarkovChain(S, order=2).fit([train])
    assert m2.prob(("bear", "bear"), "bull") > 0.95


def test_prior_shrinks_thin_ticker_toward_market():
    market = MarkovChain(S).fit([_sample(STICKY, 5000)])
    thin = [["bull", "bear"]]  # one transition
    pooled = MarkovChain(S, prior=market, prior_strength=10).fit(thin)
    plain = MarkovChain(S, alpha=1).fit(thin)
    # The thin ticker's single bull->bear move barely moves the pooled row off the market's.
    assert pooled.prob("bull", "bull") > 0.6
    assert plain.prob("bull", "bull") == pytest.approx(0.25)
    # With lots of its own data the ticker wins over the prior.
    own = MarkovChain(S, prior=market, prior_strength=10).fit([["bull", "bear"] * 500])
    assert own.prob("bull", "bear") > 0.95


def test_prior_must_share_states():
    other = MarkovChain(["a", "b"])
    with pytest.raises(ValueError):
        MarkovChain(S, prior=other, prior_strength=1)


def test_baselines_are_proper_distributions():
    seq = _sample(STICKY, 500)
    f = FrequencyBaseline(S).fit([seq])
    p = PersistenceBaseline(S).fit([seq])
    assert sum(f.row(("bull",))) == pytest.approx(1)
    assert sum(p.row(("bull",))) == pytest.approx(1)
    assert p.stay == pytest.approx(0.8, abs=0.06)
    ll, n = p.log_loss([seq])
    assert n == len(seq) - 1 and math.isfinite(ll)


def test_split_sequence_shares_boundary_state():
    tr, te = split_sequence(list("abcdefghij"), 0.7)
    assert tr == list("abcdefg") and te == list("ghij")
    with pytest.raises(ValueError):
        split_sequence([1, 2, 3], 1.0)


def test_thin_rows_give_no_dwell_and_no_stationary_share():
    # "bull" is left only once and "neutral" never seen: both used to print as real numbers.
    m = MarkovChain(S).fit([["bear"] * 30 + ["bull", "bear"]])
    assert m.thin_states() == ["neutral", "bull"]
    dwell = m.dwell()
    assert dwell[0] is not None and dwell[1] is None and dwell[2] is None
    assert m.stationary() is None  # every share depends on every row
    # Asking for the smoothed numbers anyway still works.
    assert m.dwell(min_row=0)[1] == pytest.approx(1.5)
    assert sum(m.stationary(min_row=0)) == pytest.approx(1.0)


def test_thin_row_limit_is_ten():
    nine = MarkovChain(["a", "b"]).fit([["a", "b"] * 9 + ["a"]])
    ten = MarkovChain(["a", "b"]).fit([["a", "b"] * 10 + ["a"]])
    assert nine.thin_states() == ["a", "b"] and nine.stationary() is None
    assert ten.thin_states() == [] and ten.stationary() is not None


def test_split_by_date_uses_one_calendar_day_for_every_sequence():
    d0 = date(2025, 1, 1)
    early = [(d0 + timedelta(days=i), "bull") for i in range(100)]  # days 0-99
    late = [(d0 + timedelta(days=80 + i), "bear") for i in range(100)]  # days 80-179
    # By position, `late` trains through day 149 while `early` is tested from day 70.
    assert late[69][0] > early[70][0]
    train, test, cut = split_by_date([early, late], 0.7)
    assert cut == d0 + timedelta(days=120)  # 138 of the 198 steps land before this day
    assert [len(x) for x in train] == [100, 40]
    assert [len(x) for x in test] == [1, 61]  # each test part starts with the last training state


def test_split_by_date_keeps_one_day_on_one_side():
    d0 = date(2025, 1, 1)
    seqs = [[(d0, "a"), (d0 + timedelta(days=1), "b"), (d0 + timedelta(days=2), "a")] for _ in range(5)]
    train, test, cut = split_by_date(seqs, 0.5)
    assert cut == d0 + timedelta(days=2)
    assert all(tr == ["a", "b"] and te == ["b", "a"] for tr, te in zip(train, test, strict=True))


def test_split_by_date_handles_nothing_to_split():
    assert split_by_date([[(date(2025, 1, 1), "a")]], 0.7) == ([], [], None)
    with pytest.raises(ValueError):
        split_by_date([], 1.0)
