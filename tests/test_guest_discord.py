"""Bot-written Discord messages are owner-only: guests and family never see them, or numbers from them."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app
from app.privacy import guest_human_message_clause

BOT_TEXT = "BOT-FILL-TEXT 7.7777 @ $12345.67"
HUMAN_TEXT = "HUMAN-NOTE-TEXT"
CLAUSE = guest_human_message_clause("dm")
NON_OWNERS = ["guest", "family"]


class Row(dict):
    """A DB row that answers to both `row["k"]` and `row._mapping`."""

    @property
    def _mapping(self):
        return self


def _viewer(role):
    return OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)


@pytest.fixture
def as_role():
    saved = dict(app.dependency_overrides)

    def use(role):
        app.dependency_overrides[resolve_viewer] = lambda: _viewer(role)
        app.dependency_overrides[require_api_key] = lambda: None
        return TestClient(app)

    yield use
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def _norm(q):
    return " ".join(q.split())


def test_helper_requires_a_human_message_row():
    assert guest_human_message_clause("dm") == "(dm.message_id IS NOT NULL AND dm.is_bot = false)"
    assert guest_human_message_clause("m") == "(m.message_id IS NOT NULL AND m.is_bot = false)"


# ---------------------------------------------------------------------------
# A fake database that applies the helper's filter the way the SQL would.
# ---------------------------------------------------------------------------

def _msg(message_id, content, bot, ts):
    return Row(
        message_id=message_id, content=content, author="QBOT" if bot else "me",
        timestamp=ts, channel="trading", is_bot=bot,
    )


BOT_MSG = _msg("900", BOT_TEXT, True, "2026-11-10T10:00:00")
HUMAN_MSG = _msg("100", HUMAN_TEXT, False, "2026-11-10T09:00:00")


def _parsed(i, text, bot):
    return Row(
        id=i, message_id="900" if bot else "100", primary_symbol="NVDA", direction="bullish",
        labels=[], confidence=0.8, levels=[], idea_text=text, idea_summary=None,
        parsed_at="2026-11-10", author="QBOT" if bot else "me", channel="trading",
        created_at="2026-11-10", review_status="unreviewed", symbols=["NVDA"], is_noise=False,
        action=None, message_content=text, message_author="QBOT" if bot else "me",
        message_channel="trading", message_created_at="2026-11-10", is_bot=bot,
        posted_at=datetime.now(UTC) - timedelta(days=1),  # the sentiment summary reads post time
    )


def _db(seen, parent=None, idea_origin="900", have_parent=True):
    """execute_sql stand-in. `parent` is the message a parent lookup would find."""

    def keep(rows, human_only):
        return [r for r in rows if not (human_only and r["is_bot"])]

    def fake(query, params=None, fetch_results=False, **_):
        q = _norm(query)
        seen.append(q)
        human = "dm.is_bot = false" in q
        parsed = keep([_parsed(1, HUMAN_TEXT, False), _parsed(2, BOT_TEXT, True)], human)
        if "SELECT * FROM user_ideas" in q:
            return [Row(
                id="11111111-1111-1111-1111-111111111111", content="manual", source="manual",
                status="draft", content_hash="h", created_at="2026-11-01", updated_at="2026-11-01",
                origin_message_id=idea_origin,
            )]
        if "UNION ALL" in q:
            return keep([HUMAN_MSG, BOT_MSG], human)
        if "FROM discord_messages" in q and "WHERE message_id = :msg_id" in q:
            if not have_parent:
                return []
            msg = parent or BOT_MSG
            return [] if human and msg["is_bot"] else [msg]
        if "COUNT(*) FILTER" in q:
            n = len(parsed)
            return [Row(total=n, bull=n, bear=0, neut=0, first_at=None, last_at=None)]
        if "dm.content AS message_content" in q:
            return parsed
        if "SELECT COUNT(*) FROM discord_parsed_ideas" in q:
            return [(len(parsed),)]
        if "COUNT(*) AS total FROM discord_parsed_ideas" in q or "COUNT(*) as cnt" in q:
            return [Row(total=len(parsed), cnt=len(parsed))]
        if "FROM discord_messages dm" in q and "parsed_id" in q:
            rows = keep([HUMAN_MSG, BOT_MSG], human)
            return [Row(r, parsed_id=None, tickers_detected="NVDA", sentiment_score=0.1,
                        channel_type="trading", created_at="2026-11-10") for r in rows]
        if "dpi.idea_summary" in q or "dpi.idea_text" in q:
            return parsed
        return []

    return fake


# route key -> (module patched, path, id of the dm alias queries)
ROUTES = {
    "ideas_parsed": ("app.routes.ideas", "/ideas/discord-parsed"),
    "ideas_context": ("app.routes.ideas", "/ideas/11111111-1111-1111-1111-111111111111/context"),
    "sentiment_summary": ("app.routes.sentiment", "/sentiment/summary?ticker=NVDA"),
    "sentiment_messages": ("app.routes.sentiment", "/sentiment/messages?ticker=NVDA"),
    "sentiment_feed": ("app.routes.sentiment", "/sentiment/feed"),
    # a full page, so the COUNT query runs too
    "stock_ideas": ("app.routes.stocks", "/stocks/NVDA/ideas?limit=1"),
    "stock_context": ("app.routes.stocks", "/stocks/NVDA/ideas/900/context"),
}
# Routes whose body text can carry a bot message (the summary only returns counts).
TEXT_ROUTES = [k for k in ROUTES if k != "sentiment_summary"]


def call(as_role, role, key, **db_kwargs):
    module, path = ROUTES[key]
    seen = []
    with patch(f"{module}.execute_sql", side_effect=_db(seen, **db_kwargs)):
        r = as_role(role).get(path)
    return r, seen


def _discord_queries(seen):
    return [q for q in seen if "discord_messages" in q or "discord_parsed_ideas" in q]


# ---------------------------------------------------------------------------
# Non-owners: SQL carries the clause, and no bot text or numbers come back.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", [k for k in ROUTES if k not in ("ideas_context", "stock_context")])
def test_non_owner_queries_carry_the_human_message_clause(as_role, role, key):
    r, seen = call(as_role, role, key)
    assert r.status_code == 200
    queries = _discord_queries(seen)
    assert queries
    for q in queries:
        assert CLAUSE in q, q


@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", TEXT_ROUTES)
def test_non_owner_never_sees_bot_text_or_its_numbers(as_role, role, key):
    parent = HUMAN_MSG if key.endswith("context") else None
    r, _ = call(as_role, role, key, parent=parent, idea_origin="100")
    assert r.status_code == 200
    for needle in (BOT_TEXT, "BOT-FILL", "7.7777", "12345.67", "QBOT"):
        assert needle not in r.text, needle
    if key != "sentiment_feed":
        assert HUMAN_TEXT in r.text


@pytest.mark.parametrize("role", NON_OWNERS)
def test_sentiment_feed_keeps_human_message(as_role, role):
    r, _ = call(as_role, role, "sentiment_feed")
    assert HUMAN_TEXT in r.text


@pytest.mark.parametrize("role", NON_OWNERS)
def test_sentiment_summary_counts_human_messages_only(as_role, role):
    r, seen = call(as_role, role, "sentiment_summary")
    assert r.json()["totalMentions"] == 1
    assert CLAUSE in seen[0]


@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", ["sentiment_messages", "ideas_parsed", "stock_ideas"])
def test_non_owner_totals_exclude_bot_rows(as_role, role, key):
    r, _ = call(as_role, role, key)
    assert r.json()["total"] == 1


# ---------------------------------------------------------------------------
# Context routes: 404 for a bot message, and the surrounding messages are filtered.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", ["ideas_context", "stock_context"])
def test_non_owner_context_of_a_bot_message_is_404(as_role, role, key):
    r, seen = call(as_role, role, key)  # parent lookup finds only the bot message
    assert r.status_code == 404
    assert BOT_TEXT not in r.text
    assert all(CLAUSE in q for q in _discord_queries(seen))


@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", ["ideas_context", "stock_context"])
def test_non_owner_context_of_a_missing_message_is_404(as_role, role, key):
    r, _ = call(as_role, role, key, have_parent=False)
    assert r.status_code == 404


@pytest.mark.parametrize("role", NON_OWNERS)
@pytest.mark.parametrize("key", ["ideas_context", "stock_context"])
def test_non_owner_context_filters_both_surrounding_branches(as_role, role, key):
    r, seen = call(as_role, role, key, parent=HUMAN_MSG, idea_origin="100")
    assert r.status_code == 200
    surrounding = next(q for q in seen if "UNION ALL" in q)
    assert surrounding.count(CLAUSE) == 2
    assert BOT_TEXT not in r.text and "7.7777" not in r.text
    assert HUMAN_TEXT in r.text


def test_ideas_context_without_an_origin_message_is_unchanged_for_guests(as_role):
    r, seen = call(as_role, "guest", "ideas_context", idea_origin=None)
    assert r.status_code == 200
    assert r.json()["parentMessage"] is None
    assert not _discord_queries(seen)


# ---------------------------------------------------------------------------
# Owner: sees everything, SQL unchanged.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", TEXT_ROUTES)
def test_owner_sees_bot_text(as_role, key):
    parent = None  # the parent lookup finds the bot message
    r, seen = call(as_role, "owner", key, parent=parent)
    assert r.status_code == 200
    if key != "sentiment_feed":  # the feed has always dropped bot posts for everyone
        assert BOT_TEXT in r.text
    assert all(CLAUSE not in q for q in seen)


def test_owner_stock_context_of_unknown_message_stays_200_empty(as_role):
    r, _ = call(as_role, "owner", "stock_context", have_parent=False)
    assert r.status_code == 200
    assert r.json()["contextMessages"] == []


def test_owner_sql_is_unchanged(as_role):
    from tests.guest_discord_owner_sql import OWNER_SQL

    for key, expected in OWNER_SQL.items():
        _, seen = call(as_role, "owner", key)
        assert _discord_queries(seen) == expected, key


# ---------------------------------------------------------------------------
# Chat uses the same helper as the routes.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", NON_OWNERS)
def test_chat_ideas_query_uses_the_shared_clause(as_role, role):
    from tests.test_guest_profiles_chat import _chat

    seen = []
    _chat(as_role(role), [], seen=seen)
    ideas_sql = next(q for q in seen if "FROM discord_parsed_ideas" in q)
    assert CLAUSE in ideas_sql


# ---------------------------------------------------------------------------
# Saved ideas carry the Discord author id: owner only.
# ---------------------------------------------------------------------------

IDEA_ROW = Row(
    id="11111111-1111-1111-1111-111111111111", symbol="NVDA", symbols=["NVDA"], content="A note",
    source="discord", status="draft", tags=[], origin_message_id="100", title=None, source_url=None,
    source_created_at=None, author="handle", author_id="123456789012345678", platform_message_id="100",
    thread_key=None, source_metadata={}, review_status="unreviewed", review_notes=None,
    attributed_person_id=None, attribution_kind="self", filing_type=None, filing_period=None,
    institution_name=None, content_hash="h", created_at="2026-11-10", updated_at="2026-11-10",
)


@pytest.mark.parametrize("path", ["/ideas", "/ideas/timeline"])
@pytest.mark.parametrize("role,sees_id", [("owner", True), ("guest", False), ("family", False)])
def test_idea_author_id_is_owner_only(as_role, role, sees_id, path):
    def fake(query, params=None, fetch_results=False, **_):
        if "COUNT(" in query.upper():
            return [Row(cnt=1, total=1)]
        return [IDEA_ROW]

    with patch("app.routes.ideas.execute_sql", side_effect=fake):
        r = as_role(role).get(path)
    assert r.status_code == 200
    ideas = r.json()["ideas"]
    assert ideas
    assert all((i["authorId"] == "123456789012345678") is sees_id for i in ideas)
    assert ("123456789012345678" in r.text) is sees_id
    assert ideas[0]["author"] == "handle"  # the handle shows with the note (accepted gap)


@pytest.mark.parametrize("role,sees_id", [("owner", True), ("guest", False)])
def test_idea_context_author_id_is_owner_only(as_role, role, sees_id):
    def fake(query, params=None, fetch_results=False, **_):
        if "FROM user_ideas" in query:
            return [IDEA_ROW]
        if "FROM discord_messages" in query:
            return [HUMAN_MSG]
        return []

    with patch("app.routes.ideas.execute_sql", side_effect=fake):
        r = as_role(role).get(f"/ideas/{IDEA_ROW['id']}/context")
    assert r.status_code == 200
    assert r.json()["idea"]["authorId"] == ("123456789012345678" if sees_id else None)
