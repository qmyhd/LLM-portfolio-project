from datetime import date

import pytest

from src.learning.states import (
    BEAR,
    HOLD,
    LONG,
    QUIET,
    REDUCE,
    WATCH,
    call_sequences,
    call_state,
    daily_sentiment_states,
    price_sequences,
    sentiment_state,
)


def test_sentiment_state_cutoffs():
    assert sentiment_state(-0.5) == "bearish"
    assert sentiment_state(-0.2) == "neutral"
    assert sentiment_state(0.2) == "neutral"
    assert sentiment_state(0.21) == "bullish"
    with pytest.raises(ValueError):
        sentiment_state(0, lo=0.3, hi=0.1)


def test_daily_states_mean_and_quiet():
    days = [date(2025, 4, d) for d in (1, 2, 3)]
    events = [(days[0], 0.9), (days[0], -0.1), (days[2], -0.6), (date(2025, 4, 5), 0.9)]
    assert daily_sentiment_states(events, days) == ["bullish", QUIET, "bearish"]


@pytest.mark.parametrize(
    "action,stance,state",
    [
        ("buy", "bullish", LONG),
        ("add", None, LONG),
        ("hold", "bullish", HOLD),
        ("trim", "bullish", REDUCE),
        ("sell", "bearish", REDUCE),
        ("short", "bearish", BEAR),
        ("none", "bearish", BEAR),
        ("watch", "bullish", WATCH),
        ("watch", "bearish", BEAR),
        (None, "mixed", WATCH),
        (None, None, None),
    ],
)
def test_call_state_mapping(action, stance, state):
    assert call_state(action, stance) == state


def test_call_sequences_ordered_per_symbol():
    notes = [
        {"symbol": "HOOD", "posted_at": "2025-05-02T10:00", "action": "buy", "stance": "bullish"},
        {"symbol": "HOOD", "posted_at": "2025-05-01T10:00", "action": "watch", "stance": "bullish"},
        {"symbol": "HOOD", "posted_at": "2025-06-01T10:00", "action": "trim", "stance": "bullish"},
        {"symbol": "AMD", "posted_at": "2025-05-01T10:00", "action": "buy", "stance": "bullish"},
        {"symbol": None, "posted_at": "2025-05-01T10:00", "action": "buy", "stance": "bullish"},
    ]
    seqs = call_sequences(notes)
    assert seqs == {"HOOD": [WATCH, LONG, REDUCE]}


def test_price_sequences_split_on_none():
    st = [None, None, "bullish", "bullish", None, "choppy", "bearish"]
    assert price_sequences(st) == [["bullish", "bullish"], ["choppy", "bearish"]]
    with pytest.raises(ValueError):
        price_sequences(["sideways"])
