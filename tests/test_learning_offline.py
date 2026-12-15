import csv
import importlib.util
import json
import random
from datetime import date, timedelta
from pathlib import Path

from src.learning.offline import CALLS_EXPORT_SQL, calls_report, load_sequences, load_steps, markov_report, read_csv

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "learning_report.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("learning_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _calls_csv(path: Path, n: int = 30):
    rng = random.Random(3)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["call_id", "symbol", "kind", "dir", "verdict", "posted_at", "result", "channel"])
        w.writeheader()
        for i in range(n):
            r = rng.uniform(-0.1, 0.12)
            cps = [{"label": "1 month", "ret": r, "date": str(date(2025, 5, 2) + timedelta(weeks=i))}]
            w.writerow(
                {
                    "call_id": i,
                    "symbol": "NVDA",
                    "kind": "direction",
                    "dir": 1,
                    "verdict": "right",
                    "posted_at": f"{date(2025, 4, 1) + timedelta(weeks=i)}T14:00:00+00:00",
                    "result": json.dumps({"checkpoints": cps}),
                    "channel": "trading-picks" if i % 2 else "market-news",
                }
            )
        w.writerow(
            {
                "call_id": 99,
                "symbol": "NVDA",
                "kind": "support",
                "dir": "",
                "verdict": "pending",
                "posted_at": "2026-12-01",
                "result": "{}",
                "channel": "trading-picks",
            }
        )


def _seq_csv(path: Path):
    rng = random.Random(5)
    states = ["bear", "neutral", "bull"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["key", "step", "state"])
        # Asymmetric: neutral rarely stays neutral, bull and bear never flip straight across.
        P = [[0.7, 0.3, 0.0], [0.1, 0.5, 0.4], [0.0, 0.3, 0.7]]
        for key in ("market", "NVDA"):
            s = 1
            for t in range(400):
                w.writerow([key, t, states[s]])
                r, acc = rng.random(), 0.0
                for j, pj in enumerate(P[s]):
                    acc += pj
                    if r < acc:
                        s = j
                        break


def test_calls_report_from_csv(tmp_path):
    p = tmp_path / "calls.csv"
    _calls_csv(p)
    out = calls_report(read_csv(p), ["kind", "horizon"], min_n=20)
    assert "direction / 1 month" in out
    assert "chance%" in out and "points the same way" in out  # all 30 calls are bullish
    assert "support" in out and "pending 1" in out  # pending calls are listed, never hidden
    assert "% of 30 (likely" in out
    by_channel = calls_report(read_csv(p), ["channel"], min_n=20)
    # 15 stock-weeks per channel is under min_n=20: listed, but no badge.
    assert "market-news" in by_channel and "too few to show" in by_channel


def _level_rows(n_right, n_wrong, **extra):
    return [
        {
            "call_id": i,
            "symbol": f"S{i}",
            "kind": "target",
            "verdict": "right" if i < n_right else "wrong",
            "posted_at": "2025-01-01",
            "result": {"hitDate": f"2025-01-{10 + i}"} if i < n_right else {},
            **extra,
        }
        for i in range(n_right + n_wrong)
    ]


def test_calls_report_says_what_it_cannot_support():
    day59 = calls_report(_level_rows(10, 10), as_of=date(2025, 3, 1))
    line = next(ln for ln in day59.splitlines() if "target / 6 months" in ln)
    assert "n/a" in line and "nothing has played out yet" in line and "100.0" not in line
    assert line.split()[4:6] == ["0", "0"] and " 20 " in line  # n, eff n, and 20 pending
    assert "move with the market" in day59  # what the interval still leaves out
    assert "no scored_through column" in day59
    assert "no scored_through column" not in calls_report(_level_rows(10, 10, scored_through="2025-12-01"))


def test_calls_report_lists_what_is_left_out_of_the_rate():
    zone = {"kind": "zone", "symbol": "X", "posted_at": "2025-01-01"}
    rows = [
        {**zone, "call_id": 1, "verdict": "right", "result": {"touchDate": "2025-01-03", "m1": {"ret": 0.1}}},
        {**zone, "call_id": 2, "verdict": "wrong", "result": {"touchDate": "2025-01-03", "m1": {"ret": 0.0}}},
        {**zone, "call_id": 3, "verdict": "wrong", "result": {"lowest": 9}},
        {**zone, "call_id": 4, "verdict": "pending", "result": {"lowest": 9}},
    ]
    out = calls_report(rows, as_of=date(2025, 12, 31))
    assert "1 never reached the zone" in out
    assert "1 ended exactly flat" in out
    assert "1 finished without a result" in out


def test_markov_report_from_csv(tmp_path):
    p = tmp_path / "seq.csv"
    _seq_csv(p)
    seqs = load_sequences(read_csv(p))
    assert set(seqs) == {"market", "NVDA"} and len(seqs["NVDA"]) == 400
    out = markov_report(seqs)
    assert "Transition matrix" in out and "Long-run share" in out
    assert "beats both baselines" in out


def test_load_sequences_sorts_numeric_steps():
    rows = [{"key": "a", "step": "10", "state": "x"}, {"key": "a", "step": "9", "state": "y"}]
    assert load_sequences(rows) == {"a": ["y", "x"]}


def test_script_cli(tmp_path, capsys):
    mod = _load_script()
    assert mod.main(["--print-export-sql"]) == 0
    assert "SELECT" in capsys.readouterr().out
    p = tmp_path / "calls.csv"
    _calls_csv(p)
    s = tmp_path / "seq.csv"
    _seq_csv(s)
    assert mod.main(["--calls", str(p), "--split", "2025-06-01", "--sequences", str(s)]) == 0
    out = capsys.readouterr().out
    assert "before 2025-06-01" in out and "Transition matrix" in out


def test_export_sql_is_one_read_only_select_with_the_price_cut_off():
    sql = "\n".join(ln for ln in CALLS_EXPORT_SQL.splitlines() if not ln.startswith("--"))
    assert sql.startswith("SELECT") and sql.count(";") == 1
    assert "AS scored_through" in sql


def test_markov_report_flags_thin_rows_instead_of_printing_them():
    out = markov_report({"a": ["bear"] * 30 + ["bull", "bear"], "b": ["neutral"]})
    assert "Long-run share:  n/a" in out
    runs = next(ln for ln in out.splitlines() if ln.startswith("Average run"))
    assert "bull n/a" in runs and "neutral n/a" in runs and "bear n/a" not in runs
    assert "* fewer than 10 steps" in out and "bull*" in out and "bear*" not in out


def test_load_sequences_orders_timestamps_by_instant():
    rows = [
        {"key": "a", "step": "2025-05-01T23:30:00-04:00", "state": "second"},
        {"key": "a", "step": "2025-05-02T01:00:00+00:00", "state": "first"},
    ]
    assert load_sequences(rows) == {"a": ["first", "second"]}


def test_load_steps_only_when_every_step_is_a_date():
    rows = [{"key": "a", "step": "2025-05-02", "state": "x"}, {"key": "a", "step": "2025-05-01", "state": "y"}]
    assert load_steps(rows) == {"a": [(date(2025, 5, 1), "y"), (date(2025, 5, 2), "x")]}
    assert load_steps([*rows, {"key": "b", "step": "3", "state": "x"}]) is None
    assert load_steps([]) is None


def _dated():
    """Two sequences of 100 days each; the second starts on day 80 of the first."""
    rng = random.Random(2)
    return [
        {"key": key, "step": str(date(2025, 1, 1) + timedelta(days=start + i)), "state": rng.choice(["bull", "bear"])}
        for key, start in (("early", 0), ("late", 80))
        for i in range(100)
    ]


def test_markov_report_splits_dated_sequences_on_one_day():
    rows = _dated()
    out = markov_report(load_sequences(rows), steps=load_steps(rows))
    assert "every step before 2025-05-01 trains" in out and "n=60" in out
    by_position = markov_report(load_sequences(rows))
    assert "steps are not dates" in by_position and "may cover the same days" in by_position


def test_markov_report_says_when_the_test_is_too_small():
    out = markov_report({"a": ["bear", "bull"] * 10})
    assert "too few held-out steps to judge" in out and "beats both" not in out


def test_script_splits_dated_sequences_on_one_day(tmp_path, capsys):
    p = tmp_path / "dated.csv"
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["key", "step", "state"])
        w.writeheader()
        w.writerows(_dated())
    assert _load_script().main(["--sequences", str(p), "--frac", "0.7"]) == 0
    assert "every step before 2025-05-01 trains" in capsys.readouterr().out


def test_markov_report_order_two_prints_the_order_two_matrix(tmp_path, capsys):
    seqs = {"a": ["bear", "bear", "bull"] * 60}
    out = markov_report(seqs, order=2)
    assert "row = last two" in out
    row = next(ln for ln in out.splitlines() if ln.strip().startswith("bear > bear"))
    assert row.split()[3:] == ["0.02", "0.98", "60"]  # after two bears, always a bull
    assert "never seen, so not shown: bull > bull" in out
    assert "Long-run share and average run: n/a for order 2" in out
    assert "row = today" in markov_report(seqs, order=1)
    p = tmp_path / "seq.csv"
    _seq_csv(p)
    assert _load_script().main(["--sequences", str(p), "--order", "2"]) == 0
    assert "row = last two" in capsys.readouterr().out
