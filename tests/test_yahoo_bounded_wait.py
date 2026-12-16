"""The stock page and the watchlist load once, so they give an unknown ticker a bounded moment."""

import time
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import src.market_data_service as mds
from app.main import app
from tests._budget_world import World
from tests.test_request_budget import settle


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("DISABLE_AUTH", "true")
    w = World()
    with w.installed(), ExitStack() as stack:
        for name in ("app.routes.stocks.execute_sql", "app.routes.watchlist.execute_sql"):
            stack.enter_context(patch(name, return_value=[]))
        stack.enter_context(patch("app.routes.stocks.get_latest_close", return_value=100.0))
        stack.enter_context(patch("app.routes.stocks.get_previous_close", return_value=99.0))
        yield w
        w.gate.set()
        settle()


def timed(path):
    started = time.perf_counter()
    resp = TestClient(app).get(path)
    assert resp.status_code == 200, resp.text
    return resp.json(), time.perf_counter() - started


def test_a_new_ticker_has_its_company_and_returns_on_the_first_load(world):
    body, _ = timed("/stocks/NEWCO")
    assert body["companyName"] == "NEWCO" and body["return1wPct"] is not None
    stored, _ = timed("/stocks/EQ00")
    assert stored["return1wPct"] == round((129.9 / 129.4 - 1) * 100, 2)  # stored bars, not Yahoo
    assert ("history", "EQ00") not in world.yahoo


def test_a_hanging_yahoo_costs_the_stock_page_about_a_second_once(world):
    world.gate.clear()
    body, first = timed("/stocks/NEWCO")
    assert body["companyName"] is None and body["latestClosePrice"] == 100.0
    assert first < 2.0
    _, second = timed("/stocks/NEWCO")
    assert second < 0.5


def test_a_stale_yahoo_answer_carries_its_own_time(world, monkeypatch):
    from src import swr_cache

    offset = [0.0]
    real = time.monotonic
    monkeypatch.setattr(swr_cache, "time", MagicMock(monotonic=lambda: real() + offset[0]))
    fresh, _ = timed("/stocks/NEWCO")
    fetched = mds._company_cache._entries["NEWCO"].fetched_at
    assert fresh["lastUpdated"] > fetched.replace(tzinfo=None).isoformat()
    offset[0] = 25 * 3600.0  # company info is past its day
    world.gate.clear()
    stale, _ = timed("/stocks/NEWCO")
    assert stale["companyName"] == "NEWCO"
    assert stale["lastUpdated"] == fetched.replace(tzinfo=None).isoformat() + "Z"


def test_the_watchlist_gives_a_new_ticker_a_moment_and_no_more(world):
    body, _ = timed("/watchlist?tickers=NEWCO")
    assert [i["symbol"] for i in body["items"]] == ["NEWCO"] and body["items"][0]["changePercent"] == 25.0
    world.gate.clear()
    body, took = timed("/watchlist?tickers=NEWCO,OTHER")
    assert [i["symbol"] for i in body["items"]] == ["NEWCO"] and took < 2.5
