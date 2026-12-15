"""Offline learning report over local CSV exports. No database, no network.

Two inputs, either or both:

- calls CSV: one row per scored call, columns
  call_id, symbol, kind, dir, verdict, posted_at, result (the scorer's JSON),
  scored_through (the last price date the score used; without it the report has to guess),
  plus any setup columns to group by (channel, time_horizon, action, trend_at_post, ...).
  Export it read-only with CALLS_EXPORT_SQL (Supabase SQL editor -> Download CSV) once the
  trade-stories tables exist.
- sequences CSV: one row per step, columns key, step, state. `key` is the sequence (a
  ticker, or "market"); `step` sorts within it (an ISO date or a number; with dates
  the held-out test splits every sequence on the same day).

Output is plain text tables.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from src.learning.calls_record import Group, aggregate, badge, data_through, time_split, verdict_counts
from src.learning.dates import to_instant
from src.learning.markov import MIN_ROW_N, MarkovChain, compare, split_by_date, split_sequence

CALLS_EXPORT_SQL = """
-- Read-only. Owner's scored calls with a few setup columns.
SELECT tc.id AS call_id, tc.symbol, tc.kind, tc.dir, cs.verdict,
       dm."timestamp"::timestamptz AS posted_at, cs.result::text AS result,
       tc.source, tc.horizon AS stated_horizon, dm.channel,
       i.action, i.direction AS stance, i.time_horizon,
       LEAST((SELECT max(o.date) FROM ohlcv_daily o WHERE o.symbol = tc.symbol AND o.close IS NOT NULL),
             cs.computed_at::date) AS scored_through
FROM trade_calls tc
JOIN call_scores cs ON cs.call_id = tc.id
JOIN discord_messages dm ON dm.message_id = tc.message_id
LEFT JOIN discord_parsed_ideas i ON i.id = tc.idea_id
ORDER BY posted_at;
""".strip()


MIN_TEST_STEPS = 30  # fewest held-out steps before saying whether a chain helps


def _pct(x: float | None) -> str:
    return "  n/a" if x is None else f"{x * 100:5.1f}"


def read_csv(path: str | Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return [dict(r) for r in csv.DictReader(f)]


def calls_report(
    rows: Sequence[dict],
    by: Sequence[str] = ("kind", "horizon"),
    *,
    min_n: int = 20,
    as_of: date | None = None,
    split: date | None = None,
) -> str:
    lines = ["Verdicts by kind (every call as scored; not a hit rate, because early results land first):"]
    for kind, c in sorted(verdict_counts(rows).items()):
        lines.append(f"  {kind:<11} " + ", ".join(f"{v} {n}" for v, n in sorted(c.items())))
    parts = [("all", rows)]
    if split is not None:
        before, after = time_split(rows, split)
        parts = [(f"before {split}", before), (f"from {split}", after)]
    for title, part in parts:
        lines.append("")
        lines.append(f"Hit rate by {', '.join(by)} ({title}{', as of ' + str(as_of) if as_of else ''}):")
        lines.append(
            f"  {'group':<34} {'n':>5} {'eff n':>6} {'hit%':>6} {'95% range':>10} {'chance%':>8} {'pending':>8}  badge"
        )
        for g in aggregate(part, by, as_of=as_of, min_n=min_n):
            lines += _group_lines(g)
    lines += ["", *CALLS_LEGEND]
    if not all(r.get("scored_through") for r in rows):
        cut = as_of or data_through(rows)
        lines.append(
            f"- Some rows have no scored_through column, so prices were assumed to run to {cut or 'no known date'}. "
            "Export again with --print-export-sql to use each stock's real last price date."
        )
    return "\n".join(lines)


CALLS_LEGEND = (
    "How to read this:",
    "- n counts results whose whole window has passed, right or wrong. Pending calls are not in the rate.",
    "- eff n is how many independent results n is worth: notes on one stock in one week count about once. "
    "The range uses eff n, and a badge needs enough separate stock-weeks.",
    "- The true uncertainty is wider than the range: different stocks move with the market, and 1-month and "
    "3-month windows from neighbouring weeks overlap. Neither is corrected for.",
    "- chance% is what the same number of bullish and bearish calls would score if pinned at random on the "
    "stocks called (rise rate for bullish, fall rate for bearish). It is an estimate, it can only differ much "
    "from hit% when there are plenty of calls each way, and it is not a comparison with holding the stock.",
)


def _group_lines(g: Group) -> list[str]:
    key = " / ".join("-" if v is None else str(v) for v in g.key)
    rng = f"{g.interval.low * 100:.0f}-{g.interval.high * 100:.0f}%" if g.n else "n/a"
    lines = [
        f"  {key:<34} {g.n:>5} {g.n_eff:>6.0f} {_pct(g.rate):>6} {rng:>10} {_pct(g.chance_rate):>8} {g.pending:>8}  "
        f"{badge(g) or f'({g.why_hidden})'}"
    ]
    if g.bullish or g.bearish:
        lines.append(f"      {g.bullish} bullish, {g.bearish} bearish")
    if g.chance_note:
        lines.append(f"      no chance%: {g.chance_note}")
    left_out = [
        (g.unscored, "finished without a result (price gap or missing prices)"),
        (g.flat, "ended exactly flat, so neither right nor wrong"),
        (g.never_touched, "never reached the zone, so there is no month after it"),
    ]
    if any(n for n, _ in left_out):
        lines.append("      not in the rate: " + "; ".join(f"{n} {why}" for n, why in left_out if n))
    return lines


def load_sequences(rows: Sequence[dict]) -> dict[str, list[str]]:
    """States per key in step order: by instant when every step is a date, else by number, then text."""
    dated = _all_dated(rows)
    by_key: dict[str, list[tuple]] = defaultdict(list)
    for r in rows:
        step = r["step"]
        order = to_instant(step) if dated else (float(step) if _is_num(step) else float("inf"), step)
        by_key[r["key"]].append((order, r["state"]))
    return {k: [s for _, s in sorted(xs, key=lambda t: t[0])] for k, xs in by_key.items()}


def load_steps(rows: Sequence[dict]) -> dict[str, list[tuple[date, str]]] | None:
    """(day, state) per key in step order, or None unless every step is a date."""
    if not _all_dated(rows):
        return None
    by_key: dict[str, list[tuple]] = defaultdict(list)
    for r in rows:
        by_key[r["key"]].append((to_instant(r["step"]), r["state"]))
    return {k: [(t.date(), s) for t, s in sorted(xs, key=lambda x: x[0])] for k, xs in by_key.items()}


def _all_dated(rows: Sequence[dict]) -> bool:
    return bool(rows) and all(to_instant(r["step"]) is not None for r in rows)


def _is_num(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def markov_report(
    seqs: dict[str, list[str]],
    *,
    steps: dict[str, list[tuple[date, str]]] | None = None,
    order: int = 1,
    frac: float = 0.7,
    alpha: float = 1.0,
) -> str:
    """`steps` is the same data with its days (load_steps); with it the test split is one calendar day."""
    states = sorted({s for seq in seqs.values() for s in seq})
    if not states:
        return "No sequences."
    if steps is not None:
        train, test, cut = split_by_date(steps.values(), frac)
        split_note = f"every step before {cut} trains, the rest tests"
    else:
        pairs = [split_sequence(seq, frac) for seq in seqs.values() if len(seq) >= 3]
        train, test = [a for a, _ in pairs], [b for _, b in pairs]
        split_note = (
            f"steps are not dates, so the first {frac:.0%} of each sequence trains and the rest tests; "
            "training and test parts of different sequences may cover the same days"
        )
    pooled = MarkovChain(states, alpha=alpha).fit(seqs.values())
    lines = [f"States: {', '.join(states)}  ·  sequences {len(seqs)}  ·  transitions {pooled.n_transitions}"]
    lines.append("Transition matrix (row = today, column = next; all data, Laplace-smoothed):")
    lines.append("  " + " " * 10 + "".join(f"{s[:9]:>10}" for s in states) + f"{'n':>7}")
    thin = pooled.thin_states()
    for s, row in zip(states, pooled.matrix(), strict=False):
        label = f"{s[:9]}*" if s in thin else s[:9]
        lines.append(f"  {label:<10}" + "".join(f"{p:>10.2f}" for p in row) + f"{pooled.row_counts(s):>7}")
    if thin:
        lines.append(f"  * fewer than {MIN_ROW_N} steps out of this state: the row is mostly smoothing, not evidence")
    pi = pooled.stationary()
    if pi is None:
        lines.append(f"Long-run share:  n/a (it depends on every row, and {', '.join(thin)} cannot be measured yet)")
    else:
        lines.append("Long-run share:  " + ", ".join(f"{s} {p * 100:.0f}%" for s, p in zip(states, pi, strict=False)))
    runs = [f"{s} " + ("n/a" if d is None else f"{d:.1f}") for s, d in zip(states, pooled.dwell(), strict=False)]
    lines.append("Average run (steps): " + ", ".join(runs))
    if train and test:
        c = compare(train, test, states, order=order, alpha=alpha)
        lines.append("")
        lines.append(f"Held-out test ({split_note}; n={c.n_test}):")
        if c.n_test < MIN_TEST_STEPS:
            lines.append(f"  too few held-out steps to judge the chain (needs {MIN_TEST_STEPS})")
            return "\n".join(lines)
        lines.append(
            f"  log loss   markov {c.markov_log_loss:.3f}  frequency {c.frequency_log_loss:.3f}  "
            f"persistence {c.persistence_log_loss:.3f}"
        )
        lines.append(
            f"  accuracy   markov {_pct(c.markov_accuracy)}%  frequency {_pct(c.frequency_accuracy)}%  "
            f"persistence {_pct(c.persistence_accuracy)}%"
        )
        verdict = "beats both baselines" if c.beats_both else "does NOT beat both baselines"
        lines.append(
            f"  skill vs frequency {c.skill_vs_frequency:+.3f}, vs persistence "
            f"{c.skill_vs_persistence:+.3f}: the chain {verdict}"
        )
    return "\n".join(lines)
