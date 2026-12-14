"""Order status filters must match what the collector stores.

snaptrade_collector writes upper-case statuses (the orders CHECK allows PENDING, EXECUTED,
CANCELED, REJECTED, EXPIRED, FILLED, PARTIAL). A filter on lower-case 'executed' matched
nothing: stock profiles always counted 0 orders, and the bot chart drew no trades.
"""

import importlib
import re
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


def _status_literals(sql: str) -> set[str]:
    m = re.search(r"status\)?\s*(=|IN)\s*\(?([^)\n]*)", sql)
    assert m, sql
    return set(re.findall(r"'([^']*)'", m.group(2)))


def test_stock_profile_order_metrics_match_stored_statuses(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    import src.env_bootstrap as eb

    monkeypatch.setattr(eb, "bootstrap_env", lambda *a, **k: None)
    sys.modules.pop("scripts.backfill_stock_profiles", None)
    mod = importlib.import_module("scripts.backfill_stock_profiles")
    seen = []
    with patch.object(mod, "execute_sql", side_effect=lambda q, **k: seen.append(q) or [(3, 2, 1, 5, None, None)]):
        out = mod.get_order_metrics("AAPL")
    assert out["total_orders_count"] == 3
    assert "UPPER(status)" in seen[0]
    assert {"EXECUTED", "FILLED", "PARTIAL"} <= _status_literals(seen[0])


def test_bot_trade_query_matches_stored_statuses():
    from src import trade_queries

    seen = []
    with patch.object(trade_queries, "execute_sql", side_effect=lambda q, *a, **k: seen.append(q) or []):
        trade_queries.query_trade_data("AAPL", datetime(2026, 1, 1), datetime(2026, 2, 1))
    assert "UPPER(status)" in seen[0]
    assert {"EXECUTED", "FILLED", "PARTIAL"} <= _status_literals(seen[0])
