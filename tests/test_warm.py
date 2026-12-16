"""Startup warm-up: fills the caches off the request path and never holds the server up."""

import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import warm
from app.main import app
from tests._budget_world import World
from tests.test_request_budget import get, settle

REAL_START = warm.start  # conftest replaces it with a no-op


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("DISABLE_AUTH", "true")
    w = World()
    with w.installed():
        yield w
        w.gate.set()
        settle()


def test_after_the_warm_up_the_first_page_is_a_warm_one(world):
    warm.warm_caches()
    settle()
    client = TestClient(app)
    world.yahoo.clear()
    body, queries, _ = world.spent(get(client, "/portfolio"))
    assert queries == 4
    get(client, "/portfolio/return-series?period=ALL")()
    settle()
    assert world.yahoo == []
    assert all(p["weekChangePct"] is not None for p in body["positions"])
    assert next(p for p in body["positions"] if p["symbol"] == "BTC")["dayChangePercent"] == 25.0


def test_health_answers_while_the_warm_up_hangs(world, monkeypatch):
    monkeypatch.setattr(warm, "start", REAL_START)
    world.gate.clear()
    started = time.perf_counter()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert time.perf_counter() - started < 5
        started = time.perf_counter()
        get(client, "/portfolio")()  # and a request joins the running fetches instead of waiting
        assert time.perf_counter() - started < 1.5
        world.gate.set()


def test_a_failing_warm_up_is_only_logged():
    with patch("app.warm.execute_sql", side_effect=RuntimeError("db down")):
        warm.warm_caches()


def test_the_thread_does_not_keep_the_process_alive():
    done = threading.Event()
    with patch("app.warm.warm_caches", side_effect=done.set):
        thread = REAL_START()
        assert thread.daemon and done.wait(5)
