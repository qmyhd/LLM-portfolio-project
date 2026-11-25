"""Owner write routes: trade reviews, the claim editor and the story threshold.

The database is patched at every name the code imported; no SQL reaches a server.
"""

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.routes import trade_review as tr
from app.routes import trade_story as ts
from src.trade_story import calls
from src.trade_story.prices import Bar

POSTED = datetime(2026, 1, 20, 21, 0, tzinfo=UTC)
UPDATED = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)

OWNER_ROUTES = [
    ("GET", "/trade-reviews?symbol=RKLB", None),
    ("PUT", "/trade-reviews/o1", {"tags": [], "notes": None}),
    ("PUT", "/trade-calls/m1/RKLB", {"claims": []}),
    ("DELETE", "/trade-calls/m1/RKLB", None),
    ("GET", "/owner-settings/trade-story-min-usd", None),
    ("PUT", "/owner-settings/trade-story-min-usd", {"value": 5}),
]


def _bars():
    out, d, i = [], date(2026, 1, 5), 0
    while len(out) < 80:
        if d.weekday() < 5:
            c = 10.0 + i * 0.1
            out.append(Bar(d, c, c + 0.2, c - 0.2))
            i += 1
        d += timedelta(days=1)
    return out


class FakeConn:
    def __init__(self):
        self.stmts: list[tuple[str, dict]] = []
        self.next_id = 100

    def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        self.stmts.append((sql, params or {}))
        res = MagicMock()
        if "INSERT INTO trade_calls" in sql:
            self.next_id += 1
            res.scalar_one.return_value = self.next_id
        return res


class Db:
    """Stands in for execute_sql, transaction, bars and the scoring helpers."""

    def __init__(self):
        self.conn = FakeConn()
        self.sql: list[tuple[str, dict]] = []
        self.owner_message = True
        self.order_exists = True
        self.min_usd = "5"
        self.sync = MagicMock(return_value={})
        self.refresh = MagicMock(return_value={})
        self.splits: list = []

    def execute_sql(self, sql, params=None, fetch_results=False, **_):
        s = " ".join(str(sql).split())
        self.sql.append((s, params or {}))
        if "FROM discord_messages dm" in s:
            return [SimpleNamespace(_mapping={"posted_at": POSTED})] if self.owner_message else []
        if "SELECT 1 FROM orders" in s:
            return [SimpleNamespace(_mapping={"x": 1})] if self.order_exists else []
        if "INSERT INTO trade_reviews" in s:
            p = params
            return [
                SimpleNamespace(
                    _mapping={
                        "brokerage_order_id": p["id"],
                        "tags": p["tags"],
                        "notes": p["notes"],
                        "updated_at": UPDATED,
                    }
                )
            ]
        if "FROM trade_reviews r" in s:
            return [
                SimpleNamespace(
                    _mapping={
                        "brokerage_order_id": "o1",
                        "tags": ["Lucky"],
                        "notes": "n",
                        "updated_at": UPDATED,
                    }
                )
            ]
        if "FROM owner_settings" in s:
            return [SimpleNamespace(_mapping={"value": self.min_usd})]
        return []

    def tx(self):
        m = MagicMock()
        m.__enter__.return_value = self.conn
        return m


@pytest.fixture
def db():
    d = Db()
    ts.clear_story_cache()
    with (
        patch.object(tr, "execute_sql", d.execute_sql),
        patch("src.trade_story.trades.execute_sql", d.execute_sql),
        patch.object(tr, "transaction", d.tx),
        patch.object(tr, "load_bars", return_value=_bars()),
        patch.object(tr, "load_splits", lambda _sym: d.splits),
        patch.object(tr, "prices_version", return_value="v1"),
        patch.object(tr, "sync_parser_calls", d.sync),
        patch.object(tr, "refresh_scores", d.refresh),
    ):
        yield d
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


@pytest.mark.parametrize("role", ["guest", "family", "pending"])
def test_guest_family_pending_get_403_on_all_owner_routes(db, client_as, role):
    c = client_as(role)
    for method, url, body in OWNER_ROUTES:
        r = c.request(method, url, json=body)
        assert r.status_code == 403, (role, method, url, r.text)
    assert db.sql == [] and db.conn.stmts == []  # nothing ran


def test_owner_reaches_every_route(db, client_as):
    c = client_as("owner")
    for method, url, body in OWNER_ROUTES:
        r = c.request(method, url, json=body)
        assert r.status_code == 200, (method, url, r.text)


def test_review_lists_by_symbol(db, client_as):
    r = client_as("owner").get("/trade-reviews?symbol=$rklb")
    assert r.json() == [{"orderId": "o1", "tags": ["Lucky"], "notes": "n", "updatedAt": UPDATED.isoformat()}]
    assert db.sql[-1][1] == {"symbol": "RKLB"}


def test_review_rejects_unknown_tag(db, client_as):
    r = client_as("owner").put("/trade-reviews/o1", json={"tags": ["Good entry", "Genius"], "notes": None})
    assert r.status_code == 422
    assert not any("INSERT INTO trade_reviews" in s for s, _ in db.sql)


def test_review_rejects_long_notes_and_accepts_the_limit(db, client_as):
    c = client_as("owner")
    assert c.put("/trade-reviews/o1", json={"tags": [], "notes": "x" * 4001}).status_code == 422
    assert c.put("/trade-reviews/o1", json={"tags": [], "notes": "x" * 4000}).status_code == 200


def test_review_upserts_with_fixed_tags_deduped(db, client_as):
    body = {"tags": list(tr.REVIEW_TAGS[:2]) + [tr.REVIEW_TAGS[0]], "notes": "why"}
    r = client_as("owner").put("/trade-reviews/o1", json=body)
    assert r.status_code == 200
    assert r.json()["tags"] == ["Good entry", "Chased it"]
    sql, params = db.sql[-1]
    assert "ON CONFLICT (brokerage_order_id) DO UPDATE" in sql and "updated_at = now()" in sql
    assert params == {"id": "o1", "tags": ["Good entry", "Chased it"], "notes": "why"}


def test_review_tag_list_is_the_spec_list():
    assert tr.REVIEW_TAGS == (
        "Good entry",
        "Chased it",
        "Sold too early",
        "Held too long",
        "Thesis right, timing wrong",
        "Lucky",
        "Followed my plan",
        "Broke my plan",
    )


def test_review_unknown_order_is_404(db, client_as):
    db.order_exists = False
    assert client_as("owner").put("/trade-reviews/zzz", json={"tags": []}).status_code == 404


def _claim(**kw):
    return {"kind": "target", "dir": None, "low": None, "high": None, "value": 12.0, "label": "$12 target", **kw}


@pytest.mark.parametrize(
    "claim",
    [
        _claim(kind="zone", value=None, low=12, high=10),  # low > high
        _claim(kind="zone", value=None, low=10),
        _claim(kind="target", value=None),
        _claim(kind="stop", value=None),
        _claim(kind="support", value=None, high=10),
        _claim(kind="resistance", value=None, low=10),
        _claim(kind="direction", value=None),
        _claim(kind="direction", value=None, dir=0),
        _claim(kind="moonshot"),
        _claim(label="  "),
    ],
)
def test_claim_validation_is_422(db, client_as, claim):
    r = client_as("owner").put("/trade-calls/m1/RKLB", json={"claims": [claim]})
    assert r.status_code == 422, claim
    assert db.conn.stmts == []


def test_put_claims_replaces_and_marks_owner(db, client_as):
    claims = [
        _claim(),
        _claim(kind="zone", value=None, low=10.5, high=11.0, label="Buy zone", dir=1),
        _claim(kind="direction", value=None, dir=1, label="Bullish"),
    ]
    ts._cache[("RKLB", None, True)] = (0.0, MagicMock())
    ts._cache[("RKLB", None, False)] = (0.0, MagicMock())
    ts._cache[("RKLB", "long_term", True)] = (0.0, MagicMock())
    ts._cache[("NVDA", None, True)] = (0.0, MagicMock())
    r = client_as("owner").put("/trade-calls/m1/rklb", json={"claims": claims})
    assert r.status_code == 200 and r.json() == {"messageId": "m1", "symbol": "RKLB", "claims": 3}

    stmts = [s for s, _ in db.conn.stmts]
    assert stmts[0].startswith("DELETE FROM trade_calls WHERE message_id")
    assert "INSERT INTO trade_call_overrides" in stmts[1]
    inserts = [(s, p) for s, p in db.conn.stmts if "INSERT INTO trade_calls" in s]
    assert len(inserts) == 3 and all("'owner'" in s for s, _ in inserts)
    assert [p["kind"] for _, p in inserts] == ["target", "zone", "direction"]
    upserts = [p for s, p in db.conn.stmts if "INSERT INTO call_scores" in s]
    assert [u["call_id"] for u in upserts] == [101, 102, 103]  # only this message's calls, same transaction
    assert {u["prices_version"] for u in upserts} == {"v1"}
    assert all(json.loads(u["result"]) is not None for u in upserts)
    assert upserts[0]["verdict"] == "right"  # the 12.0 target is reached in the fixture bars
    # the story cache for this symbol is gone (every bucket and viewer class); others stay
    assert set(ts._cache) == {("NVDA", None, True)}


def test_put_empty_claims_still_marks_the_note(db, client_as):
    r = client_as("owner").put("/trade-calls/m1/RKLB", json={"claims": []})
    assert r.status_code == 200 and r.json()["claims"] == 0
    stmts = [s for s, _ in db.conn.stmts]
    assert any("DELETE FROM trade_calls" in s for s in stmts)
    assert any("INSERT INTO trade_call_overrides" in s for s in stmts)
    assert not any("INSERT INTO trade_calls" in s or "call_scores" in s for s in stmts)


def test_put_claims_for_someone_elses_message_is_404(db, client_as):
    db.owner_message = False
    r = client_as("owner").put("/trade-calls/m1/RKLB", json={"claims": []})
    assert r.status_code == 404 and db.conn.stmts == []


def test_empty_put_then_sync_leaves_no_parser_rows_for_the_pair(db, client_as):
    """The marker the empty PUT writes is what the sync SQL excludes, for insert and delete."""
    client_as("owner").put("/trade-calls/m1/RKLB", json={"claims": []})
    marker = [(s, p) for s, p in db.conn.stmts if "INSERT INTO trade_call_overrides" in s]
    assert marker and marker[0][1] == {"message_id": "m1", "symbol": "RKLB"}

    seen: list[str] = []

    def capture(sql, params=None, fetch_results=False, **_):
        seen.append(" ".join(str(sql).split()))
        return []

    conn = FakeConn()
    tx = MagicMock()
    tx.return_value.__enter__.return_value = conn
    with patch.object(calls, "execute_sql", capture), patch.object(calls, "transaction", tx):
        calls.sync_parser_calls("RKLB", apply=True)
    guard = "NOT EXISTS ( SELECT 1 FROM trade_call_overrides ov WHERE ov.message_id = "
    select_sql = seen[0]
    delete_sql = conn.stmts[0][0]
    assert guard in select_sql and "ov.symbol = s.sym" in select_sql
    assert guard in delete_sql and "ov.symbol = tc.symbol" in delete_sql
    assert "source = 'owner'" in select_sql and "source = 'owner'" in delete_sql  # the old check stays


def test_sync_can_target_one_message():
    seen = []

    def capture(sql, params=None, fetch_results=False, **_):
        seen.append((" ".join(str(sql).split()), params))
        return []

    with patch.object(calls, "execute_sql", capture):
        calls.sync_parser_calls("RKLB", message_id="m9")
    assert "i.message_id = CAST(:message_id AS text)" in seen[0][0]
    assert seen[0][1]["message_id"] == "m9"


def test_delete_claims_reverts_to_parser(db, client_as):
    ts._cache[("RKLB", None, True)] = (0.0, MagicMock())
    r = client_as("owner").delete("/trade-calls/m1/RKLB")
    assert r.status_code == 200
    stmts = [s for s, _ in db.conn.stmts]
    assert "source = 'owner'" in stmts[0] and "DELETE FROM trade_calls" in stmts[0]
    assert "DELETE FROM trade_call_overrides" in stmts[1]
    db.sync.assert_called_once_with("RKLB", apply=True, message_id="m1")
    db.refresh.assert_called_once_with("RKLB", apply=True)
    assert ts._cache == {}


def test_threshold_bounds(db, client_as):
    c = client_as("owner")
    url = "/owner-settings/trade-story-min-usd"
    assert c.get(url).json() == {"value": 5.0}
    for bad in (-0.01, 1_000_000.01, "abc", None):
        assert c.put(url, json={"value": bad}).status_code == 422, bad
    assert not any("INSERT INTO owner_settings" in s for s, _ in db.sql)
    for ok in (0, 25.5, 1_000_000):
        r = c.put(url, json={"value": ok})
        assert r.status_code == 200 and r.json() == {"value": float(ok)}
    sql, params = db.sql[-1]
    assert "ON CONFLICT (key) DO UPDATE" in sql and params == {"v": "1000000.0"}


def test_threshold_change_clears_every_cached_story(db, client_as):
    ts._cache[("RKLB", None, True)] = (0.0, MagicMock())
    ts._cache[("NVDA", None, False)] = (0.0, MagicMock())
    client_as("owner").put("/owner-settings/trade-story-min-usd", json={"value": 50})
    assert ts._cache == {}


def test_put_claims_across_a_split_stores_as_written_and_scores_adjusted(db, client_as):
    """F1: the editor sends prices as written in the note; they are stored raw and scored adjusted."""
    from src.yahoo_history import Split

    db.splits = [Split(date(2026, 2, 20), 0.1)]  # 1-for-10 after the note: x10 on the bars' basis
    r = client_as("owner").put("/trade-calls/m1/RKLB", json={"claims": [_claim(value=1.2, label="$1.20")]})
    assert r.status_code == 200
    insert = next(p for s, p in db.conn.stmts if "INSERT INTO trade_calls" in s)
    assert insert["value"] == 1.2  # stored as written
    upsert = next(p for s, p in db.conn.stmts if "INSERT INTO call_scores" in s)
    assert upsert["verdict"] == "right"  # $12 adjusted is reached; raw $1.20 would read "already above"
