import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.trade_story import scoring
from src.trade_story.calls import CallDraft
from src.trade_story.prices import Bar
from src.trade_story.scoring import refresh_scores, score_call
from src.yahoo_history import Split

FIX = Path(__file__).parent / "fixtures" / "trade_story"
BARS = [Bar(date.fromisoformat(b["d"]), b["c"], b["h"], b["l"]) for b in json.loads((FIX / "rklb_bars.json").read_text())]
EXPECTED = json.loads((FIX / "rklb_expected.json").read_text())
VERDICT = {True: "right", False: "wrong", None: "neutral"}


def _call(kind, **kw):
    base = dict(dir=None, low=None, high=None, value=None, horizon=None, label="x", confidence=None, idea_id=None)
    base.update(kw)
    return CallDraft(kind=kind, **base)


def _from_idea(idea):
    t = idea["type"]
    if t == "dir":
        return _call("direction", dir=idea["dir"])
    if t == "target":
        return _call("target", value=idea["v"])
    if t == "zone":
        return _call("zone", low=idea["lo"], high=idea["hi"])
    return _call("support", low=idea["lo"])


def _at(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


@pytest.mark.parametrize("exp", EXPECTED, ids=lambda e: f"{e['note_id']}-{e['idea']['type']}")
def test_matches_mockup_reference(exp):
    s = score_call(_from_idea(exp["idea"]), BARS, _at(exp["posted_at"]))
    expected_verdict = VERDICT[exp["ok"]]
    if s.verdict == "pending":  # "Not enough data yet" is the mockup's null with no checkpoints
        assert exp["line"] == "Not enough data yet"
    else:
        assert s.verdict == expected_verdict
    assert s.line == exp["line"]
    json.dumps(s.result)  # jsonb-safe


def _series(start, closes, *, hi_pad=0.5, lo_pad=0.5):
    d, out = start, []
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(Bar(d, c, c + hi_pad, c - lo_pad))
        d += timedelta(days=1)
    return out


POST = datetime(2025, 1, 7, 15, 0, tzinfo=timezone.utc)  # 10 AM ET, ref = Jan 6 close


def test_downside_target_hit_on_low():
    bars = _series(date(2025, 1, 6), [100, 98, 95, 91, 90, 92])
    s = score_call(_call("target", dir=-1, value=90.4), bars, POST)
    assert s.verdict == "right"
    assert s.result["hitDate"] == "2025-01-10"
    assert s.line == "Fell to $90.40 on Jan 10, 2025, 3 days later (−9.6%)"


def test_downside_target_already_below_is_neutral():
    bars = _series(date(2025, 1, 6), [100, 98, 95])
    s = score_call(_call("target", dir=-1, value=105), bars, POST)
    assert s.verdict == "neutral"
    assert s.line == "Already below $105.00 when posted ($100.00)"


def test_zone_never_touched_reports_lowest_low():
    closes = [100] + [110 + (i % 3) for i in range(70)]
    bars = _series(date(2025, 1, 6), closes)
    s = score_call(_call("zone", low=90, high=95), bars, POST)
    assert s.verdict == "wrong"
    low_bar = min(bars[1:64], key=lambda b: b.l)
    assert s.result["lowest"] == low_bar.l
    assert s.line.startswith("Never traded down to $95.00 within 3 months (low $")
    assert s.line.endswith(f"on {low_bar.d:%b} {low_bar.d.day}, {low_bar.d.year})")


def test_support_break_reports_date_and_close():
    bars = _series(date(2025, 1, 6), [100, 101, 99, 96, 97])
    s = score_call(_call("support", low=98), bars, POST)
    assert s.verdict == "wrong"
    assert s.result["breakDate"] == "2025-01-09"
    assert s.result["breakClose"] == 96
    assert s.line == "Closed below $98.00 on Jan 9, 2025 ($96.00)"


def test_unscoreable_when_reference_in_gap():
    bars = _series(date(2024, 12, 2), [100, 101, 102])  # last bar Dec 4, post is Jan 7
    s = score_call(_call("direction", dir=1), bars, POST)
    assert s.verdict == "unscoreable"
    assert s.ref_date is None and s.ref_close is None
    assert s.line


def test_pending_when_no_checkpoint_yet():
    bars = _series(date(2025, 1, 6), [100])  # nothing after the reference bar
    s = score_call(_call("direction", dir=1), bars, POST)
    assert s.verdict == "pending"
    assert s.line == "Not enough data yet"
    assert s.ref_date == date(2025, 1, 6) and s.ref_close == 100


def test_pending_when_window_incomplete_and_nothing_happened():
    bars = _series(date(2025, 1, 6), [100, 101, 102])
    assert score_call(_call("support", low=90), bars, POST).verdict == "pending"
    assert score_call(_call("zone", low=80, high=85), bars, POST).verdict == "pending"
    assert score_call(_call("target", value=150), bars, POST).verdict == "pending"


def test_stop_is_informational():
    bars = _series(date(2025, 1, 6), [100, 98, 95, 92])
    hit = score_call(_call("stop", value=94), bars, POST)
    assert hit.verdict == "neutral"
    assert hit.result["touchDate"] == "2025-01-09"
    assert hit.line == "A day's low reached the $94.00 stop on Jan 9, 2025, 2 days later"
    miss = score_call(_call("stop", value=50), bars, POST)
    assert miss.verdict == "neutral"
    assert miss.line == "No day's low reached the $50.00 stop within 3 months"


def test_resistance_holds_and_breaks():
    bars = _series(date(2025, 1, 6), [100, 101, 102, 103, 104] + [105] * 70)
    held = score_call(_call("resistance", high=120), bars, POST)
    assert held.verdict == "right"
    assert held.line == "Held below $120.00 on every close for 3 months"
    broke = score_call(_call("resistance", high=102.5), bars, POST)
    assert broke.verdict == "wrong"
    assert broke.result["breakDate"] == "2025-01-09"
    assert broke.line == "Closed above $102.50 on Jan 9, 2025 ($103.00)"


def test_direction_checkpoints_in_result():
    bars = _series(date(2025, 1, 6), [100] + [101] * 30)
    s = score_call(_call("direction", dir=1), bars, POST)
    labels = [c["label"] for c in s.result["checkpoints"]]
    assert labels == ["1 day", "1 week", "1 month", "3 months"]
    assert s.result["checkpoints"][3]["why"] == "not yet"
    assert s.verdict == "right"
    assert s.line == "Right at 3 of 3 checkpoints"


def test_prices_version_format():
    rows = [MagicMock(_mapping={"v": "2026-11-01 00:00:00+00:00", "n": 2})]
    with patch.object(scoring, "execute_sql", return_value=rows):
        assert scoring.prices_version("GDXD") == "2026-11-01 00:00:00+00:00|2"


def test_refresh_scores_dry_run_skips_current_and_writes_nothing():
    posted = datetime(2025, 1, 7, 15, 0, tzinfo=timezone.utc)

    def row(cid, version):
        return MagicMock(_mapping={
            "id": cid, "symbol": "RKLB", "kind": "direction", "dir": 1, "low": None, "high": None,
            "value": None, "horizon": None, "label": "Bullish", "confidence": None, "idea_id": None,
            "posted_at": posted, "scored_version": version,
        })

    rows = [row(1, "v1"), row(2, "old"), row(3, None)]
    tx = MagicMock()
    with patch.object(scoring, "execute_sql", return_value=rows), \
         patch.object(scoring, "prices_version", return_value="v1"), \
         patch.object(scoring, "load_bars", return_value=_series(date(2025, 1, 6), [100, 101])), \
         patch.object(scoring, "load_splits", return_value=[]), \
         patch.object(scoring, "transaction", tx):
        out = refresh_scores("RKLB")
    assert out["stale"] == 2 and out["applied"] is False
    tx.assert_not_called()


# --- split-adjusted levels (final review F1) -----------------------------------------
REVERSE_SPLIT = [Split(date(2025, 2, 3), 0.1)]  # 1-for-10, after POST


def test_target_posted_before_reverse_split_scores_on_adjusted_basis():
    # raw $3 when posted, "target $5" as written; the bars are already x10 (adjusted)
    bars = _series(date(2025, 1, 6), [30, 35, 45, 52, 48])
    s = score_call(_call("target", value=5.0), bars, POST, REVERSE_SPLIT)
    assert s.verdict == "right"
    assert s.result["hitDate"] == "2025-01-09"
    assert s.line.startswith("Reached $50.00 on Jan 9, 2025")


def test_zone_and_support_before_split_use_adjusted_levels():
    bars = _series(date(2025, 1, 6), [30] + [31] * 70)
    support = score_call(_call("support", low=2.9), bars, POST, REVERSE_SPLIT)
    assert support.verdict == "right"  # $29 adjusted held; raw $2.90 would also hold, so check the line
    assert "$29.00" in support.line
    zone = score_call(_call("zone", low=2.0, high=2.5), bars, POST, REVERSE_SPLIT)
    assert zone.verdict == "wrong" and "$25.00" in zone.line


def test_split_before_post_leaves_levels_as_written():
    bars = _series(date(2025, 1, 6), [30, 35, 45, 52, 48])
    early = [Split(date(2024, 6, 3), 0.1)]
    s = score_call(_call("target", value=50.0), bars, POST, early)
    assert s.verdict == "right" and s.line.startswith("Reached $50.00")


def test_level_factor_is_one_without_splits():
    assert scoring.level_factor([], POST) == 1.0
    assert scoring.level_factor(REVERSE_SPLIT, POST) == pytest.approx(10.0)


def test_refresh_scores_passes_splits():
    row = MagicMock(_mapping={
        "id": 1, "symbol": "GDXD", "kind": "target", "dir": None, "low": None, "high": None,
        "value": 5.0, "horizon": None, "label": "t", "confidence": None, "idea_id": None,
        "posted_at": POST, "scored_version": None,
    })
    tx = MagicMock()
    with patch.object(scoring, "execute_sql", return_value=[row]), \
         patch.object(scoring, "prices_version", return_value="v1"), \
         patch.object(scoring, "load_bars", return_value=_series(date(2025, 1, 6), [30, 35, 45, 52])), \
         patch.object(scoring, "load_splits", return_value=REVERSE_SPLIT), \
         patch.object(scoring, "transaction", tx):
        out = refresh_scores("GDXD")
    assert out["verdicts"] == {"right": 1}


# --- price gaps inside scoring windows (final review F5) --------------------------------
def _with_gap(before, after, gap_days=40):
    """Bars from Jan 6, 2025, then a `gap_days` hole, then more bars."""
    a = _series(date(2025, 1, 6), before)
    b = _series(a[-1].d + timedelta(days=gap_days), after)
    return a + b


GAP_LINE_START = "Price gap after "


@pytest.mark.parametrize(
    "call",
    [
        _call("target", value=150),
        _call("zone", low=80, high=85),
        _call("support", low=90),
        _call("resistance", high=120),
        _call("stop", value=50),
    ],
    ids=lambda c: c.kind,
)
def test_window_crossing_a_gap_before_the_outcome_is_pending(call):
    bars = _with_gap([100, 101, 102, 101, 100], [100] * 130)
    s = score_call(call, bars, POST)
    assert s.verdict == "pending", s.line
    assert s.line.startswith(GAP_LINE_START) and "Jan 10, 2025" in s.line


def test_event_before_the_gap_is_kept():
    bars = _with_gap([100, 101, 103, 101], [100] * 130)
    assert score_call(_call("target", value=102.8), bars, POST).verdict == "right"
    assert score_call(_call("support", low=101.5), bars, POST).verdict == "wrong"
    assert score_call(_call("resistance", high=102), bars, POST).verdict == "wrong"
    stop = score_call(_call("stop", value=100.6), bars, POST)
    assert stop.verdict == "neutral" and stop.result["touchDate"] == "2025-01-07"


def test_event_after_the_gap_is_not_counted():
    # the target is only reached after a six-week hole: not "Reached ... 50 days later"
    bars = _with_gap([100, 101, 102], [140, 151] + [150] * 130)
    s = score_call(_call("target", value=150), bars, POST)
    assert s.verdict == "pending" and s.line.startswith(GAP_LINE_START)
