"""The recency-weighted sentiment score (src/analysis/sentiment_score.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from src.analysis.sentiment_score import (
    HALF_LIFE_DAYS,
    Idea,
    ideas_from_rows,
    label,
    movers,
    score,
    summarize,
    to_utc,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def idea(direction="bullish", days=0.0, msg=None, conf=1.0, mine=True, sym="NVDA", text="note", key=""):
    msg = msg or f"m{direction}{days}{sym}{mine}{key}"
    return Idea(msg, sym, direction, conf, NOW - timedelta(days=days), mine, key or msg, text)


def test_no_ideas_is_none_not_zero():
    s = score([], NOW)
    assert s.value is None and s.evidence == 0.0
    assert label(s.value, s.evidence) == "No data"


def test_one_fresh_bullish_message_is_shrunk_to_half():
    s = score([idea("bullish")], NOW)
    assert s.value == 50.0  # 1 / (1 + 1 prior)
    assert s.evidence == 1.0


def test_scale_is_symmetric_and_bounded():
    bulls = [idea("bullish", key=str(k)) for k in range(50)]
    bears = [idea("bearish", key=str(k)) for k in range(50)]
    assert 0 < score(bulls, NOW).value < 100
    assert score(bears, NOW).value == -score(bulls, NOW).value


def test_half_life_halves_the_weight():
    s = score([idea("bullish", days=HALF_LIFE_DAYS)], NOW)
    assert s.evidence == pytest.approx(0.5, abs=0.01)


def test_recent_views_outweigh_old_ones():
    ideas = [idea("bearish", days=3 * HALF_LIFE_DAYS, key=str(k)) for k in range(3)] + [idea("bullish", days=0)]
    assert score(ideas, NOW).value > 0


def test_one_message_split_into_many_ideas_counts_once():
    loud = [idea("bullish", msg="same", key=str(k)) for k in range(13)]
    quiet = [idea("bearish", msg=f"q{k}") for k in range(2)]
    s = score(loud + quiet, NOW)
    # 1 bullish message vs 2 bearish messages
    assert s.value == pytest.approx(100 * (1 - 2) / (3 + 1), abs=0.1)


def test_neutral_and_mixed_pull_toward_zero():
    assert score([idea("bullish"), idea("mixed"), idea("neutral")], NOW).value == 25.0


def test_confidence_scales_weight_and_missing_is_half():
    s = score([idea("bullish", conf=0.5)], NOW)
    assert s.evidence == 0.5
    rows = [{"message_id": "1", "direction": "bullish", "confidence": None, "posted_at": NOW}]
    assert ideas_from_rows(rows)[0].confidence == 0.5


def test_future_ideas_ignored_for_past_as_of():
    assert score([idea("bullish", days=1)], NOW - timedelta(days=2)).value is None


def test_labels_and_low_evidence():
    assert label(60, 5) == "Strongly bullish"
    assert label(20, 5) == "Bullish"
    assert label(0, 5) == "Neutral"
    assert label(-20, 5) == "Bearish"
    assert label(-60, 5) == "Strongly bearish"
    assert label(60, 0.2) == "Too little recent data"


@pytest.mark.parametrize(
    "raw",
    [
        "2026-12-01 14:23:00.162000+00:00",  # str(datetime) from psycopg: space separator
        "2026-12-01T14:23:00.162Z",
        "2026-12-01T14:23:00",
        datetime(2026, 12, 1, 14, 23, tzinfo=timezone.utc),
    ],
)
def test_to_utc_reads_every_db_shape(raw):
    dt = to_utc(raw)
    assert dt is not None and dt.tzinfo is not None
    assert (dt.year, dt.month, dt.day, dt.hour) == (2026, 12, 1, 14)


def test_ideas_from_rows_owner_and_relayed():
    rows = [
        {"message_id": "1", "direction": "bullish", "posted_at": NOW, "author_id": 42},
        {"message_id": "2", "direction": "bullish", "posted_at": NOW, "author_id": 42,
         "attribution_kind": "external_person"},
        {"message_id": "3", "direction": "bullish", "posted_at": NOW, "author_id": 7},
        {"message_id": "4", "direction": "bullish", "posted_at": NOW, "author": "me"},
        {"message_id": "5", "direction": "bullish", "posted_at": None},
    ]
    out = ideas_from_rows(rows, owner_author_id="42", owner_author="me")
    assert [i.mine for i in out] == [True, False, False, True]


def test_summarize_distribution_sums_to_100_and_counts_mixed():
    ideas = [idea("bullish"), idea("bearish"), idea("neutral"), idea("mixed")]
    s = summarize(ideas, NOW, 30, by_symbol=False)
    assert s["totalMentions"] == 4
    assert s["mixedCount"] == 1
    assert s["bullishPct"] + s["bearishPct"] + s["neutralPct"] + s["mixedPct"] == 100.0


def test_summarize_trend_mine_others_and_stale():
    ideas = [idea("bearish", days=10, key="a"), idea("bullish", days=1, key="b", mine=False)]
    s = summarize(ideas, NOW, 30, by_symbol=False)
    assert s["change7d"] > 0  # turned from bearish (as of 7d ago) toward bullish
    assert s["change30d"] is None  # nothing existed 30 days ago
    assert s["mine"]["score"] < 0 and s["others"]["score"] > 0
    assert s["stale"] is False
    old = summarize([idea("bullish", days=9)], NOW, 30, by_symbol=False)
    assert old["stale"] is True


def test_summarize_empty_has_no_divide_by_zero():
    s = summarize([], NOW, 30, by_symbol=True)
    assert s["score"] is None and s["totalMentions"] == 0 and s["bullishPct"] is None
    assert s["movers"] == [] and s["stale"] is True


def test_movers_group_by_symbol_and_rank_by_points():
    ideas = [idea("bullish", sym="NVDA", key=str(k)) for k in range(3)] + [idea("bearish", sym="MU")]
    out = movers(ideas, NOW, by_symbol=True)
    assert [m["key"] for m in out] == ["NVDA", "MU"]
    assert out[0]["points"] > 0 > out[1]["points"]
    assert out[0]["ideaCount"] == 3


def test_movers_per_idea_snippet_is_short_and_skips_old():
    long_text = "word " * 60
    ideas = [idea("bullish", text=long_text, key="x"), idea("bearish", days=30, key="old")]
    out = movers(ideas, NOW, by_symbol=False)
    assert len(out) == 1
    assert len(out[0]["label"]) <= 90 and out[0]["label"].endswith("…")


def test_label_follows_the_rounded_score_the_card_prints():
    # 49.6 prints as "+50", so it must read "Strongly bullish", not "Bullish"
    assert label(49.6, 2.0) == "Strongly bullish"
    assert label(49.4, 2.0) == "Bullish"
    assert label(14.6, 2.0) == "Bullish"  # prints +15
    assert label(-14.6, 2.0) == "Bearish"  # prints -15
    assert label(-14.4, 2.0) == "Neutral"
    assert label(-49.5, 2.0) == "Bearish"  # JavaScript's Math.round(-49.5) is -49


def test_ticker_scope_movers_show_at_most_one_idea_per_message():
    ideas = [
        idea("bullish", 1, msg="big", conf=0.9, key="a", text="first take"),
        idea("bullish", 1, msg="big", conf=0.9, key="b", text="second take"),
        idea("bullish", 1, msg="big", conf=0.9, key="c", text="third take"),
        idea("bearish", 2, msg="other", conf=0.9, key="d", text="other"),
    ]
    out = movers(ideas, NOW, by_symbol=False)
    assert len(out) == 2
    assert sorted(r["key"] for r in out if r["key"] in "abc") and len([r for r in out if r["key"] in "abc"]) == 1
