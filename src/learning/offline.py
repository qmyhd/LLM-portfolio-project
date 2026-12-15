"""Offline learning report over local CSV exports. No database, no network.

Two inputs, either or both:

- calls CSV: one row per scored call, columns
  call_id, symbol, kind, dir, verdict, posted_at, result (the scorer's JSON),
  scored_through (the last price date the score used; without it the report has to guess),
  plus any setup columns to group by (channel, time_horizon, action, trend_at_post, ...).
  Export it read-only with CALLS_EXPORT_SQL (Supabase SQL editor -> Download CSV) once the
  trade-stories tables exist.
- sequences CSV: one row per step, columns key, step, state. `key` is the sequence (a
  ticker, or "market"); `step` sorts within it (an ISO date or a number).

Output is plain text tables.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from src.learning.calls_record import aggregate, badge, time_split, verdict_counts
from src.learning.markov import MarkovChain, compare, split_sequence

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
    lines = ["Verdicts by kind (nothing dropped):"]
    for kind, c in sorted(verdict_counts(rows).items()):
        lines.append(f"  {kind:<11} " + ", ".join(f"{v} {n}" for v, n in sorted(c.items())))
    parts = [("all", rows)]
    if split is not None:
        before, after = time_split(rows, split)
        parts = [(f"before {split}", before), (f"from {split}", after)]
    for title, part in parts:
        lines.append("")
        lines.append(f"Hit rate by {', '.join(by)} ({title}{', as of ' + str(as_of) if as_of else ''}):")
        lines.append(f"  {'group':<34} {'n':>5} {'hit%':>6} {'95% range':>13} {'always-long%':>13}  badge")
        for g in aggregate(part, by, as_of=as_of, min_n=min_n):
            key = " / ".join("-" if v is None else str(v) for v in g.key)
            rng = f"{g.interval.low * 100:4.0f}-{g.interval.high * 100:3.0f}%"
            lines.append(
                f"  {key:<34} {g.n:>5} {_pct(g.rate):>6} {rng:>13} {_pct(g.always_long_rate):>13}  "
                f"{badge(g) or '(too few to show)'}"
            )
    return "\n".join(lines)


def load_sequences(rows: Sequence[dict]) -> dict[str, list[str]]:
    by_key: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in rows:
        by_key[r["key"]].append((r["step"], r["state"]))
    out = {}
    for k, xs in by_key.items():
        xs.sort(key=lambda t: (float(t[0]) if _is_num(t[0]) else float("inf"), t[0]))
        out[k] = [s for _, s in xs]
    return out


def _is_num(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def markov_report(seqs: dict[str, list[str]], *, order: int = 1, frac: float = 0.7, alpha: float = 1.0) -> str:
    states = sorted({s for seq in seqs.values() for s in seq})
    if not states:
        return "No sequences."
    train, test = [], []
    for seq in seqs.values():
        if len(seq) < 3:
            continue
        a, b = split_sequence(seq, frac)
        train.append(a)
        test.append(b)
    pooled = MarkovChain(states, alpha=alpha).fit(seqs.values())
    lines = [f"States: {', '.join(states)}  ·  sequences {len(seqs)}  ·  transitions {pooled.n_transitions}"]
    lines.append("Transition matrix (row = today, column = next; all data, Laplace-smoothed):")
    lines.append("  " + " " * 10 + "".join(f"{s[:9]:>10}" for s in states) + f"{'n':>7}")
    for s, row in zip(states, pooled.matrix(), strict=False):
        lines.append(f"  {s[:9]:<10}" + "".join(f"{p:>10.2f}" for p in row) + f"{pooled.row_counts(s):>7}")
    pi = pooled.stationary()
    dw = pooled.dwell()
    lines.append("Long-run share:  " + ", ".join(f"{s} {p * 100:.0f}%" for s, p in zip(states, pi, strict=False)))
    lines.append("Average run (steps): " + ", ".join(f"{s} {d:.1f}" for s, d in zip(states, dw, strict=False)))
    if train and test:
        c = compare(train, test, states, order=order, alpha=alpha)
        lines.append("")
        lines.append(f"Held-out test (first {int(frac * 100)}% of each sequence trains, the rest tests; n={c.n_test}):")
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
