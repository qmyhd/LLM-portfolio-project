"""Bot-written messages never feed a saved prompt (analysis, profile); the stock profile's
mention stats for non-owners agree with /sentiment/summary."""

from contextlib import ExitStack
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app
from app.privacy import guest_human_message_clause

BOT_TEXT = "BOT-FILL-TEXT 7.7777 @ $12345.67"
HUMAN_TEXT = "HUMAN-NOTE-TEXT"
CLAUSE = guest_human_message_clause("dm")


class Row(dict):
    @property
    def _mapping(self):
        return self


def _idea(text, bot):
    return Row(
        direction="bullish", confidence=0.8, labels=["TRADE_PLAN"], idea_text=text,
        created_at="2026-11-10", author="QBOT" if bot else "me", author_id="1", is_bot=bot,
    )


IDEAS = [_idea(HUMAN_TEXT, False), _idea(BOT_TEXT, True)]


def _ideas_sql(seen):
    """Returns the ideas as the SQL's own clause would filter them."""

    def fake(query, params=None, fetch_results=False, **_):
        q = " ".join(query.split())
        seen.append(q)
        if "FROM discord_parsed_ideas" in q:
            return [r for r in IDEAS if CLAUSE not in q or not r["is_bot"]]
        return []

    return fake


def test_analysis_inputs_never_include_bot_ideas():
    from src.analysis.orchestrator import _assemble_input

    seen = []
    with ExitStack() as stack:
        stack.enter_context(patch("src.analysis.orchestrator.execute_sql", side_effect=_ideas_sql(seen)))
        stack.enter_context(patch("src.price_service.get_ohlcv", return_value=None))
        stack.enter_context(patch("src.openbb_service.get_fundamentals", return_value=None))
        stack.enter_context(patch("src.openbb_service.get_company_news", return_value=[]))
        analysis_input, _sources = _assemble_input("NVDA")
    texts = [i.idea_text for i in analysis_input.ideas]
    assert texts == [HUMAN_TEXT]
    assert BOT_TEXT not in repr(analysis_input)
    assert CLAUSE in next(q for q in seen if "FROM discord_parsed_ideas" in q)


def test_profile_digest_never_includes_bot_ideas():
    from app.routes.profiles import _ideas_digest

    seen = []
    with patch("app.routes.profiles.execute_sql", side_effect=_ideas_sql(seen)):
        digest = _ideas_digest("NVDA")
    assert [d["text"] for d in digest] == [HUMAN_TEXT]
    assert "7.7777" not in repr(digest)
    assert CLAUSE in seen[0]


# ---------------------------------------------------------------------------
# GET /stocks/{t}: non-owner mention stats equal /sentiment/summary
# ---------------------------------------------------------------------------

def _stats_sql(seen):
    """Two ideas (one bearish bot) -> guest stats cover only the human one."""
    rows = [
        {"direction": "bullish", "labels": ["TRADE_PLAN"], "is_bot": False},
        {"direction": "bearish", "labels": ["OPTIONS"], "is_bot": True},
    ]

    def fake(query, params=None, fetch_results=False, **_):
        q = " ".join(query.split())
        seen.append(q)
        mine = [r for r in rows if CLAUSE not in q or not r["is_bot"]]
        if "COUNT(*) FILTER (WHERE dpi.direction = 'bullish')" in q:
            n = len(mine)
            d = {
                "total": n, "total_mentions": n, "m30d": n, "m7d": n,
                "bull": sum(r["direction"] == "bullish" for r in mine),
                "bear": sum(r["direction"] == "bearish" for r in mine),
                "neut": 0, "sent_all": 0.1, "sent_30d": 0.1, "sent_7d": 0.1,
                "first_at": None, "last_at": None,
            }
            return [Row(d)]
        if "AS posted_at" in q:  # /sentiment/summary reads the ideas themselves
            from datetime import UTC, datetime, timedelta

            when = datetime.now(UTC) - timedelta(days=1)
            return [
                Row(id=str(i), message_id=str(i), symbol="NVDA", direction=r["direction"],
                    confidence=0.9, posted_at=when, author="me", author_id=None)
                for i, r in enumerate(mine)
            ]
        if "'TRADE_EXECUTION'" in q:
            return [Row(
                exec=0, plan=sum("TRADE_PLAN" in r["labels"] for r in mine),
                ta=0, opt=sum("OPTIONS" in r["labels"] for r in mine), cat=0,
            )]
        return []

    return fake


def _viewer(role):
    return OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)


@pytest.fixture
def as_role():
    saved = dict(app.dependency_overrides)

    def use(role):
        app.dependency_overrides[resolve_viewer] = lambda: _viewer(role)
        app.dependency_overrides[require_api_key] = lambda: None
        return TestClient(app)

    yield use
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def _profile_and_summary(client):
    seen = []
    fake = _stats_sql(seen)
    with ExitStack() as stack:
        stack.enter_context(patch("app.routes.stocks.execute_sql", side_effect=fake))
        stack.enter_context(patch("app.routes.sentiment.execute_sql", side_effect=fake))
        stack.enter_context(patch("app.routes.stocks.positions_total_value", return_value=0))
        stack.enter_context(patch("app.routes.stocks.get_latest_close", return_value=10.0))
        stack.enter_context(patch("app.routes.stocks.get_previous_close", return_value=9.0))
        stack.enter_context(patch("src.market_data_service.get_return_metrics", return_value={}))
        stack.enter_context(patch("src.market_data_service.get_company_info", return_value={}))
        profile = client.get("/stocks/NVDA").json()
        summary = client.get("/sentiment/summary?ticker=NVDA").json()
    return profile, summary, seen


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_profile_stats_match_sentiment_summary(as_role, role):
    profile, summary, seen = _profile_and_summary(as_role(role))
    assert profile["totalMentionCount"] == summary["totalMentions"] == 1
    assert profile["bullishMentionPct"] == summary["bullishPct"] == 100.0
    assert profile["bearishMentionPct"] == summary["bearishPct"] == 0.0
    assert profile["labelTradePlanCount"] == 1
    assert profile["labelOptionsCount"] == 0  # the bot-derived idea carried OPTIONS
    for q in seen:
        if "discord_parsed_ideas" in q:
            assert CLAUSE in q, q


def test_owner_profile_stats_include_bot_rows_and_sql_has_no_clause(as_role):
    profile, _, seen = _profile_and_summary(as_role("owner"))
    assert profile["totalMentionCount"] == 2
    assert profile["labelOptionsCount"] == 1
    assert all(CLAUSE not in q for q in seen)
