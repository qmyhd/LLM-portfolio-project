"""GET /sentiment/summary: per-ticker isolation, the all-ideas scope, and the source filters."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.identity import OWNER_VIEWER

# Direct calls bypass FastAPI: hand the route the request the middleware would have built.
_OWNER_REQUEST = SimpleNamespace(state=SimpleNamespace(viewer=OWNER_VIEWER))
OWNER_ID = "419660638881579028"


def _rows(n_bull, n_bear, n_neut=0, n_mixed=0, days_ago=1, author_id=OWNER_ID):
    when = datetime.now(UTC) - timedelta(days=days_ago)
    out = []
    for direction, n in (("bullish", n_bull), ("bearish", n_bear), ("neutral", n_neut), ("mixed", n_mixed)):
        for k in range(n):
            out.append({
                "id": f"{direction}{k}", "message_id": f"{direction}{k}", "symbol": "X",
                "direction": direction, "confidence": 0.9, "attribution_kind": "self",
                "idea_text": f"{direction} note {k}", "author": "me", "author_id": author_id,
                "posted_at": when,
            })
    return out


def _summary(ticker, fake, window="30d"):
    from app.routes.sentiment import get_sentiment_summary

    seen = []

    def run(query, params=None, fetch_results=False):
        seen.append((" ".join(query.split()), params or {}))
        return fake(params or {})

    with patch("app.routes.sentiment.execute_sql", side_effect=run):
        return get_sentiment_summary(_OWNER_REQUEST, ticker=ticker, window=window), seen


def test_sentiment_summary_per_ticker_isolation():
    """NVDA and MSFT sentiment are computed independently."""

    def fake(params):
        return {"NVDA": _rows(7, 1, 2), "MSFT": _rows(1, 3, 1)}.get(params.get("symbol"), [])

    nvda, _ = _summary("NVDA", fake)
    msft, _ = _summary("msft", fake)

    assert (nvda.ticker, msft.ticker) == ("NVDA", "MSFT")
    assert (nvda.totalMentions, msft.totalMentions) == (10, 5)
    assert nvda.bullishPct == 70.0 and nvda.bearishPct == 10.0
    assert msft.bearishPct == 60.0 and msft.bullishPct == 20.0
    assert nvda.score > 0 > msft.score


def test_sentiment_summary_empty_ticker_has_no_data_not_a_score():
    res, _ = _summary("ZZZZ", lambda p: [])
    assert res.totalMentions == 0
    assert res.bullishPct is None and res.bearishPct is None
    assert res.score is None and res.scoreLabel == "No data"
    assert res.stale is True and res.movers == []


def test_percentages_include_mixed_and_sum_to_100():
    res, _ = _summary("NVDA", lambda p: _rows(3, 3, 2, 2))
    assert res.mixedPct == 20.0 and res.mixedCount == 2
    assert res.bullishPct + res.bearishPct + res.neutralPct + res.mixedPct == 100.0


@pytest.mark.parametrize("ticker", ["", "all", " ALL "])
def test_blank_or_all_ticker_scores_every_idea(ticker):
    res, seen = _summary(ticker, lambda p: _rows(4, 1))
    assert res.ticker == "ALL"
    assert "symbol" not in seen[0][1]
    assert ":symbol" not in seen[0][0]
    assert res.movers and res.movers[0].key == "X"  # grouped by ticker in the all-ideas scope


def test_summary_sql_drops_market_sims_bots_commands_noise_and_uses_post_time():
    _, seen = _summary("NVDA", lambda p: [])
    q = seen[0][0]
    assert "NOT ILIKE '%market-sims%'" in q
    assert "dm.is_bot IS NOT TRUE" in q
    assert "dm.is_command IS NOT TRUE" in q
    assert "dpi.is_noise IS NOT TRUE" in q
    assert 'dm."timestamp"::timestamptz >=' in q
    assert "created_at" not in q  # import time never drives a window


def test_summary_splits_qais_from_others():
    rows = _rows(3, 0) + _rows(0, 3, author_id="7")
    for r in rows[3:]:
        r["message_id"] = r["id"] = "o" + r["id"]
    res, _ = _summary("NVDA", lambda p: rows)
    assert res.mine.score > 0 > res.others.score
    assert res.mine.ideaCount == 3 and res.others.ideaCount == 3


def test_invalid_window_is_400():
    with pytest.raises(HTTPException) as e:
        _summary("NVDA", lambda p: [], window="2d")
    assert e.value.status_code == 400


def test_messages_and_feed_drop_market_sims():
    from app.routes.sentiment import get_sentiment_feed, get_sentiment_messages

    seen = []

    def run(query, params=None, fetch_results=False):
        seen.append(" ".join(query.split()))
        return []

    with patch("app.routes.sentiment.execute_sql", side_effect=run):
        get_sentiment_messages(_OWNER_REQUEST, ticker="NVDA", limit=20, cursor=0)
        get_sentiment_feed(_OWNER_REQUEST, limit=10, days=30, channel_type=None, source=None)
    assert len(seen) == 3
    assert all("NOT ILIKE '%market-sims%'" in q for q in seen)


def test_messages_returns_next_cursor():
    from app.routes.sentiment import get_sentiment_messages

    def run(query, params=None, fetch_results=False):
        if "COUNT(*)" in query:
            return [{"total": 50}]
        return []

    with patch("app.routes.sentiment.execute_sql", side_effect=run):
        res = get_sentiment_messages(_OWNER_REQUEST, ticker="NVDA", limit=20, cursor=0)
    assert res.nextCursor == 20


def test_status_reads_message_post_time_not_import_time():
    from app.routes.sentiment import get_sentiment_status

    seen = []

    def run(query, params=None, fetch_results=False):
        seen.append(" ".join(query.split()))
        return []

    with patch("app.routes.sentiment.execute_sql", side_effect=run):
        get_sentiment_status()
    msgs = next(q for q in seen if "FROM discord_messages" in q)
    assert 'MAX("timestamp"::timestamptz)' in msgs
    assert 'MIN("timestamp"::timestamptz) FILTER (WHERE parse_status = \'pending\')' in msgs
    assert "created_at" not in msgs
