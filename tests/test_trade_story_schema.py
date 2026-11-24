"""Migration 082: the seven trade-story tables parse with exactly the planned columns."""

from __future__ import annotations

from src.expected_schemas import EXPECTED_SCHEMAS
from tests.test_no_leak_sweep import schema_columns

EXPECTED_COLUMNS = {
    "stock_splits": {"symbol", "ex_date", "ratio", "source", "created_at"},
    "order_price_recovery": {"brokerage_order_id", "price", "activity_id", "created_at"},
    "trade_calls": {
        "id", "message_id", "symbol", "kind", "dir", "low", "high", "value", "horizon",
        "label", "quote", "source", "confidence", "idea_id", "created_at", "updated_at",
    },
    "call_scores": {
        "call_id", "ref_date", "ref_close", "verdict", "result", "prices_version", "computed_at",
    },
    "trade_reviews": {"brokerage_order_id", "tags", "notes", "updated_at"},
    "trade_call_overrides": {"message_id", "symbol", "created_at"},
    "owner_settings": {"key", "value", "updated_at"},
}


def test_trade_story_tables_parse():
    schema = schema_columns()
    for table, columns in EXPECTED_COLUMNS.items():
        assert table in schema, f"{table} missing from schema/*.sql"
        assert set(schema[table]) == columns, table


def test_trade_story_tables_in_expected_schemas():
    for table, columns in EXPECTED_COLUMNS.items():
        assert table in EXPECTED_SCHEMAS, table
        assert set(EXPECTED_SCHEMAS[table]["required_fields"]) == columns, table
