"""Tests for the sentiment agent (3-source aggregation)."""

from __future__ import annotations

import pytest

from src.analysis.models import AnalysisInput, AnalystSignal, IdeaData, NewsItem
from src.analysis.sentiment import run


@pytest.fixture
def bullish_sentiment_input() -> AnalysisInput:
    """Input with bullish ideas and positive news."""
    return AnalysisInput(
        ticker="BULL",
        ohlcv=[],
        ideas=[
            IdeaData(
                direction="long",
                confidence=0.9,
                labels=["earnings"],
                idea_text="Buy BULL",
                created_at="2026-03-01",
                author="user1",
            ),
            IdeaData(
                direction="long",
                confidence=0.8,
                labels=["technical"],
                idea_text="Strong setup",
                created_at="2026-02-28",
                author="user2",
            ),
            IdeaData(
                direction="bullish",
                confidence=0.7,
                labels=["value"],
                idea_text="Undervalued",
                created_at="2026-02-25",
                author="user3",
            ),
        ],
        news=[
            NewsItem(title="BULL beats earnings expectations", date="2026-03-01", sentiment_score=0.8),
            NewsItem(title="Analysts upgrade BULL to buy", date="2026-02-28", sentiment_score=0.6),
        ],
        portfolio_value=100000.0,
    )


@pytest.fixture
def bearish_sentiment_input() -> AnalysisInput:
    """Input with bearish ideas and negative news."""
    return AnalysisInput(
        ticker="BEAR",
        ohlcv=[],
        ideas=[
            IdeaData(
                direction="short",
                confidence=0.85,
                labels=["risk"],
                idea_text="Sell BEAR",
                created_at="2026-03-01",
                author="user1",
            ),
            IdeaData(
                direction="bearish",
                confidence=0.9,
                labels=["fundamental"],
                idea_text="Overvalued",
                created_at="2026-02-27",
                author="user2",
            ),
        ],
        news=[
            NewsItem(title="BEAR misses earnings, stock plunges", date="2026-03-01", sentiment_score=-0.7),
            NewsItem(title="Analysts downgrade BEAR after warning", date="2026-02-28", sentiment_score=-0.5),
        ],
        portfolio_value=100000.0,
    )


@pytest.mark.anyio
async def test_sentiment_bullish(bullish_sentiment_input: AnalysisInput) -> None:
    """Bullish ideas + positive news should produce bullish signal."""
    result = await run(bullish_sentiment_input)
    assert isinstance(result, AnalystSignal)
    assert result.agent_id == "sentiment"
    assert result.signal == "bullish"
    assert result.confidence > 0.3


@pytest.mark.anyio
async def test_sentiment_bearish(bearish_sentiment_input: AnalysisInput) -> None:
    """Bearish ideas + negative news should produce bearish signal."""
    result = await run(bearish_sentiment_input)
    assert isinstance(result, AnalystSignal)
    assert result.agent_id == "sentiment"
    assert result.signal == "bearish"
    assert result.confidence > 0.3


@pytest.mark.anyio
async def test_sentiment_no_data() -> None:
    """No ideas or news should return neutral with zero confidence."""
    inp = AnalysisInput(ticker="EMPTY", ohlcv=[], ideas=[], news=[], portfolio_value=50000.0)
    result = await run(inp)
    assert result.agent_id == "sentiment"
    assert result.signal == "neutral"
    assert result.confidence == 0.0


@pytest.mark.anyio
async def test_sentiment_news_only() -> None:
    """News-only input should still produce a signal from the news source."""
    inp = AnalysisInput(
        ticker="NEWS",
        ohlcv=[],
        ideas=[],
        news=[
            NewsItem(title="Record gains for NEWS stock", date="2026-03-01", sentiment_score=0.9),
            NewsItem(title="Strong growth exceeds expectations", date="2026-02-28"),
        ],
        portfolio_value=50000.0,
    )
    result = await run(inp)
    assert result.agent_id == "sentiment"
    assert result.signal in ("bullish", "neutral")
    assert "news" in result.metrics


@pytest.mark.anyio
async def test_sentiment_metrics_structure(bullish_sentiment_input: AnalysisInput) -> None:
    """Metrics should contain all 3 source keys with expected sub-fields."""
    result = await run(bullish_sentiment_input)
    expected_sources = {"discord_ideas", "discord_sentiment", "news"}
    assert expected_sources.issubset(result.metrics.keys())

    ideas_metrics = result.metrics["discord_ideas"]
    assert "idea_count" in ideas_metrics
    assert "bullish_pct" in ideas_metrics
    assert "avg_confidence" in ideas_metrics


def test_recency_decay_reads_the_orchestrator_date_format() -> None:
    """The orchestrator passes str(datetime) ('YYYY-MM-DD HH:MM:SS.ffffff+00:00'); an old
    bearish idea must weigh far less than a fresh bullish one."""
    from datetime import datetime, timedelta, timezone

    from src.analysis.sentiment import _parse_idea_date, _score_discord_ideas

    now = datetime.now(timezone.utc)
    fresh, old = str(now - timedelta(hours=1)), str(now - timedelta(days=28))
    assert _parse_idea_date(fresh) is not None
    ideas = [
        IdeaData(direction="bullish", confidence=0.9, labels=[], idea_text="a", created_at=fresh, author="x"),
        IdeaData(direction="bearish", confidence=0.9, labels=[], idea_text="b", created_at=old, author="x"),
        IdeaData(direction="bearish", confidence=0.9, labels=[], idea_text="c", created_at=old, author="x"),
    ]
    signal, _, metrics = _score_discord_ideas(ideas)
    assert signal == "bullish"
    assert 0 < metrics["weighted_score"] < 0.5  # shrunk: one fresh idea is not full conviction


@pytest.mark.anyio
async def test_discord_sentiment_proxy_is_not_counted_twice(bullish_sentiment_input: AnalysisInput) -> None:
    from src.analysis.sentiment import SOURCE_WEIGHTS

    assert SOURCE_WEIGHTS["discord_sentiment"] == 0.0
    assert sum(SOURCE_WEIGHTS.values()) == pytest.approx(1.0)
    result = await run(bullish_sentiment_input)
    assert "discord_sentiment" in result.metrics  # still reported for the panel


# --- one message, one message's worth of weight (same rules as the gauge) -----------------


def _idea(direction, message_id="", created_at=None, confidence=0.9, author_id=""):
    from datetime import datetime, timedelta, timezone

    when = created_at if created_at is not None else str(datetime.now(timezone.utc) - timedelta(hours=1))
    return IdeaData(
        direction=direction, confidence=confidence, labels=[], idea_text="t", created_at=when,
        author="x", author_id=author_id, message_id=message_id,
    )


def test_a_message_split_into_many_ideas_counts_once() -> None:
    from src.analysis.sentiment import _score_discord_ideas

    five_from_one = [_idea("bullish", "m1") for _ in range(5)] + [_idea("bearish", "m2")]
    _, _, m = _score_discord_ideas(five_from_one)
    one_each = [_idea("bullish", "m1"), _idea("bearish", "m2")]
    _, _, ref = _score_discord_ideas(one_each)
    assert m["weighted_score"] == pytest.approx(ref["weighted_score"], abs=1e-3)
    assert m["evidence_weight"] == pytest.approx(ref["evidence_weight"], abs=1e-3)


def test_ideas_without_a_message_id_each_count_as_their_own_message() -> None:
    from src.analysis.sentiment import _score_discord_ideas

    _, _, m = _score_discord_ideas([_idea("bullish"), _idea("bullish")])
    _, _, one = _score_discord_ideas([_idea("bullish")])
    assert m["evidence_weight"] == pytest.approx(2 * one["evidence_weight"], abs=1e-3)


@pytest.mark.parametrize("bad", ["", "not a date", "2026-13-45"])
def test_undated_ideas_are_dropped(bad) -> None:
    from src.analysis.sentiment import _score_discord_ideas

    signal, conf, m = _score_discord_ideas([_idea("bullish", "m1", created_at=bad)])
    assert (signal, conf) == ("neutral", 0.0)
    assert m["evidence_weight"] == 0.0 and m["weighted_score"] == 0.0


def test_credibility_multiplier_still_applies_per_message_share() -> None:
    from types import SimpleNamespace

    from src.analysis.sentiment import _score_discord_ideas

    class R:
        def multiplier(self, author_id):
            return SimpleNamespace(multiplier=0.0 if author_id == "muted" else 1.0,
                                   person_id=None, person_name=None, tiers=[])

    ideas = [_idea("bearish", "m1", author_id="muted"), _idea("bullish", "m2", author_id="ok")]
    signal, _, m = _score_discord_ideas(ideas, resolver=R())
    assert m["weighted_score"] > 0 and m["credibility"]["baseline_score"] == pytest.approx(0.0, abs=1e-3)


def test_assemble_ideas_carries_message_id_and_keeps_a_real_zero_confidence() -> None:
    from src.analysis.orchestrator import _assemble_ideas

    rows = [
        {"message_id": 123, "direction": "bullish", "confidence": 0.0, "created_at": "2026-12-01"},
        {"message_id": None, "direction": "bullish", "confidence": None, "created_at": "2026-12-01"},
        {"direction": "bearish", "created_at": "2026-12-01"},
    ]
    a, b, c = _assemble_ideas(rows)
    assert a.message_id == "123" and a.confidence == 0.0
    assert b.message_id == "" and b.confidence == 0.5  # missing still means 0.5
    assert c.confidence == 0.5


def test_a_zero_confidence_idea_carries_no_weight() -> None:
    from src.analysis.sentiment import _score_discord_ideas

    _, _, m = _score_discord_ideas([_idea("bullish", "m1", confidence=0.0)])
    assert m["evidence_weight"] == 0.0


def test_orchestrator_ideas_query_applies_the_gauge_filters() -> None:
    from unittest.mock import patch

    import src.analysis.orchestrator as orch

    seen: list[str] = []

    def fake(query, params=None, fetch_results=False, **_):
        seen.append(" ".join(query.split()))
        return []

    with (
        patch.object(orch, "execute_sql", side_effect=fake),
        patch("src.price_service.get_ohlcv", return_value=None),
        patch("src.openbb_service.get_fundamentals", return_value=None),
        patch("src.openbb_service.get_company_news", return_value=[]),
    ):
        orch._assemble_input("NVDA")
    q = next(s for s in seen if "FROM discord_parsed_ideas" in s)
    assert "dm.message_id" in q and "dpi.message_id AS message_id" in q
    assert "NOT ILIKE '%market-sims%'" in q
    assert "dm.is_bot IS NOT TRUE" in q
    assert "dm.is_command IS NOT TRUE" in q
    assert "dpi.is_noise IS NOT TRUE" in q
