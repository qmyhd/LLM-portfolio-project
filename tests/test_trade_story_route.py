"""GET /stocks/{ticker}/story: payload shape, per-viewer redaction, cache isolation.

`execute_sql` is patched at every module that imported it; no database is touched.
"""

import threading
import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.routes import trade_story as ts

SYMBOL = "RKLB"


def _rows(data):
    return [SimpleNamespace(_mapping=m) for m in data]


def _bars():
    out, d, i = [], date(2026, 1, 5), 0
    while len(out) < 120:
        if d.weekday() < 5:
            c = 10.0 + i * 0.1
            out.append({"date": d, "high": c + 0.2, "low": c - 0.2, "close": c})
            i += 1
        d += timedelta(days=1)
    return out


def _dt(y, m, d, h=15, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


BUY = {
    "id": "b1", "account_id": "A1", "executed_at": _dt(2026, 2, 2), "action": "BUY",
    "quantity": 10.0, "price": 12.0,
}
SELL = {
    "id": "s1", "account_id": "A1", "executed_at": _dt(2026, 3, 2), "action": "SELL",
    "quantity": 4.0, "price": 14.0,
}
UNPRICED = {
    "id": "b2", "account_id": "A1", "executed_at": _dt(2026, 2, 10), "action": "BUY",
    "quantity": 1.0, "price": None,
}


def _note(mid, posted, kind="self", channel="🫰・trading-picks", content="$RKLB looks good"):
    return {
        "message_id": mid, "channel": channel, "content": content, "posted_at": posted,
        "attribution_kind": kind,
    }


def _call(cid, mid, kind, source="parser_v1", **kw):
    row = {
        "id": cid, "message_id": mid, "kind": kind, "dir": None, "low": None, "high": None,
        "value": None, "horizon": None, "label": kind, "source": source, "confidence": None,
        "idea_id": None, "posted_at": _dt(2026, 1, 20, 21, 0),
    }
    row.update(kw)
    return row


class FakeDb:
    def __init__(self):
        self.bars = _bars()
        self.splits = []
        self.orders = [BUY, UNPRICED, SELL]
        self.notes = [
            _note("n1", _dt(2026, 1, 20, 21, 0)),
            _note("n2", _dt(2026, 1, 25, 21, 0), kind="external_person"),
            _note("n3", _dt(2026, 1, 28, 21, 0), channel="technical-tuesday"),
        ]
        self.calls = [
            _call(1, "n1", "target", value=12.0),
            _call(2, "n1", "direction", dir=1),
            _call(3, "n2", "direction", dir=1, posted_at=_dt(2026, 1, 25, 21, 0)),
            _call(4, "n3", "direction", dir=1, posted_at=_dt(2026, 1, 28, 21, 0)),
            _call(5, "n3", "support", source="owner", low=10.5, posted_at=_dt(2026, 1, 28, 21, 0)),
        ]
        self.min_usd = "5"
        self.queries: list[tuple[str, dict]] = []

    def __call__(self, sql, params=None, fetch_results=False, **_):
        s = " ".join(str(sql).split())
        self.queries.append((s, params or {}))
        if "FROM ohlcv_daily" in s:
            return _rows(self.bars)
        if "FROM stock_splits" in s:
            return _rows(self.splits)
        if "FROM orders o" in s:
            return _rows(self.orders)
        if "FROM owner_settings" in s:
            return _rows([{"value": self.min_usd}]) if self.min_usd is not None else []
        if "FROM discord_parsed_ideas" in s:
            return _rows(self.notes)
        if "FROM trade_calls" in s:
            return _rows(self.calls)
        raise AssertionError(f"unexpected SQL: {s[:120]}")


@pytest.fixture
def db():
    fake = FakeDb()
    ts.clear_story_cache()
    with (
        patch.object(ts, "execute_sql", fake),
        patch("src.trade_story.prices.execute_sql", fake),
        patch("src.trade_story.trades.execute_sql", fake),
    ):
        yield fake
    ts.clear_story_cache()


@pytest.fixture
def client_as():
    from app.main import app

    saved = dict(app.dependency_overrides)

    def make(role: str) -> TestClient:
        viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        app.dependency_overrides[require_api_key] = lambda: None
        return TestClient(app, raise_server_exceptions=True)

    yield make
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def _story(client_as, role="owner", path=f"/stocks/{SYMBOL}/story"):
    r = client_as(role).get(path)
    assert r.status_code == 200, r.text
    return r.json()


def test_owner_sees_usd_and_quantity(db, client_as):
    s = _story(client_as)
    assert s["symbol"] == SYMBOL
    assert s["minUsd"] == 5.0
    buy, sell = s["trades"]
    assert (buy["id"], buy["usd"], buy["quantity"], buy["price"]) == ("b1", 120.0, 10.0, 12.0)
    assert (sell["id"], sell["usd"], sell["quantity"]) == ("s1", 56.0, 4.0)
    assert sell["lots"] == [
        {"buyOrderId": "b1", "buyDate": "2026-02-02", "buyPrice": 12.0, "quantity": 4.0}
    ]
    assert sell["lotUnknown"] is False
    assert sell["lotReturn"] == pytest.approx(14.0 / 12.0 - 1)
    assert s["bars"][0] == {"d": "2026-01-05", "c": 10.0, "h": 10.2, "l": 9.8}
    assert s["asOf"] == s["bars"][-1]["d"]
    assert s["unpricedCount"] == 1  # the unpriced buy is a lot but not a trade
    assert [t["id"] for t in s["trades"]] == ["b1", "s1"]


def test_buy_has_outcome_strip_and_default_note(db, client_as):
    buy = _story(client_as)["trades"][0]
    assert [c["label"] for c in buy["checkpoints"]] == ["1 week", "1 month", "3 months"]
    assert buy["checkpoints"][0]["ret"] is not None
    assert buy["today"]["label"] == "today" and buy["today"]["ret"] is not None
    assert buy["rangePosition"] is not None
    assert buy["defaultNoteId"] == "n3"  # latest scored own note before the fill


@pytest.mark.parametrize("role", ["guest", "family"])
def test_guest_and_family_get_nulls_for_private_fields(db, client_as, role):
    s = _story(client_as, role)
    assert s["minUsd"] is None
    assert len(s["trades"]) == 2
    for t in s["trades"]:
        assert t["usd"] is None and t["quantity"] is None
        assert all(lot["quantity"] is None for lot in t["lots"])
        assert t["price"] > 0  # per-share, public
    assert s["trades"][1]["lots"][0]["buyPrice"] == 12.0
    assert s["trades"][1]["lotReturn"] is not None
    raw = str(s)
    assert "120.0" not in raw and "56.0" not in raw


def test_story_for_symbol_without_bars(db, client_as):
    db.bars = []
    s = _story(client_as)
    assert s["bars"] == [] and s["asOf"] is None and s["gaps"] == []
    assert len(s["trades"]) == 2
    assert s["trades"][0]["checkpoints"][0]["why"] == "no price data"
    assert s["trades"][0]["today"]["ret"] is None
    assert all(n["refDate"] is None for n in s["notes"])


def test_unknown_symbol_is_200_with_empty_lists(db, client_as):
    db.bars, db.orders, db.notes, db.calls = [], [], [], []
    s = _story(client_as, "guest", "/stocks/ZZZZ/story")
    assert s["symbol"] == "ZZZZ"
    assert s["bars"] == s["trades"] == s["notes"] == s["gaps"] == []
    assert s["asOf"] is None and s["unpricedCount"] == 0


def test_cache_does_not_cross_viewers(db, client_as):
    owner = _story(client_as, "owner")
    assert owner["trades"][0]["usd"] == 120.0
    guest = _story(client_as, "guest")  # inside the TTL
    assert guest["trades"][0]["usd"] is None and guest["minUsd"] is None
    assert guest["trades"][0]["quantity"] is None
    n = len(db.queries)
    # and the other way round, plus each class is served from its own cache entry
    assert _story(client_as, "owner")["trades"][0]["usd"] == 120.0
    assert _story(client_as, "family")["trades"][0]["usd"] is None
    assert len(db.queries) == n


def test_guest_first_then_owner_still_sees_money(db, client_as):
    assert _story(client_as, "guest")["trades"][0]["usd"] is None
    assert _story(client_as, "owner")["trades"][0]["usd"] == 120.0


def test_cache_is_keyed_by_bucket(db, client_as):
    _story(client_as, "owner")
    _story(client_as, "owner", f"/stocks/{SYMBOL}/story?bucket=swing")
    order_queries = [p for q, p in db.queries if "FROM orders o" in q]
    assert len(order_queries) == 2 and order_queries[1].get("bucket") == "swing"


def test_cache_expires(db, client_as, monkeypatch):
    _story(client_as, "owner")
    n = len(db.queries)
    real = time.monotonic
    monkeypatch.setattr(ts.time, "monotonic", lambda: real() + ts.STORY_TTL + 1)
    _story(client_as, "owner")
    assert len(db.queries) > n


def test_cache_holds_only_redacted_payloads(db, client_as):
    _story(client_as, "guest")
    for (_, _, sees_money), (_, payload) in ts._cache.items():
        assert sees_money is False
        assert all(t.usd is None and t.quantity is None for t in payload.trades)
        assert payload.minUsd is None


def test_single_flight_computes_once(db, client_as):
    calls = []
    real = ts.build_story

    def slow(*a, **k):
        calls.append(1)
        time.sleep(0.2)
        return real(*a, **k)

    results = []
    with patch.object(ts, "build_story", slow):
        def hit():
            results.append(client_as("guest").get(f"/stocks/{SYMBOL}/story").status_code)

        threads = [threading.Thread(target=hit) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert results == [200] * 4 and len(calls) == 1


def test_relayed_note_has_self_false_and_no_claims(db, client_as):
    notes = {n["id"]: n for n in _story(client_as)["notes"]}
    assert notes["n2"]["self"] is False and notes["n2"]["claims"] == []
    assert notes["n1"]["self"] is True and notes["n1"]["claims"]
    assert notes["n2"]["id"] not in {  # a relayed note is never a trade's default note
        t["defaultNoteId"] for t in _story(client_as)["trades"]
    }


def test_owner_edit_replaces_parser_claims(db, client_as):
    notes = {n["id"]: n for n in _story(client_as)["notes"]}
    assert [(c["id"], c["source"], c["kind"]) for c in notes["n3"]["claims"]] == [
        (5, "owner", "support")
    ]
    assert sorted(c["id"] for c in notes["n1"]["claims"]) == [1, 2]  # parser claims stay


def test_claim_fields_and_note_reference_close(db, client_as):
    n1 = {n["id"]: n for n in _story(client_as)["notes"]}["n1"]
    assert n1["channel"] == "#trading-picks"
    assert n1["postedAt"].startswith("2026-01-20T21:00")
    assert n1["refDate"] == "2026-01-20"  # after the 4 PM ET close, so that day's close
    assert n1["refClose"] is not None
    target = next(c for c in n1["claims"] if c["kind"] == "target")
    assert target["value"] == 12.0 and target["verdict"] == "right"
    assert target["hitDate"] is not None and target["line"].startswith("Reached $12.00")
    direction = next(c for c in n1["claims"] if c["kind"] == "direction")
    assert [c["label"] for c in direction["checkpoints"]] == ["1 day", "1 week", "1 month", "3 months"]


def test_note_without_bars_scores_unscoreable(db, client_as):
    db.bars = []
    n1 = {n["id"]: n for n in _story(client_as)["notes"]}["n1"]
    assert {c["verdict"] for c in n1["claims"]} == {"unscoreable"}


def test_unknown_claim_kind_is_skipped(db, client_as):
    db.calls.append(_call(9, "n1", "mystery"))
    n1 = {n["id"]: n for n in _story(client_as)["notes"]}["n1"]
    assert 9 not in [c["id"] for c in n1["claims"]]


@pytest.mark.parametrize("raw", ["%24rklb", "rklb", "$RKLB", "%24RKLB"])
def test_ticker_normalised(db, client_as, raw):
    s = _story(client_as, path=f"/stocks/{raw}/story")
    assert s["symbol"] == "RKLB"
    assert all(p.get("symbol") == "RKLB" for _, p in db.queries if "symbol" in p)


def test_invalid_ticker_and_bucket_are_400(db, client_as):
    assert client_as("guest").get("/stocks/not%20a%20ticker!/story").status_code == 400
    assert client_as("guest").get(f"/stocks/{SYMBOL}/story?bucket=nope").status_code == 400


def test_split_adjusts_prices_and_quantity(db, client_as):
    # 1-for-10 reverse split after the buy: the fill price reads 10x and the lot 1/10th
    db.splits = [{"ex_date": date(2026, 2, 20), "ratio": 0.1}]
    s = _story(client_as)
    buy = s["trades"][0]
    assert buy["price"] == pytest.approx(120.0)
    assert buy["quantity"] == pytest.approx(1.0)
    assert buy["usd"] == 120.0  # dollars are not split-adjusted


def test_sell_larger_than_buys_is_lot_unknown(db, client_as):
    db.orders = [BUY, {**SELL, "quantity": 25.0, "price": 14.0}]
    sell = _story(client_as)["trades"][1]
    assert sell["lotUnknown"] is True and sell["lotReturn"] is None


def test_unpriced_buy_lot_does_not_break_json(db, client_as):
    db.orders = [UNPRICED, SELL]
    sell = _story(client_as)["trades"][0]
    assert sell["lotUnknown"] is True and sell["lots"] == []


def test_min_usd_setting_filters_small_trades(db, client_as):
    db.min_usd = "100"
    s = _story(client_as)
    assert [t["id"] for t in s["trades"]] == ["b1"]
    assert s["minUsd"] == 100.0


def test_route_is_a_plain_def():
    import inspect

    assert not inspect.iscoroutinefunction(ts.get_trade_story)


def test_marked_note_with_no_owner_rows_shows_no_claims(db, client_as):
    """An owner edit that left zero claims is a marker with no owner rows: the parser rows hide."""
    for c in db.calls:
        if c["message_id"] == "n1":
            c["overridden"] = True
    notes = {n["id"]: n for n in _story(client_as)["notes"]}
    assert notes["n1"]["claims"] == []
    assert sorted(c["id"] for c in notes["n3"]["claims"]) == [5]  # the other notes are untouched


def test_pre_split_note_levels_are_sent_adjusted_with_split_factor(db, client_as):
    """F1: a note posted before a 1-for-10 reverse split reads its levels on the bars' basis."""
    db.splits = [{"ex_date": date(2026, 2, 20), "ratio": 0.1}]
    notes = {n["id"]: n for n in _story(client_as)["notes"]}
    n1, n3 = notes["n1"], notes["n3"]
    assert n1["splitFactor"] == pytest.approx(10.0)
    target = next(c for c in n1["claims"] if c["kind"] == "target")
    assert target["value"] == pytest.approx(120.0)  # $12 as written
    assert "$120.00" in target["line"]
    support = next(c for c in n3["claims"] if c["kind"] == "support")
    assert support["low"] == pytest.approx(105.0)
    assert n1["refClose"] == pytest.approx(111.0)  # same basis as the levels


def test_note_without_split_has_factor_one(db, client_as):
    n1 = {n["id"]: n for n in _story(client_as)["notes"]}["n1"]
    assert n1["splitFactor"] == 1.0
    assert next(c for c in n1["claims"] if c["kind"] == "target")["value"] == 12.0


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_story_ids_are_opaque_and_match_the_trades_route(db, client_as, role):
    """F2: guests get the same opaque ids /trades and /orders give them, never broker ids."""
    from app.privacy import opaque_id

    s = _story(client_as, role)
    buy, sell = s["trades"]
    assert (buy["id"], sell["id"]) == (opaque_id("b1"), opaque_id("s1"))
    assert sell["lots"][0]["buyOrderId"] == opaque_id("b1") == buy["id"]  # lot links still resolve
    raw = r'"b1"', r'"s1"'
    assert not any(r in str(s).replace("'", '"') for r in raw)


def test_owner_story_ids_are_raw(db, client_as):
    s = _story(client_as)
    assert [t["id"] for t in s["trades"]] == ["b1", "s1"]
    assert s["trades"][1]["lots"][0]["buyOrderId"] == "b1"
