"""Guest-view fix wave (11/17): quotes, ideas, float helpers, total cache, tickers, cache headers."""

from __future__ import annotations

import logging
import math
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app


@pytest.fixture
def as_role():
    saved = dict(app.dependency_overrides)

    def call(role, url, patches):
        viewer = OWNER_VIEWER if role == "owner" else Viewer("u", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        app.dependency_overrides[require_api_key] = lambda: None
        with ExitStack() as stack:
            for target, kwargs in patches:
                stack.enter_context(patch(target, **kwargs))
            return TestClient(app).get(url)

    yield call
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


# ---------------------------------------------------------------- 1. quotes

QUOTE_ROW = {
    "id": 5, "video_id": "v1", "video_url": "https://y/v1", "video_title": "T", "channel_name": "C",
    "channel_url": None, "quote_text": "buy the dip", "start_seconds": 10, "end_seconds": 20,
    "person_id": 77, "category_slug": "macro", "ticker": "NVDA", "stock_thesis_profile_id": None,
    "thesis_note": "SECRET-THESIS", "tags": ["a"], "notes": "SECRET-NOTE", "status": "active",
    "saved_at": "2026-11-01", "updated_at": "2026-11-02", "person_name": "Public Speaker",
    "category_label": "Macro",
}


class _Calls(list):
    pass


def _quote_sql(calls):
    def fake(query, params=None, fetch_results=False, **_):
        calls.append((" ".join(query.split()), dict(params or {})))
        return [dict(QUOTE_ROW)]

    return fake


@pytest.mark.parametrize("url", ["/quotes", "/quotes/5"])
@pytest.mark.parametrize("role", ["guest", "family"])
def test_quotes_hide_person_id_and_private_notes_but_keep_speaker(as_role, url, role):
    calls = _Calls()
    resp = as_role(role, url, [("app.routes.videos.execute_sql", {"side_effect": _quote_sql(calls)})])
    assert resp.status_code == 200
    q = resp.json()["quotes"][0] if url == "/quotes" else resp.json()
    assert q["personId"] is None and q["notes"] is None and q["thesisNote"] is None
    assert q["personName"] == "Public Speaker"  # the speaker of a public video
    assert q["quoteText"] == "buy the dip"
    assert "SECRET" not in resp.text


@pytest.mark.parametrize("url", ["/quotes", "/quotes/5"])
def test_quotes_owner_unchanged(as_role, url):
    resp = as_role("owner", url, [("app.routes.videos.execute_sql", {"side_effect": _quote_sql(_Calls())})])
    q = resp.json()["quotes"][0] if url == "/quotes" else resp.json()
    assert q["personId"] == 77 and q["notes"] == "SECRET-NOTE" and q["thesisNote"] == "SECRET-THESIS"


def test_quotes_list_forces_active_for_non_owners_only(as_role):
    for role, expected in (("guest", "active"), ("family", "active"), ("owner", "archived")):
        calls = _Calls()
        as_role(role, "/quotes?status=archived", [("app.routes.videos.execute_sql", {"side_effect": _quote_sql(calls)})])
        assert calls[0][1]["status"] == expected, role


def test_quote_by_id_is_active_only_for_non_owners(as_role):
    calls = _Calls()
    as_role("guest", "/quotes/5", [("app.routes.videos.execute_sql", {"side_effect": _quote_sql(calls)})])
    assert "vq.status = 'active'" in calls[0][0]
    calls = _Calls()
    as_role("owner", "/quotes/5", [("app.routes.videos.execute_sql", {"side_effect": _quote_sql(calls)})])
    assert "status" not in calls[0][0].split("WHERE")[1]


# ---------------------------------------------------------------- 2. ideas

IDEA_ROW = {
    "id": "11111111-1111-4111-8111-111111111111", "symbol": "NVDA", "symbols": ["NVDA"], "content": "note",
    "source": "manual", "status": "draft", "tags": [], "origin_message_id": None, "title": None,
    "source_url": None, "source_created_at": None, "author": "handle", "author_id": "999",
    "platform_message_id": "SECRET-PLAT", "thread_key": "SECRET-THREAD", "source_metadata": {"k": "SECRET-META"},
    "review_status": "reviewed", "review_notes": "SECRET-REVIEW", "attributed_person_id": None,
    "attribution_kind": "self", "filing_type": None, "filing_period": None, "institution_name": None,
    "content_hash": "h", "created_at": "2026-11-01", "updated_at": "2026-11-01", "cnt": 1,
}


def _idea_sql(calls, rows=1):
    def fake(query, params=None, fetch_results=False, **_):
        flat = " ".join(query.split())
        calls.append((flat, dict(params or {})))
        if "COUNT(*)" in flat:
            return [{"cnt": rows}]
        return [dict(IDEA_ROW)] * rows

    return fake


GUEST_SRC = "source IN ('manual', 'discord')"


@pytest.mark.parametrize("url", ["/ideas", "/ideas/timeline"])
@pytest.mark.parametrize("role", ["guest", "family"])
def test_ideas_non_owner_sql_is_source_restricted_and_ignores_thread_key(as_role, url, role):
    calls = _Calls()
    resp = as_role(role, f"{url}?thread_key=SECRET-THREAD", [("app.routes.ideas.execute_sql", {"side_effect": _idea_sql(calls)})])
    assert resp.status_code == 200
    assert calls and all(GUEST_SRC in sql for sql, _ in calls)  # count query and page query alike
    assert all("thread_key" not in sql.split("WHERE")[1].split("ORDER")[0] for sql, _ in calls if "WHERE" in sql)
    assert all("thread_key" not in p for _, p in calls)
    idea = resp.json()["ideas"][0]
    for field in ("reviewNotes", "threadKey", "platformMessageId", "authorId"):
        assert idea[field] is None, field
    assert idea["sourceMetadata"] in (None, {})
    assert "SECRET" not in resp.text


@pytest.mark.parametrize("url", ["/ideas", "/ideas/timeline"])
def test_ideas_owner_keeps_everything_and_the_thread_filter(as_role, url):
    calls = _Calls()
    resp = as_role("owner", f"{url}?thread_key=T1", [("app.routes.ideas.execute_sql", {"side_effect": _idea_sql(calls)})])
    assert all(GUEST_SRC not in sql for sql, _ in calls)
    assert any(p.get("thread_key") == "T1" for _, p in calls)
    idea = resp.json()["ideas"][0]
    assert idea["reviewNotes"] == "SECRET-REVIEW" and idea["threadKey"] == "SECRET-THREAD"
    assert idea["platformMessageId"] == "SECRET-PLAT" and idea["sourceMetadata"] == {"k": "SECRET-META"}


def test_idea_context_404s_for_a_guest_when_the_idea_is_not_listable(as_role):
    iid = IDEA_ROW["id"]
    calls = _Calls()

    def empty(query, params=None, fetch_results=False, **_):
        calls.append(" ".join(query.split()))
        return []

    resp = as_role("guest", f"/ideas/{iid}/context", [("app.routes.ideas.execute_sql", {"side_effect": empty})])
    assert resp.status_code == 404
    assert GUEST_SRC in calls[0]
    calls.clear()
    as_role("owner", f"/ideas/{iid}/context", [("app.routes.ideas.execute_sql", {"side_effect": empty})])
    assert GUEST_SRC not in calls[0]


def test_idea_context_nulls_private_idea_fields_for_a_guest(as_role):
    iid = IDEA_ROW["id"]

    def fake(query, params=None, fetch_results=False, **_):
        return [dict(IDEA_ROW)]

    resp = as_role("guest", f"/ideas/{iid}/context", [("app.routes.ideas.execute_sql", {"side_effect": fake})])
    assert resp.status_code == 200
    assert "SECRET" not in resp.text


# ---------------------------------------------------------------- 3. float helpers


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_r2n_r4n_return_none_for_non_finite(bad):
    from app.routes.portfolio import r2, r2n, r4, r4n

    assert r2n(bad) is None and r4n(bad) is None
    assert r2(bad) == 0.0 and r4(bad) == 0.0


def test_r2n_still_rounds_and_keeps_none_and_zero():
    from app.routes.portfolio import r2n, r4n

    assert r2n(1.2349) == 1.23 and r4n(1.23456) == 1.2346
    assert r2n(None) is None and r2n(0) == 0.0 and r2n("3.456") == 3.46
    assert r2n("junk") is None


def test_portfolio_survives_a_nan_week_return(monkeypatch):
    from app.routes.portfolio import r2n

    assert r2n({"return1w": math.nan}["return1w"]) is None


# ---------------------------------------------------------------- 4. total cache and need


def test_positions_total_is_cached_per_bucket_and_expires(monkeypatch):
    import app.portfolio_total as pt

    calls = []
    monkeypatch.setattr(pt, "_compute_positions_total", lambda b: calls.append(b) or 100.0 + len(calls))
    clock = [1000.0]
    monkeypatch.setattr(pt.time, "monotonic", lambda: clock[0])
    assert pt.positions_total_value(None) == 101.0
    assert pt.positions_total_value(None) == 101.0  # hit
    assert pt.positions_total_value("long_term") == 102.0  # another bucket
    assert calls == [None, "long_term"]
    clock[0] += pt.TOTAL_CACHE_TTL + 1
    assert pt.positions_total_value(None) == 103.0  # expired
    pt.clear_total_cache()
    assert pt.positions_total_value(None) == 104.0


def test_positions_total_does_not_cache_a_failure(monkeypatch):
    import app.portfolio_total as pt

    def boom(_b):
        raise RuntimeError("prices down")

    monkeypatch.setattr(pt, "_compute_positions_total", boom)
    with pytest.raises(RuntimeError):
        pt.positions_total_value(None)
    monkeypatch.setattr(pt, "_compute_positions_total", lambda b: 5.0)
    assert pt.positions_total_value(None) == 5.0


def test_needs_total_only_for_rows_that_get_a_percentage():
    from app.portfolio_total import needs_total

    assert not needs_total([])
    assert not needs_total([(4.4, "DIVIDEND"), (9.9, "REI"), (None, "BUY"), (0, "BUY")])
    assert needs_total([(4.4, "DIVIDEND"), (50.0, "BUY")])


def test_activities_skips_the_total_when_no_row_needs_it(as_role):
    rows = [{"id": "d", "account_id": "a", "activity_type": "DIVIDEND", "trade_date": "2026-11-01",
             "amount": 4.0, "price": None, "units": None, "symbol": "NVDA", "description": None,
             "currency": "USD", "fee": 0, "fx_rate": None, "institution": None, "option_type": None,
             "cnt": 1, "settlement_date": None}]

    def fake(query, params=None, fetch_results=False, **_):
        return [{"cnt": 1}] if "COUNT(*)" in query else rows

    with patch("app.routes.activities.positions_total_value", return_value=1000.0) as total:
        resp = as_role("owner", "/activities", [("app.routes.activities.execute_sql", {"side_effect": fake})])
        assert resp.status_code == 200 and total.call_count == 0
        rows[0]["activity_type"] = "BUY"
        resp = as_role("owner", "/activities", [("app.routes.activities.execute_sql", {"side_effect": fake})])
        assert total.call_count == 1
        assert resp.json()["activities"][0]["tradePct"] == 0.4


def test_pick_price_fallback_logs_at_debug_not_info(caplog):
    from app.portfolio_total import pick_price

    with caplog.at_level(logging.DEBUG, logger="app.portfolio_total"):
        pick_price("NVDA", 10.0, 12.0, None, None)
        pick_price("NVDA", 10.0, 0.0, None, 13.0)
    levels = {r.levelno for r in caplog.records}
    assert levels == {logging.DEBUG}


# ---------------------------------------------------------------- 5. tickers


@pytest.mark.parametrize("raw,expected", [
    ("nvda", "NVDA"), ("BRK.B", "BRK.B"), ("BRK-B", "BRK-B"), ("btc-usd", "BTC-USD"),
    (" aapl ", "AAPL"), ("0700", "0700"),
])
def test_validate_ticker_accepts_real_symbols(raw, expected):
    from app.routes.stocks import _validate_ticker

    assert _validate_ticker(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "A B", "AAPL;DROP", "../etc", "NVDA/..", "A--B", "-A", ".A", "BRK.", "TOOLONGSYMBOLXX", "A.B.C",
    "AB$", "a%20b", "BRK.BBBBBB",
])
def test_validate_ticker_rejects_junk(raw):
    from fastapi import HTTPException

    from app.routes.stocks import _validate_ticker

    with pytest.raises(HTTPException) as e:
        _validate_ticker(raw)
    assert e.value.status_code == 400


# ---------------------------------------------------------------- 7. profiles queue


@pytest.mark.parametrize("role,hidden", [("guest", True), ("family", True), ("owner", False)])
def test_profiles_queue_changed_flag_uses_the_guest_activity_filter(as_role, role, hidden):
    seen = []

    def fake(query, params=None, fetch_results=False, **_):
        seen.append((" ".join(query.split()), dict(params or {})))
        return []

    resp = as_role(role, "/profiles?queue=1", [("app.routes.profiles.execute_sql", {"side_effect": fake})])
    assert resp.status_code == 200
    sql, params = seen[0]
    exists = sql.split("EXISTS (")[1].split(") AS changed")[0]
    assert ("UPPER(a.activity_type) IN" in exists) is hidden
    assert ("optdesc_0" in params) is hidden


# ---------------------------------------------------------------- 8. opaque_id


def test_opaque_id_refuses_to_run_unkeyed_in_production(monkeypatch):
    from app.privacy import opaque_id

    monkeypatch.delenv("API_SECRET_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(RuntimeError):
        opaque_id("acct-1")
    monkeypatch.setenv("API_SECRET_KEY", "k")
    assert opaque_id("acct-1").startswith("x")
    assert opaque_id(None) is None


@pytest.mark.parametrize("env", ["development", "test", ""])
def test_opaque_id_unkeyed_still_works_outside_production(monkeypatch, env):
    from app.privacy import opaque_id

    monkeypatch.delenv("API_SECRET_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", env)
    assert opaque_id("acct-1") == opaque_id("acct-1")

