"""A slow, blocking database call in one request must not stall the event loop.

Production runs one uvicorn worker. When `/portfolio` ran its SQL and price fetches inside
an `async def`, every other request (including `/auth/me`) waited behind it. These tests
patch a 1 s blocking `execute_sql` into a heavy route and check that cheap routes called
at the same time still answer promptly.
"""

import asyncio
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

pytestmark = pytest.mark.anyio

SLOW_SECONDS = 1.0
USER_ID = "7b0f8f0e-0b6e-4f5e-9a55-3f1d6b0c2a11"


def _slow_sql(*args, **kwargs):
    time.sleep(SLOW_SECONDS)  # blocking on purpose: stands in for a cold SQL/price fetch
    return []


def _me_row(*args, **kwargs):
    row = MagicMock()
    row._mapping = {"id": USER_ID, "role": "owner", "email": "a@b.co", "full_name": None}
    return [row]


async def _timed(
    client: httpx.AsyncClient, path: str, start: float | None = None, **kwargs
) -> tuple[int, float]:
    """(status, seconds from `start`). Pass `start` from before any await so time spent
    waiting for a blocked loop to run this very coroutine is counted too."""
    start = time.perf_counter() if start is None else start
    resp = await client.get(path, **kwargs)
    return resp.status_code, time.perf_counter() - start


@pytest.mark.parametrize("slow_path", ["/portfolio", "/orders", "/activities", "/trades/recent", "/stocks/RKLB/story"])
async def test_cheap_routes_answer_while_a_heavy_route_blocks(slow_path, monkeypatch):
    # No Authorization header is sent: say so here instead of relying on a developer's .env.
    monkeypatch.setenv("DISABLE_AUTH", "true")
    from app.main import app
    from app.routes.trade_story import clear_story_cache

    clear_story_cache()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    with (
        patch("app.routes.portfolio.execute_sql", side_effect=_slow_sql),
        patch("app.routes.orders.execute_sql", side_effect=_slow_sql),
        patch("app.routes.activities.execute_sql", side_effect=_slow_sql),
        patch("app.routes.trades.execute_sql", side_effect=_slow_sql),
        patch("app.routes.trade_story.execute_sql", side_effect=_slow_sql),
        patch("src.trade_story.prices.execute_sql", side_effect=_slow_sql),
        patch("src.trade_story.trades.execute_sql", side_effect=_slow_sql),
        patch("app.auth.execute_sql", side_effect=_me_row),
        patch("src.db.healthcheck", return_value=True),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            slow = asyncio.create_task(_timed(client, slow_path))
            # Both cheap requests are "sent" 0.1 s in, while the slow one is inside its
            # blocking call. If that call holds the loop, we only get control back (and
            # these start) after it ends, so the elapsed time from here includes the stall.
            sent_at = time.perf_counter() + 0.1
            await asyncio.sleep(0.1)
            health, me = await asyncio.gather(
                _timed(client, "/health", sent_at),
                _timed(client, "/auth/me", sent_at, headers={"X-App-User": USER_ID}),
            )
            slow_status, slow_elapsed = await slow

    assert health[0] == 200 and me[0] == 200
    assert slow_elapsed >= SLOW_SECONDS  # the patched call really blocked that request
    assert health[1] < SLOW_SECONDS / 2, f"/health took {health[1]:.2f}s behind {slow_path}"
    assert me[1] < SLOW_SECONDS / 2, f"/auth/me took {me[1]:.2f}s behind {slow_path}"


async def test_viewer_lookup_does_not_block_the_loop():
    """resolve_viewer's cold role lookup runs in a worker thread."""
    from starlette.requests import Request

    from app import identity

    identity.invalidate_viewer()
    request = Request({"type": "http", "headers": [(b"x-app-user", USER_ID.encode())]})
    row = MagicMock()
    row._mapping = {"role": "owner"}

    def slow_role(*args, **kwargs):
        time.sleep(SLOW_SECONDS)
        return [row]

    with patch("app.identity.execute_sql", side_effect=slow_role):
        lookup = asyncio.create_task(identity.resolve_viewer(request))
        await asyncio.sleep(0.1)
        start = time.perf_counter()
        await asyncio.sleep(0)  # the loop must be free to run this immediately
        assert time.perf_counter() - start < SLOW_SECONDS / 4
        viewer = await lookup
    identity.invalidate_viewer()
    assert viewer.role == "owner"


# --- positions_total_value: single-flight ------------------------------------------------


@pytest.fixture
def total_module():
    from app import portfolio_total

    portfolio_total.clear_total_cache()
    yield portfolio_total
    portfolio_total.clear_total_cache()


def test_concurrent_cold_callers_share_one_computation(total_module):
    calls = []

    def slow_compute(bucket):
        calls.append(bucket)
        time.sleep(0.3)
        return 123.45

    results: list[float] = []
    with patch.object(total_module, "_compute_positions_total", side_effect=slow_compute):
        threads = [
            threading.Thread(target=lambda: results.append(total_module.positions_total_value("swing")))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # Warm: served from the cache, still one computation.
        assert total_module.positions_total_value("swing") == 123.45

    assert results == [123.45] * 8
    assert calls == ["swing"]


def test_different_buckets_do_not_wait_for_each_other(total_module):
    started = threading.Event()
    release = threading.Event()

    def compute(bucket):
        if bucket == "swing":
            started.set()
            release.wait(5)
        return 1.0

    with patch.object(total_module, "_compute_positions_total", side_effect=compute):
        blocked = threading.Thread(target=total_module.positions_total_value, args=("swing",))
        blocked.start()
        assert started.wait(5)
        assert total_module.positions_total_value("day") == 1.0  # not stuck behind "swing"
        release.set()
        blocked.join()


def test_failure_is_not_cached_and_waiters_retry(total_module):
    attempts = []

    def flaky(bucket):
        attempts.append(1)
        time.sleep(0.1)
        if len(attempts) == 1:
            raise RuntimeError("price feed down")
        return 7.0

    outcomes: list[object] = []

    def call():
        try:
            outcomes.append(total_module.positions_total_value(None))
        except RuntimeError as exc:
            outcomes.append(exc)

    with patch.object(total_module, "_compute_positions_total", side_effect=flaky):
        threads = [threading.Thread(target=call) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert total_module.positions_total_value(None) == 7.0  # the error was never cached

    assert sum(isinstance(o, RuntimeError) for o in outcomes) == 1
    assert outcomes.count(7.0) == 2
