"""Routes must handle real SQLAlchemy Row objects, not only the dicts and MagicMocks
other tests hand them.

`Row` (SQLAlchemy 2) is a tuple: `row["cnt"]` raises TypeError, `row.get(...)`
AttributeError, `dict(row)` fails. GET /activities, /stocks/{t}/ideas and
/stocks/{t}/activities did one of these on every call, so with a real database the first
returned an empty list and the other two a 500; POST /watchlist/validate rejected every
symbol. A MagicMock row answers `row["cnt"]` with another mock, which is why no test saw it.
"""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData


def rows(columns, *values):
    """Real Row objects, as execute_sql(..., fetch_results=True) returns them."""
    return IteratorResult(SimpleResultMetaData(list(columns)), iter(values)).all()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DISABLE_AUTH", "true")
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


ACT_COLS = (
    "id", "account_id", "activity_type", "trade_date", "settlement_date", "amount", "price",
    "units", "symbol", "description", "currency", "fee", "fx_rate", "institution", "option_type",
)
ACT_ROW = (
    "act-1", "acc-1", "BUY", datetime(2026, 12, 1, tzinfo=timezone.utc), None, -500.0, 50.0,
    10.0, "AAPL", "bought", "USD", 0.0, None, "Robinhood", None,
)


def test_activities_list(client):
    def sql(query, *a, **k):
        return rows(["cnt"], (1,)) if "COUNT(*)" in query else rows(ACT_COLS, ACT_ROW)

    with (
        patch("app.routes.activities.execute_sql", side_effect=sql),
        patch("app.routes.activities.positions_total_value", return_value=10_000.0),
    ):
        body = client.get("/activities").json()
    assert body["total"] == 1
    assert [a["symbol"] for a in body["activities"]] == ["AAPL"]
    assert body["activities"][0]["tradePct"] == 5.0


def test_stock_activities(client):
    cols = ("id", "activity_type", "trade_date", "price", "units", "amount", "fee", "description")
    row = ("act-1", "BUY", datetime(2026, 12, 1, tzinfo=timezone.utc), 50.0, 10.0, -500.0, 0.0, "b")

    def sql(query, *a, **k):
        return rows(["cnt"], (1,)) if "COUNT(*)" in query else rows(cols, row)

    with (
        patch("app.routes.stocks.execute_sql", side_effect=sql),
        patch("app.routes.stocks.positions_total_value", return_value=10_000.0),
    ):
        resp = client.get("/stocks/AAPL/activities")
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 1


def test_stock_ideas(client):
    cols = (
        "id", "message_id", "primary_symbol", "direction", "labels", "confidence", "levels",
        "idea_text", "idea_summary", "parsed_at", "author", "created_at", "channel",
    )
    row = (
        5, "999", "NVDA", "bullish", ["TRADE_PLAN"], 0.8, [], "long NVDA", None, None, "me",
        datetime(2026, 12, 1, tzinfo=timezone.utc), "trading",
    )

    def sql(query, *a, **k):
        return rows(["cnt"], (53,)) if "COUNT(*)" in query else rows(cols, row)

    with patch("app.routes.stocks.execute_sql", side_effect=sql):
        resp = client.get("/stocks/NVDA/ideas?limit=1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 53
    assert body["ideas"][0]["ideaText"] == "long NVDA"


IDEA_COLS = (
    "id", "message_id", "primary_symbol", "symbols", "direction", "labels", "confidence",
    "levels", "idea_text", "idea_summary", "parsed_at", "author", "created_at", "channel",
)


def _idea_row(**over):
    import uuid

    base = dict(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"), message_id="999",
        primary_symbol="NVDA", symbols=["NVDA"], direction="bullish", labels=["TRADE_PLAN"],
        confidence=0.8, levels=[], idea_text="long NVDA", idea_summary=None, parsed_at=None,
        author="me", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc), channel="trading",
    )
    base.update(over)
    return tuple(base[c] for c in IDEA_COLS)


def _ideas_sql(*idea_rows, total=None):
    def sql(query, *a, **k):
        if "COUNT(*)" in query:
            return rows(["cnt"], (len(idea_rows) if total is None else total,))
        return rows(IDEA_COLS, *idea_rows)

    return sql


def test_stock_ideas_null_primary_symbol_falls_back_to_requested(client):
    """1,248 live ideas have primary_symbol NULL; matched through symbols[]."""
    row = _idea_row(primary_symbol=None, symbols=["AMD", "NVDA"])
    with patch("app.routes.stocks.execute_sql", side_effect=_ideas_sql(row)):
        resp = client.get("/stocks/NVDA/ideas")
    assert resp.status_code == 200, resp.text
    idea = resp.json()["ideas"][0]
    assert idea["primarySymbol"] == "NVDA"
    assert idea["symbols"] == ["AMD", "NVDA"]
    assert idea["id"] == "11111111-1111-1111-1111-111111111111"


def test_stock_ideas_one_bad_row_does_not_drop_the_list(client):
    import uuid

    good = _idea_row()
    bad = _idea_row(id=uuid.UUID("22222222-2222-2222-2222-222222222222"), confidence="oops")
    with patch("app.routes.stocks.execute_sql", side_effect=_ideas_sql(bad, good)):
        resp = client.get("/stocks/NVDA/ideas")
    assert resp.status_code == 200, resp.text
    assert [i["messageId"] for i in resp.json()["ideas"]] == ["999"]


def test_stock_ideas_real_failure_is_a_500_not_empty(client):
    with patch("app.routes.stocks.execute_sql", side_effect=RuntimeError("db down")):
        resp = client.get("/stocks/NVDA/ideas")
    assert resp.status_code == 500


def test_watchlist_validate_symbol_and_alias(client):
    with patch(
        "app.routes.watchlist.execute_sql",
        side_effect=[rows(["ticker", "description"], ("AAPL", "Apple Inc."))],
    ):
        body = client.post("/watchlist/validate", json={"ticker": "aapl"}).json()
    assert body == {"ticker": "AAPL", "valid": True, "message": "Valid symbol: Apple Inc."}

    # symbol_aliases has columns id, ticker, alias, source, created_at, updated_at:
    # the query must select `ticker` (aliased), not a nonexistent canonical_symbol.
    def alias_sql(query, *a, **k):
        if "symbol_aliases" not in query:
            return []
        assert "canonical_symbol" not in query.replace("AS canonical_symbol", "")
        assert "ticker AS canonical_symbol" in query
        return rows(["canonical_symbol"], ("META",))

    with patch("app.routes.watchlist.execute_sql", side_effect=alias_sql):
        body = client.post("/watchlist/validate", json={"ticker": "FB"}).json()
    assert (body["ticker"], body["valid"]) == ("META", True)
