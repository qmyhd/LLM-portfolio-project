from unittest.mock import MagicMock, patch

from src.trade_story import calls
from src.trade_story.calls import CallDraft, calls_from_idea, is_relayed, owner_message_sql


def _idea(**kw):
    base = {
        "id": "00000000-0000-0000-0000-000000000001",
        "message_id": "m1",
        "primary_symbol": "RKLB",
        "symbols": ["RKLB"],
        "direction": None,
        "action": None,
        "time_horizon": None,
        "trigger_condition": None,
        "levels": [],
        "confidence": 0.8,
        "attribution_kind": "self",
    }
    base.update(kw)
    return base


def _shape(drafts):
    return [(d.kind, d.dir, d.low, d.high, d.value) for d in drafts]


def test_owner_message_sql_excludes_market_sims():
    assert "channel NOT ILIKE '%market-sims%'" in owner_message_sql()


def test_owner_message_sql_matches_id_or_name_fallback():
    sql = owner_message_sql("m")
    assert "m.author_id = :owner_author_id" in sql
    assert "m.author_id IS NULL AND m.author = :owner_author" in sql
    assert "is_bot = false" in sql
    assert "coalesce(m.is_command, false) = false" in sql


def test_mockup_notes_map_exactly():
    n1 = calls_from_idea(_idea(action="watch", direction="bullish"))
    assert _shape(n1) == [("direction", 1, None, None, None)]
    assert n1[0].label == "Bullish"

    n2 = calls_from_idea(
        _idea(action="trim", direction="bearish", levels=[{"kind": "target", "value": 35}])
    )
    assert _shape(n2) == [("direction", -1, None, None, None), ("target", None, None, None, 35.0)]
    assert n2[0].label == "Trim / take profits"
    assert n2[1].label == "$35 target"

    n3 = calls_from_idea(
        _idea(
            action="buy",
            direction="bullish",
            levels=[
                {"kind": "entry", "low": 21, "high": 23},
                {"kind": "target", "value": 26},
            ],
        )
    )
    assert _shape(n3) == [("zone", 1, 21.0, 23.0, None), ("target", None, None, None, 26.0)]
    assert n3[0].label == "Buy zone $21 to $23"

    n6 = calls_from_idea(
        _idea(direction="bullish", levels=[{"kind": "target", "low": 40, "high": 42}])
    )
    assert _shape(n6) == [("target", None, None, None, 40.0)]


def test_levels_labels_triggers_and_dedupe():
    out = calls_from_idea(
        _idea(
            direction="bullish",
            trigger_condition="a pullback to the 50 day moving average please",
            levels=[
                {"kind": "entry", "value": 21},
                {"kind": "support", "value": 28},
                {"kind": "resistance", "low": 40, "high": 42},
                {"kind": "stop", "value": 19},
                {"kind": "stop", "value": 19},
            ],
        )
    )
    labels = [d.label for d in out]
    assert labels[0].startswith("Buy zone $21 if a pullback to the 50 day moving av")
    assert "Support $28 if" in labels[1]
    assert labels[2].startswith("Resistance $42")
    assert labels[3].startswith("Stop $19")
    assert len(out) == 4  # duplicate stop dropped
    assert len(labels[0]) == len("Buy zone $21 if ") + 40


def test_sell_gets_no_zone():
    out = calls_from_idea(_idea(action="sell", levels=[{"kind": "entry", "value": 21}]))
    assert _shape(out) == [("direction", -1, None, None, None)]


def test_relayed_message_has_no_calls():
    ideas = [_idea(attribution_kind="external_person"), _idea(attribution_kind="institution")]
    assert is_relayed(ideas) is True
    assert is_relayed(ideas + [_idea(attribution_kind="self")]) is False
    assert is_relayed([_idea(attribution_kind=None)]) is False
    assert is_relayed([]) is False


def test_sync_skips_messages_with_owner_rows():
    with patch.object(calls, "execute_sql", return_value=[]) as ex:
        out = calls.sync_parser_calls("RKLB")
    sql = ex.call_args[0][0]
    assert "source = 'owner'" in sql
    assert "market-sims" in sql
    assert out["inserted"] == 0 and out["applied"] is False


def test_sync_apply_rewrites_in_one_transaction():
    row = {
        **_idea(action="buy", direction="bullish", levels=[{"kind": "target", "value": 26}]),
        "sym": "RKLB",
        "content": "$RKLB aiming for 26",
    }
    conn = MagicMock()
    tx = MagicMock()
    tx.return_value.__enter__.return_value = conn
    with patch.object(calls, "execute_sql", return_value=[row]), patch.object(
        calls, "transaction", tx
    ):
        out = calls.sync_parser_calls(apply=True)
    assert out["inserted"] == 1 and out["applied"] is True
    stmts = [str(c.args[0]) for c in conn.execute.call_args_list]
    assert "DELETE FROM trade_calls" in stmts[0]
    assert "INSERT INTO trade_calls" in stmts[1]
    inserted = conn.execute.call_args_list[1].args[1]
    assert inserted[0]["quote"] == "$RKLB aiming for 26" and inserted[0]["label"] == "$26 target"


def _two_message_rows():
    def row(mid, target):
        return {
            **_idea(action="buy", direction="bullish", levels=[{"kind": "target", "value": target}]),
            "message_id": mid,
            "sym": "RKLB",
            "content": f"note {mid}",
        }

    return [row("m1", 26), row("m2", 30)]


def _run_apply(message_id):
    conn = MagicMock()
    tx = MagicMock()
    tx.return_value.__enter__.return_value = conn
    with patch.object(calls, "execute_sql", return_value=_two_message_rows()), patch.object(
        calls, "transaction", tx
    ):
        calls.sync_parser_calls("RKLB", apply=True, message_id=message_id)
    delete, insert = conn.execute.call_args_list
    return delete.args[1], insert.args[1]


def test_full_sync_delete_is_not_narrowed_to_the_last_message():
    delete_params, inserted = _run_apply(None)
    assert delete_params["message_id"] is None
    assert [r["message_id"] for r in inserted] == ["m1", "m2"]


def test_single_message_sync_passes_its_filter_to_the_delete():
    delete_params, _ = _run_apply("m1")
    assert delete_params["message_id"] == "m1"
