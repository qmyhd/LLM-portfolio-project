"""Discrete Markov chains over small state sets: estimate, smooth, inspect, and test against baselines.

- Order 1 or 2 (an order-2 context is the tuple of the two previous states).
- Smoothing: add-alpha (Laplace when alpha = 1), or a Dirichlet prior taken from another
  chain (`prior=`, `prior_strength=`). The second is how a thin per-ticker chain borrows from
  the market-wide chain: a ticker with 12 transitions looks mostly like the market; one with
  400 looks like itself.
- Inspection (order 1): transition matrix, stationary distribution, expected dwell time,
  n-step forecast. A state left fewer than MIN_ROW_N times has a row that is mostly smoothing,
  so dwell and stationary give None there instead of a number that looks measured.
- Testing: held-out log loss and accuracy against two naive baselines, "next state follows the
  overall frequencies" and "tomorrow looks like today", plus BIC for choosing the order.

Sequences are lists of state labels in time order. A gap in time should be a state of its
own (for example "quiet" on a day with no messages) or a break into separate sequences; never
join across a hole as if it were one step.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date

State = Hashable
MIN_ROW_N = 10  # fewest steps out of a state before its row says anything


def _transitions(seq: Sequence[State], order: int) -> Iterable[tuple[tuple, State]]:
    for t in range(order, len(seq)):
        yield tuple(seq[t - order : t]), seq[t]


class MarkovChain:
    def __init__(
        self,
        states: Sequence[State],
        *,
        order: int = 1,
        alpha: float = 1.0,
        prior: MarkovChain | None = None,
        prior_strength: float = 0.0,
    ):
        if order not in (1, 2):
            raise ValueError("order must be 1 or 2")
        if len(set(states)) != len(states) or not states:
            raise ValueError("states must be a non-empty list of distinct labels")
        if alpha < 0 or prior_strength < 0:
            raise ValueError("alpha and prior_strength must be >= 0")
        if prior is not None and list(prior.states) != list(states):
            raise ValueError("prior must use the same states in the same order")
        self.states = list(states)
        self.order = order
        self.alpha = alpha
        self.prior = prior
        self.prior_strength = prior_strength
        self.counts: dict[tuple, Counter] = defaultdict(Counter)

    # ---- fitting -------------------------------------------------------------------------
    def fit(self, sequences: Iterable[Sequence[State]]) -> MarkovChain:
        known = set(self.states)
        for seq in sequences:
            for ctx, nxt in _transitions(seq, self.order):
                if nxt not in known or any(c not in known for c in ctx):
                    raise ValueError(f"unknown state in sequence: {ctx} -> {nxt}")
                self.counts[ctx][nxt] += 1
        return self

    @property
    def n_transitions(self) -> int:
        return sum(sum(c.values()) for c in self.counts.values())

    def _pseudo(self, ctx: tuple, s: State) -> float:
        if self.prior is not None and self.prior_strength > 0:
            return self.prior_strength * self.prior.prob(ctx[-self.prior.order :], s)
        return self.alpha

    def prob(self, ctx: tuple | State, s: State) -> float:
        """P(next = s | context). A bare state is accepted as an order-1 context."""
        if not isinstance(ctx, tuple):
            ctx = (ctx,)
        row = self.counts.get(ctx, Counter())
        num = row[s] + self._pseudo(ctx, s)
        den = sum(row.values()) + sum(self._pseudo(ctx, x) for x in self.states)
        if den == 0:
            return 1 / len(self.states)  # unseen context, no smoothing: uniform
        return num / den

    def row(self, ctx: tuple | State) -> list[float]:
        return [self.prob(ctx, s) for s in self.states]

    # ---- inspection (order 1) ------------------------------------------------------------
    def matrix(self) -> list[list[float]]:
        self._need_order1()
        return [self.row((s,)) for s in self.states]

    def row_counts(self, s: State) -> int:
        return sum(self.counts.get((s,), Counter()).values())

    def thin_states(self, min_row: int = MIN_ROW_N) -> list[State]:
        """States left fewer than `min_row` times in this chain's own data (a prior does not count)."""
        return [s for s in self.states if self.row_counts(s) < min_row]

    def stationary(self, *, min_row: int = MIN_ROW_N, iters: int = 10_000, tol: float = 1e-12) -> list[float] | None:
        """Long-run share of time per state (pi P = pi), by power iteration.

        None when any state is thin: every share depends on every row. min_row=0 turns that off."""
        P = self.matrix()
        if self.thin_states(min_row):
            return None
        k = len(P)
        pi = [1 / k] * k
        for _ in range(iters):
            nxt = [sum(pi[i] * P[i][j] for i in range(k)) for j in range(k)]
            if max(abs(a - b) for a, b in zip(nxt, pi, strict=False)) < tol:
                return nxt
            pi = nxt
        return pi

    def dwell(self, *, min_row: int = MIN_ROW_N) -> list[float | None]:
        """Expected consecutive steps in each state, 1 / (1 - P_ii); None for a thin state."""
        P = self.matrix()
        thin = set(self.thin_states(min_row))
        return [
            None if s in thin else math.inf if P[i][i] >= 1 else 1 / (1 - P[i][i]) for i, s in enumerate(self.states)
        ]

    def n_step(self, start: State, n: int) -> list[float]:
        """Distribution over states n steps after `start`."""
        P = self.matrix()
        k = len(P)
        v = [1.0 if s == start else 0.0 for s in self.states]
        for _ in range(n):
            v = [sum(v[i] * P[i][j] for i in range(k)) for j in range(k)]
        return v

    def _need_order1(self):
        if self.order != 1:
            raise ValueError("this needs an order-1 chain")

    # ---- testing -------------------------------------------------------------------------
    def log_loss(self, sequences: Iterable[Sequence[State]]) -> tuple[float | None, int]:
        """Mean -ln P(next | context) over held-out transitions, and how many there were."""
        total, n = 0.0, 0
        for seq in sequences:
            for ctx, nxt in _transitions(seq, self.order):
                total -= math.log(max(self.prob(ctx, nxt), 1e-12))
                n += 1
        return (total / n if n else None), n

    def accuracy(self, sequences: Iterable[Sequence[State]]) -> float | None:
        right = n = 0
        for seq in sequences:
            for ctx, nxt in _transitions(seq, self.order):
                r = self.row(ctx)
                right += self.states[max(range(len(r)), key=r.__getitem__)] == nxt
                n += 1
        return right / n if n else None

    @property
    def n_params(self) -> int:
        k = len(self.states)
        return (k**self.order) * (k - 1)

    def bic(self, sequences: Sequence[Sequence[State]]) -> float | None:
        ll, n = self.log_loss(sequences)
        if ll is None:
            return None
        return 2 * ll * n + self.n_params * math.log(n)


class FrequencyBaseline:
    """Next state drawn from overall state frequencies, ignoring the past (add-alpha smoothed)."""

    order = 1

    def __init__(self, states: Sequence[State], alpha: float = 1.0):
        self.states = list(states)
        self.alpha = alpha
        self.counts: Counter = Counter()

    def fit(self, sequences: Iterable[Sequence[State]]) -> FrequencyBaseline:
        for seq in sequences:
            self.counts.update(seq[1:])
        return self

    def prob(self, ctx, s: State) -> float:
        tot = sum(self.counts.values()) + self.alpha * len(self.states)
        return (self.counts[s] + self.alpha) / tot if tot else 1 / len(self.states)

    def row(self, ctx) -> list[float]:
        return [self.prob(ctx, s) for s in self.states]

    log_loss = MarkovChain.log_loss
    accuracy = MarkovChain.accuracy


class PersistenceBaseline:
    """ "Tomorrow looks like today": P(same) = the training share of stays; the rest split evenly."""

    order = 1

    def __init__(self, states: Sequence[State]):
        self.states = list(states)
        self.stay = 1 / len(self.states)

    def fit(self, sequences: Iterable[Sequence[State]]) -> PersistenceBaseline:
        stays = n = 0
        for seq in sequences:
            for a, b in zip(seq, seq[1:], strict=False):
                stays += a == b
                n += 1
        k = len(self.states)
        # Laplace on the stay share so it is never exactly 0 or 1.
        self.stay = (stays + 1) / (n + 2) if n else 1 / k
        return self

    def prob(self, ctx, s: State) -> float:
        last = ctx[-1] if isinstance(ctx, tuple) else ctx
        k = len(self.states)
        if k == 1:
            return 1.0
        return self.stay if s == last else (1 - self.stay) / (k - 1)

    def row(self, ctx) -> list[float]:
        return [self.prob(ctx, s) for s in self.states]

    log_loss = MarkovChain.log_loss
    accuracy = MarkovChain.accuracy


@dataclass(frozen=True)
class Comparison:
    n_test: int
    markov_log_loss: float | None
    frequency_log_loss: float | None
    persistence_log_loss: float | None
    markov_accuracy: float | None
    frequency_accuracy: float | None
    persistence_accuracy: float | None
    skill_vs_frequency: float | None  # 1 - LL_markov / LL_frequency; > 0 means the past helps
    skill_vs_persistence: float | None
    beats_both: bool


def _skill(m: float | None, b: float | None) -> float | None:
    if m is None or b is None or b == 0:
        return None
    return 1 - m / b


def compare(
    train: Sequence[Sequence[State]],
    test: Sequence[Sequence[State]],
    states: Sequence[State],
    *,
    order: int = 1,
    alpha: float = 1.0,
) -> Comparison:
    """Fit on `train`, score on `test` (both time-ordered; split by time, never shuffled)."""
    m = MarkovChain(states, order=order, alpha=alpha).fit(train)
    f = FrequencyBaseline(states, alpha=alpha).fit(train)
    p = PersistenceBaseline(states).fit(train)
    # Score all three on the same transitions: drop the first `order` steps of each test
    # sequence for the baselines too, so an order-2 chain is not judged on fewer, easier steps.
    trimmed = [seq[order - 1 :] for seq in test]
    m_ll, n = m.log_loss(test)
    f_ll, _ = f.log_loss(trimmed)
    p_ll, _ = p.log_loss(trimmed)
    s_f, s_p = _skill(m_ll, f_ll), _skill(m_ll, p_ll)
    return Comparison(
        n_test=n,
        markov_log_loss=m_ll,
        frequency_log_loss=f_ll,
        persistence_log_loss=p_ll,
        markov_accuracy=m.accuracy(test),
        frequency_accuracy=f.accuracy(trimmed),
        persistence_accuracy=p.accuracy(trimmed),
        skill_vs_frequency=s_f,
        skill_vs_persistence=s_p,
        beats_both=bool(s_f is not None and s_p is not None and s_f > 0 and s_p > 0),
    )


def split_sequence(seq: Sequence[State], frac: float = 0.7) -> tuple[list[State], list[State]]:
    """First `frac` of a time-ordered sequence for training, the rest for testing.

    The test part starts with the last training state so its first transition is scored."""
    if not 0 < frac < 1:
        raise ValueError("frac must be in (0, 1)")
    cut = max(1, int(len(seq) * frac))
    return list(seq[:cut]), list(seq[cut - 1 :])


def split_by_date(
    seqs: Iterable[Sequence[tuple[date, State]]], frac: float = 0.7
) -> tuple[list[list[State]], list[list[State]], date | None]:
    """(train, test, cut): every step before the day `cut` trains, every step from it on tests.

    One day for all sequences, chosen so about `frac` of all steps land before it. Cutting each
    sequence at its own 70% would train on one ticker's April and test on another's March, and
    tickers move together. Each test part starts with the last training state, as in
    `split_sequence`. With nothing to split, returns ([], [], None)."""
    if not 0 < frac < 1:
        raise ValueError("frac must be in (0, 1)")
    seqs = list(seqs)
    landed = sorted(d for seq in seqs for d, _ in seq[1:])
    if not landed:
        return [], [], None
    cut = landed[int(len(landed) * frac)]
    train, test = [], []
    for seq in seqs:
        k = sum(d < cut for d, _ in seq)
        states = [s for _, s in seq]
        train.append(states[:k])
        test.append(states[max(k - 1, 0) :])
    return train, test, cut
