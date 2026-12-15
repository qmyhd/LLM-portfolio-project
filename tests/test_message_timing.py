"""Discord-derived screens window and order messages by post time, not import time.

`discord_messages."timestamp"` is text holding the Discord ISO time; `created_at` is when the
row was imported. Every window, ordering and "when it was said" value must use the former.
"""

from __future__ import annotations

import re
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, resolve_viewer
from app.main import app

POSTED = '"timestamp"::timestamptz'
IMPORT_TIME = re.compile(r"\b(?:dm|m)\.created_at\b")
WHERE_OR_ORDER_IMPORT = re.compile(
    r"(?:WHERE|ORDER\s+BY|AND)\b[^;]*?(?<![\w.])(?:(?:dm|m)\.)?created_at\b", re.DOTALL | re.IGNORECASE
)


def _client_call(method, url, **kw):
    def call():
        return getattr(TestClient(app, raise_server_exceptions=False), method)(url, **kw)

    return call


def _stock_profile():
    with patch("app.routes.stocks.get_return_metrics_batch", return_value={}):  # its own SQL module
        _client_call("get", "/stocks/NVDA")()


def _orchestrator():
    from src.analysis.orchestrator import _assemble_input

    with ExitStack() as stack:  # no network: the providers return nothing
        stack.enter_context(patch("src.price_service.get_ohlcv", return_value=None))
        stack.enter_context(patch("src.openbb_service.get_fundamentals", return_value=None))
        stack.enter_context(patch("src.openbb_service.get_company_news", return_value=[]))
        try:
            _assemble_input("NVDA")
        except Exception:
            pass


def _orders_view():
    from datetime import datetime, timezone

    from src.bot.formatting.orders_view import get_nearest_idea

    get_nearest_idea("NVDA", datetime(2026, 11, 10, tzinfo=timezone.utc))


def _profiles_digest():
    from app.routes.profiles import _ideas_digest

    _ideas_digest("NVDA")


# (module whose execute_sql is patched, label, callable that reaches the query)
CASES = [
    ("app.routes.sentiment", "summary", _client_call("get", "/sentiment/summary?ticker=NVDA&window=30d")),
    ("app.routes.sentiment", "messages", _client_call("get", "/sentiment/messages?ticker=NVDA")),
    ("app.routes.sentiment", "feed", _client_call("get", "/sentiment/feed?days=30")),
    ("app.routes.sentiment", "reparse", _client_call("post", "/sentiment/reparse", json={"resetStatuses": ["skipped"], "sinceDays": 7})),
    ("app.routes.stocks", "profile", _stock_profile),
    ("app.routes.stocks", "ideas", _client_call("get", "/stocks/NVDA/ideas")),
    ("src.analysis.orchestrator", "orchestrator", _orchestrator),
    ("app.routes.people", "unmatched", _client_call("get", "/identities/unmatched")),
    ("app.routes.profiles", "digest", _profiles_digest),
    ("app.routes.ideas", "discord-parsed", _client_call("get", "/ideas/discord-parsed")),
    ("src.db", "orders_view", _orders_view),
    ("app.routes.chat", "chat", _client_call("post", "/stocks/NVDA/chat", json={"message": "hi"})),
]


@pytest.mark.parametrize("module,label,call", CASES, ids=[c[1] for c in CASES])
def test_no_window_uses_import_time(module, label, call):
    seen: list[str] = []

    def fake(query, params=None, fetch_results=False, **kw):
        seen.append(" ".join(str(query).split()))
        return [(1,)] if ("FROM symbols" in str(query) or "COUNT(*) FROM discord_parsed_ideas" in str(query)) else []

    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: OWNER_VIEWER
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        with ExitStack() as stack:
            stack.enter_context(patch(f"{module}.execute_sql", side_effect=fake))
            for name in ("app.routes.stocks.positions_total_value", "app.routes.stocks.get_latest_close",
                         "app.routes.stocks.get_previous_close", "app.routes.chat.get_latest_close"):
                try:
                    stack.enter_context(patch(name, return_value=None))
                except (AttributeError, ModuleNotFoundError):
                    pass
            call()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)

    msg_queries = [q for q in seen if "discord_messages" in q]
    assert msg_queries, f"{label}: no query on discord_messages was captured"
    joined = "\n".join(msg_queries)
    assert POSTED in joined, f"{label}: post time is not used"
    for q in msg_queries:
        assert not IMPORT_TIME.search(q), f"{label}: dm/m.created_at in: {q[:200]}"
        assert not WHERE_OR_ORDER_IMPORT.search(re.sub(r'AS created_at', 'AS posted', q)), (
            f"{label}: created_at in WHERE/ORDER BY: {q[:200]}"
        )
