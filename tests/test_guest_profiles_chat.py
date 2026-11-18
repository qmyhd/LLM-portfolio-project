"""Profiles and chat for non-owners: percentages only, no share counts or dollar sizes."""

import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app

QTY = "7.7777"
VALUE = "12345.67"
CONTEXT = "SECRET-CONTEXT-STRING"
BOT_IDEA = "BOT-IDEA-TEXT"
HUMAN_IDEA = "HUMAN-IDEA-TEXT"
SENTINELS = (QTY, VALUE, CONTEXT, BOT_IDEA, "shares of")
WEIGHT_SENTENCE = (
    "The portfolio holds NVDA: about 24.7% of the portfolio, average cost $100.00 per share."
)
GUARD = "Never state or estimate share counts, dollar position sizes or the portfolio's total value."


def row(data):
    r = MagicMock()
    r._mapping = data
    return r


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


def _model(prompts, content="ok"):
    """OpenAI stand-in that records every message list it is sent."""
    client = MagicMock()

    def create(**kwargs):
        prompts.append(" ".join(m["content"] for m in kwargs["messages"]))
        comp = MagicMock()
        comp.choices = [MagicMock(message=MagicMock(content=content))]
        return comp

    client.chat.completions.create.side_effect = create
    return client


# ---------------------------------------------------------------- chat

def _chat_sql(held=True, seen=None, avg=100.0):
    ideas = [
        {"direction": "bullish", "labels": [], "idea_text": HUMAN_IDEA, "author": "me", "is_bot": False},
        {"direction": "bullish", "labels": [], "idea_text": BOT_IDEA, "author": "QBOT", "is_bot": True},
    ]

    def fake(query, params=None, fetch_results=False, **_):
        q = " ".join(query.split())
        if seen is not None:
            seen.append(q)
        if "FROM discord_parsed_ideas" in q:
            # apply the bot filter the way the SQL would
            rows = ideas if "dm.is_bot" not in q else [i for i in ideas if not i["is_bot"]]
            return [row(i) for i in rows]
        if "SUM(p.quantity) AS quantity" in q:
            qty = float(QTY) if held else None
            return [row({"quantity": qty, "average_buy_price": avg if held else None})]
        return []

    return fake


def _chat(client, prompts, held=True, weight=(True, 24.74), body=None, seen=None, avg=100.0):
    body = body or {"message": "how is it?", "context": CONTEXT}
    with ExitStack() as stack:
        stack.enter_context(patch("app.routes.chat.execute_sql", side_effect=_chat_sql(held, seen, avg)))
        stack.enter_context(patch("app.routes.chat.get_latest_close", return_value=1587.32))
        stack.enter_context(patch("app.routes.chat._position_weight", return_value=weight))
        stack.enter_context(patch("app.routes.chat.OpenAI", return_value=_model(prompts, "No sizes here.")))
        return client.post("/stocks/NVDA/chat", json=body)


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_chat_prompt_has_weight_sentence_and_no_sentinels(as_role, role):
    prompts = []
    r = _chat(as_role(role), prompts)
    assert r.status_code == 200
    prompt = prompts[0]
    assert WEIGHT_SENTENCE in prompt
    assert GUARD in prompt
    assert HUMAN_IDEA in prompt
    for s in SENTINELS:
        assert s not in prompt, s
        assert s not in r.text, s


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_chat_leaves_the_position_out_when_not_held(as_role, role):
    prompts = []
    r = _chat(as_role(role), prompts, held=False, weight=(False, None))
    assert r.status_code == 200
    assert "The portfolio holds" not in prompts[0]
    assert "You own" not in prompts[0]
    assert "Portfolio positions" not in r.json()["sources"]


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_ideas_query_excludes_bot_messages(as_role, role):
    seen = []
    _chat(as_role(role), [], seen=seen)
    ideas_sql = next(q for q in seen if "FROM discord_parsed_ideas" in q)
    assert "dm.is_bot = false" in ideas_sql


def test_owner_chat_prompt_is_unchanged(as_role):
    prompts, seen = [], []
    r = _chat(as_role("owner"), prompts, seen=seen)
    assert r.status_code == 200
    prompt = prompts[0]
    assert f"You own {float(QTY)} shares of NVDA at avg cost $100.00" in prompt
    assert f"Additional context from user: {CONTEXT}" in prompt
    assert BOT_IDEA in prompt
    assert GUARD not in prompt
    assert "The portfolio holds" not in prompt
    assert "Portfolio positions" in r.json()["sources"]
    assert not any("is_bot" in q for q in seen)


# ------------------------------------------------------------- profiles

PROFILE_ROW = {
    "symbol": "NVDA", "bucket": "long_term", "thesis": "AI demand", "conviction": 4,
    "conviction_rationale": None, "bull_case": "bull", "bear_case": "bear",
    "catalysts": [], "risks": [], "levels": {"target": 200}, "horizon": "long_term",
    "tags": [], "status": "active", "updated_at": "2026-11-01T00:00:00+00:00",
    "reviewed_at": "2026-11-01T00:00:00+00:00",
}
TRACK = {
    "symbol": "NVDA", "bucket": "long_term", "tradeCount": 3, "realizedPnlPct": 12.5,
    "winRate": 66.7, "avgHoldDays": 40, "best": 20.0, "worst": -5.0, "currentQty": float(QTY),
    "currentWeightPct": 24.74, "firstTradeDate": "2026-01-02T00:00:00",
    "lastTradeDate": "2026-10-02T00:00:00", "someFutureKey": 12345.67,
}


def _get_profile(client):
    with patch("app.routes.profiles.execute_sql", return_value=[row(PROFILE_ROW)]), patch(
        "app.routes.profiles.compute_stock_track_record", return_value=dict(TRACK)
    ):
        return client.get("/stocks/NVDA/profile?bucket=long_term")


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_track_record_keeps_weight_and_percentages_only(as_role, role):
    r = _get_profile(as_role(role))
    assert r.status_code == 200
    tr = r.json()["trackRecord"]
    assert tr["currentWeightPct"] == 24.74
    assert tr["realizedPnlPct"] == 12.5 and tr["winRate"] == 66.7
    assert tr["firstTradeDate"] and tr["lastTradeDate"]
    assert "currentQty" not in tr
    assert "someFutureKey" not in tr  # unlisted keys are hidden by default
    assert QTY not in r.text and VALUE not in r.text
    assert r.json()["thesis"] == "AI demand"


def test_owner_track_record_is_unchanged(as_role):
    tr = _get_profile(as_role("owner")).json()["trackRecord"]
    assert tr == TRACK


def _revisions(client):
    snap = {"thesis": f"I hold {QTY} shares", "aiAutofillJson": {"trackRecord": {"currentQty": float(QTY)}}}
    rows = [row({"id": 9, "snapshot_json": snap, "conviction": 4, "created_at": "2026-11-02T00:00:00"})]
    with patch("app.routes.profiles.execute_sql", return_value=rows):
        return client.get("/stocks/NVDA/profile/revisions?bucket=long_term")


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_revisions_have_exactly_three_keys(as_role, role):
    r = _revisions(as_role(role))
    assert r.status_code == 200
    revs = r.json()["revisions"]
    assert revs == [{"id": 9, "createdAt": "2026-11-02T00:00:00", "conviction": 4}]
    assert QTY not in r.text


def test_owner_revisions_keep_the_snapshot(as_role):
    revs = _revisions(as_role("owner")).json()["revisions"]
    assert set(revs[0]) == {"snapshot", "conviction", "createdAt"}


AUTOFILL = {
    "symbol": "NVDA",
    "trackRecord": {"tradeCount": 3, "currentQty": float(QTY), "currentWeightPct": 24.74},
    "consensus": {"data_sources": [f"Portfolio positions ({QTY} shares)", "OpenBB/FMP news (8 articles)"]},
    "dataSources": ["trades", f"Portfolio positions ({QTY} shares)"],
}


def test_profile_prompts_carry_no_share_counts(as_role):
    # Only the owner can reach these routes (see the next test); the strip applies to whoever calls.
    client = as_role("owner")
    prompts = []
    answers = [{"field": "thesis", "answer": "ok"}]
    with patch(
        "app.routes.profiles.OpenAI",
        return_value=_model(prompts, json.dumps({"questions": [], "issues_found": False})),
    ):
        calls = [
            ("interview", {"autofill": AUTOFILL, "answers": []}),
            ("interview", {"autofill": AUTOFILL, "answers": answers}),
            ("synthesize", {"autofill": AUTOFILL, "answers": answers}),
        ]
        for name, body in calls:
            r = client.post(f"/stocks/NVDA/profile/{name}?bucket=long_term", json=body)
            assert r.status_code == 200, r.text
    assert len(prompts) >= 4
    for p in prompts:
        assert "currentQty" not in p
        assert QTY not in p
        assert "shares)" not in p
        assert "currentWeightPct" in p  # the weight stays
        assert "tradeCount" in p


@pytest.mark.parametrize("role", ["guest", "family"])
@pytest.mark.parametrize("name", ["interview", "synthesize", "autofill"])
def test_non_owners_cannot_run_the_profile_model_routes(as_role, role, name):
    with patch("app.routes.profiles.OpenAI") as openai_cls:
        r = as_role(role).post(
            f"/stocks/NVDA/profile/{name}?bucket=long_term", json={"autofill": AUTOFILL, "answers": []}
        )
    assert r.status_code == 403
    openai_cls.assert_not_called()


def test_autofill_response_is_unchanged_for_the_owner_and_makes_no_model_call(as_role):
    with ExitStack() as stack:
        stack.enter_context(patch("app.routes.profiles.compute_stock_track_record", return_value=dict(TRACK)))
        stack.enter_context(patch("app.routes.profiles.get_company_news", return_value=[]))
        stack.enter_context(patch("app.routes.profiles.get_stock_analysis", side_effect=Exception("x")))
        stack.enter_context(patch("app.routes.profiles.execute_sql", return_value=[]))
        openai_cls = stack.enter_context(patch("app.routes.profiles.OpenAI"))
        r = as_role("owner").post("/stocks/NVDA/profile/autofill?bucket=long_term")
    assert r.status_code == 200
    assert r.json()["trackRecord"]["currentQty"] == float(QTY)
    openai_cls.assert_not_called()


@pytest.mark.parametrize("avg", [None, 0, 0.0])
@pytest.mark.parametrize("role", ["owner", "guest", "family"])
def test_chat_never_states_a_missing_average_cost(as_role, role, avg):
    prompts = []
    r = _chat(as_role(role), prompts, avg=avg)
    assert r.status_code == 200
    prompt = prompts[0]
    assert "$0.00" not in prompt
    assert "avg cost $" not in prompt and "average cost $" not in prompt
    if role == "owner":
        assert f"You own {float(QTY)} shares of NVDA" in prompt
    else:
        assert WEIGHT_SENTENCE.split(",")[0] in prompt
