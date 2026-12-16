"""What a dashboard request may cost with 30 holdings, and that Yahoo never holds one up."""

import time

import pytest
from fastapi.testclient import TestClient

from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app
from tests._budget_world import CRYPTO, HELD, NO_BARS, World

NOT_STORED = {"BTC-USD", "SOL-USD", NO_BARS}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("DISABLE_AUTH", "true")
    w = World()
    with w.installed():
        yield w
        w.gate.set()
        settle()


@pytest.fixture
def client(world):
    return TestClient(app)


def settle(timeout=10.0):
    """Wait for the background fetches to finish."""
    from src.swr_cache import _all_caches

    end = time.perf_counter() + timeout
    while any(c._jobs for c in list(_all_caches)):
        assert time.perf_counter() < end, "background fetch did not finish"
        time.sleep(0.005)


def get(client, path):
    def call():
        resp = client.get(path)
        assert resp.status_code == 200, resp.text
        return resp.json()

    return call


@pytest.mark.parametrize(
    ("path", "cold", "warm"),
    [
        ("/portfolio", 8, 4),
        ("/portfolio/movers", 4, 1),
        ("/portfolio/return-series?period=3M", 4, 1),
        ("/portfolio/sparklines?period=1M", 4, 1),
    ],
)
def test_queries_do_not_grow_with_holdings(world, client, path, cold, warm):
    assert len(HELD) == 30
    _, queries, _ = world.spent(get(client, path))
    assert queries == cold
    settle()
    world.yahoo.clear()
    _, queries, _ = world.spent(get(client, path))
    assert queries == warm
    settle()
    assert world.yahoo == []  # nothing in the background either


def test_yahoo_is_asked_only_about_what_is_not_stored(world, client):
    get(client, "/portfolio")()
    settle()
    assert {symbol for _, symbol in world.yahoo} == NOT_STORED
    assert len(world.yahoo) == 2 * len(NOT_STORED)  # a quote and a history each, once


def test_portfolio_does_not_wait_for_yahoo_and_has_its_numbers_next_time(world, client):
    world.gate.clear()
    started = time.perf_counter()
    first = {p["symbol"]: p for p in get(client, "/portfolio")()["positions"]}
    assert time.perf_counter() - started < 1.0
    assert first["EQ00"]["weekChangePct"] is not None  # stored bars need no Yahoo
    for symbol in (*CRYPTO, NO_BARS):
        assert first[symbol]["weekChangePct"] is None
        assert first[symbol]["currentPrice"] == 105.0
    assert first["BTC"]["dayChangePercent"] is None

    for _ in range(5):  # a hanging Yahoo is not asked again by every poll
        get(client, "/portfolio")()
    assert len(world.yahoo) == 2

    world.gate.set()
    settle()
    later = {p["symbol"]: p for p in get(client, "/portfolio")()["positions"]}
    assert later["BTC"]["dayChangePercent"] == 25.0
    assert all(later[s]["weekChangePct"] is not None for s in HELD)


@pytest.mark.parametrize("path", ["/portfolio", "/portfolio/movers"])
def test_a_failing_yahoo_costs_the_response_nothing(world, client, path):
    world.down = True  # every call raises, and is retried with 1 s and 2 s sleeps
    started = time.perf_counter()
    get(client, path)()
    get(client, path)()
    assert time.perf_counter() - started < 1.0


def test_return_series_waits_for_unknown_crypto_history_once_at_most(world, client):
    world.gate.clear()
    started = time.perf_counter()
    without = get(client, "/portfolio/return-series?period=3M")()
    first = time.perf_counter() - started
    assert 0.9 < first < 2.0
    assert without["missing"] == ["BTC", NO_BARS, "SOL"]
    started = time.perf_counter()
    get(client, "/portfolio/return-series?period=1M")()
    assert time.perf_counter() - started < 0.5  # the same hanging fetch is not waited for again

    world.gate.set()
    settle()
    complete = get(client, "/portfolio/return-series?period=3M")()
    assert complete["periodReturnPct"] != without["periodReturnPct"]
    assert complete["missing"] == [NO_BARS]


def test_the_owners_cached_numbers_never_reach_a_guest(world, client):
    viewer = {"now": OWNER_VIEWER}
    app.dependency_overrides[resolve_viewer] = lambda: viewer["now"]
    owner = get(client, "/portfolio")()
    settle()
    viewer["now"] = Viewer("g", "guest")
    guest = get(client, "/portfolio")()
    assert owner["summary"]["totalValue"] and owner["positions"][0]["equity"]
    assert guest["summary"]["totalValue"] is None
    assert all(p["equity"] is None and p["quantity"] is None for p in guest["positions"])


def test_the_caches_hold_no_holdings(world, client):
    """Market data only, so no cache entry can outlive a demotion."""
    from src.swr_cache import _all_caches

    get(client, "/portfolio")()
    get(client, "/portfolio/return-series")()
    settle()
    names = {c.name for c in _all_caches if c._entries}
    assert names <= {
        "last two bars", "close history", "stock splits", "stored returns", "quotes", "return metrics",
        "crypto history", "company info",
    }
