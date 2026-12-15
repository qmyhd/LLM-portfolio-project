"""Migration 083: split_checks, written as a file only and checked here by reading it."""

import re
from pathlib import Path

from src.expected_schemas import EXPECTED_SCHEMAS
from tests.test_no_leak_sweep import schema_columns

ROOT = Path(__file__).resolve().parent.parent
SQL = (ROOT / "schema" / "083_split_checks.sql").read_text(encoding="utf-8")
COLUMNS = {"symbol", "checked_at", "bars_through", "listed_splits", "real_moves", "no_data_at"}


def test_columns_match_the_registry():
    assert set(schema_columns()["split_checks"]) == COLUMNS
    assert set(EXPECTED_SCHEMAS["split_checks"]["required_fields"]) == COLUMNS
    assert EXPECTED_SCHEMAS["split_checks"]["primary_keys"] == ["symbol"]


def test_same_shape_as_082():
    code = re.sub(r"--[^\n]*", "", SQL)
    assert re.search(r"symbol\s+text PRIMARY KEY", code)
    # empty for a symbol Yahoo has only ever had no data for
    assert re.search(r"checked_at\s+timestamptz,", code)
    assert re.search(r"listed_splits\s+int,", code)
    assert re.search(r"bars_through\s+date,", code)
    assert re.search(r"no_data_at\s+timestamptz\s", code)
    assert re.search(r"real_moves\s+date\[\] NOT NULL DEFAULT '{}'", code)
    assert "ALTER TABLE public.split_checks ENABLE ROW LEVEL SECURITY;" in code
    assert "'083_split_checks'" in code
    assert code.count("BEGIN;") == code.count("COMMIT;") == 1


def test_safe_to_run_twice():
    code = re.sub(r"--[^\n]*", "", SQL)
    assert code.count("CREATE TABLE") == code.count("CREATE TABLE IF NOT EXISTS") == 1
    assert code.count("INSERT INTO") == code.count("ON CONFLICT (version) DO NOTHING") == 1
    assert "DROP" not in code and "DELETE" not in code


def test_validate_pre_push_checks_it():
    assert '"split_checks",' in (ROOT / "scripts" / "validate_pre_push.py").read_text(encoding="utf-8")
