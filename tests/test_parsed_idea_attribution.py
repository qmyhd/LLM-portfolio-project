"""Whose view an idea is survives from the model's answer to the stored row."""

import re
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.nlp.openai_parser import MessageParseResult, _build_parser_system_prompt, _make_schema_strict
from src.nlp.schemas import ParsedIdea, parsed_idea_to_db_row

ROOT = Path(__file__).resolve().parent.parent
WRITERS = ("src/db.py", "scripts/nlp/ingest_batch.py", "scripts/nlp/parse_messages.py")


def _row_for(**fields):
    idea = ParsedIdea(idea_text="t", idea_summary="s", primary_symbol="NVDA", **fields)
    return parsed_idea_to_db_row(idea, "1", 0, "ctx", "m", "v", 0.9, {})


@pytest.mark.parametrize(
    "fields, kind, name",
    [
        ({"attribution_kind": "external_person"}, "external_person", None),
        ({"attribution_kind": "institution", "institution_name": "Pershing Square"}, "institution", "Pershing Square"),
        ({"attribution_kind": "self", "institution_name": "Pershing Square"}, "self", None),
        ({}, "self", None),  # a batch submitted before this field existed
    ],
)
def test_attribution_reaches_the_row(fields, kind, name):
    row = _row_for(**fields)
    assert (row["attribution_kind"], row["institution_name"]) == (kind, name)


def test_the_model_is_asked_for_it():
    schema = _make_schema_strict(MessageParseResult.model_json_schema())
    idea = schema["properties"]["ideas"]["items"]
    assert "attribution_kind" in idea["required"]
    assert set(idea["properties"]["attribution_kind"]["enum"]) == {"self", "external_person", "institution"}
    assert "attribution_kind" in _build_parser_system_prompt()


@pytest.mark.parametrize("path", WRITERS)
def test_every_writer_stores_it(path):
    inserts = re.findall(
        r"INSERT INTO discord_parsed_ideas \((.*?)\) VALUES \((.*?)\)", (ROOT / path).read_text(encoding="utf8"), re.S
    )
    assert inserts
    for columns, values in inserts:
        cols = [c.strip() for c in columns.split(",")]
        vals = [v.strip().lstrip(":") for v in values.split(",")]
        assert cols == vals and {"attribution_kind", "institution_name"} <= set(cols)


def test_live_writer_passes_the_value():
    from src.db import save_parsed_ideas_atomic

    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None

    @contextmanager
    def tx():
        yield conn

    with patch("src.db.transaction", tx):
        save_parsed_ideas_atomic("1", [_row_for(attribution_kind="external_person")], status="ok", prompt_version="v")
    params = [c.args[1] for c in conn.execute.call_args_list if len(c.args) > 1 and "idea_text" in c.args[1]]
    assert params[0]["attribution_kind"] == "external_person"
