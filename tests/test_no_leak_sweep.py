"""No-leak sweep: every route a guest may call, against a database full of sentinels.

One fake `execute_sql` answers ANY query with rows whose values come from the column names
in the SELECT list. Every guest-callable route is called as guest and as family; the raw
response text must hold none of the sentinel values. The same calls as owner prove the seed
reaches each response (a route whose owner response holds no sentinel is listed in
NOT_EXERCISED with the reason, and may only hold routes with no private data).

A route added later is picked up by walking `app.routes`. One that cannot be called with
the sample parameters, or that is neither exercised nor listed, fails the sweep by name.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.access import required_role
from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.privacy import PRIVATE

# --------------------------------------------------------------------------------------
# Sentinels
# --------------------------------------------------------------------------------------

QTY = 7.7777
DOLLARS = 12345.67
TOTAL = 98765.43
CASH = 4321.09
PRICE = 165.36
ACCOUNT_ID = "ACC-SECRET-1"
ACCOUNT_NAME = "Secret Brokerage"
DESCRIPTION = "7.7777 units @ $12345.67"
BOT_TEXT = "BOT-FILL-TEXT 7.7777"
AUTHOR_ID = "123456789012345678"
PERSON = "Secret Person"
TICKER = "NVDA"
SAMPLE_UUID = "11111111-1111-4111-8111-111111111111"

SENTINELS = (
    "7.7777",
    "12345.67",
    "98765.43",
    "4321.09",
    "ACC-SECRET",
    "Secret Brokerage",
    "BOT-FILL-TEXT",
    "123456789012345678",
    "Secret Person",
    "units @",
)

NOW = datetime(2026, 11, 10, 15, 30, tzinfo=UTC)
FUTURE = datetime(2030, 1, 1, tzinfo=UTC)
TODAY = date(2026, 11, 10)

LEAKY_BLOB: dict[str, Any] = {
    "ticker": TICKER,
    "overall_signal": "bullish",
    "overall_confidence": 0.7,
    "bull_bear_score": 0.4,
    "summary": "Looks fine.",
    "computed_at": "2026-11-10T15:30:00+00:00",
    "model_used": "gpt-test",
    "data_sources": ["Price data", "Portfolio positions (7.7777 shares, all buckets)"],
    "agent_signals": [
        {
            "agent_id": "sentiment",
            "signal": "bullish",
            "confidence": 0.6,
            "reasoning": "Chatter is positive.",
            "metrics": {
                "discord_ideas": {
                    "idea_count": 3,
                    "credibility": {
                        "baseline_score": 0.5,
                        "adjusted_score": 0.6,
                        "delta": 0.1,
                        "contributors": [
                            {"author_id": AUTHOR_ID, "person": PERSON, "delta": 0.1}
                        ],
                    },
                }
            },
        },
        {
            "agent_id": "risk",
            "signal": "neutral",
            "confidence": 0.5,
            "reasoning": "ok",
            "metrics": {"annualized_volatility": 0.3, "currentQty": QTY, "position_value": DOLLARS},
        },
    ],
    # PortfolioRiskReport shape (old rows carried dollars next to the percentages)
    "var_95_1d": DOLLARS,
    "var_95_5d": DOLLARS,
    "var_95_1d_pct": 1.2,
    "var_95_5d_pct": 2.7,
    "concentration_hhi": 0.12,
    "diversification_ratio": 1.4,
    "correlation_matrix": {},
    "top_risk_contributors": [
        {"ticker": TICKER, "weight_pct": 40.0, "annualized_vol": 0.3, "contribution_pct": 35.0}
    ],
    "sector_exposure": {"Tech": 40.0},
    # ThesisProfile snapshot shape
    "trackRecord": {"currentQty": QTY, "currentWeightPct": 4.2},
    "aiAutofillJson": {"trackRecord": {"currentQty": QTY}, "consensus": {"data_sources": ["Portfolio positions (7.7777 shares, all buckets)"]}},
    "currentQty": QTY,
    "conviction": 3,
}

# --------------------------------------------------------------------------------------
# Value by column name
# --------------------------------------------------------------------------------------

QUANTITY_NAMES = {
    "quantity", "units", "total_quantity", "filled_quantity", "open_quantity", "current_qty",
    "qty", "shares", "total_shares", "net_quantity", "position_qty",
}
DOLLAR_NAMES = {
    "equity", "market_value", "amount", "open_pnl", "unrealized_pnl", "realized_pnl",
    "total_equity", "buying_power", "fee", "value", "total_buying_power", "cost_basis",
    "total_cost", "day_change", "current_value", "net_amount", "total_pnl", "gross_amount",
}
CASH_NAMES = {"cash", "total_cash"}
TOTAL_NAMES = {"total_value", "total"}
PRICE_NAMES = {
    "price", "current_price", "average_buy_price", "average_cost", "avg_cost", "execution_price",
    "close", "open", "high", "low", "snaptrade_price", "limit_price", "stop_price", "avg_price",
    "avg_buy_price", "prev_close", "previous_close", "latest_close", "last_price",
}
ACCOUNT_ID_NAMES = {"account_id", "snaptrade_account_id", "brokerage_account_id", "account_number"}
ACCOUNT_NAME_NAMES = {
    "account_name", "institution", "institution_name", "brokerage", "brokerage_name",
    "connection_name", "account_label", "name_on_account",
}
DESCRIPTION_NAMES = {"description", "raw_description"}
BOT_TEXT_NAMES = {
    "content", "idea_text", "idea_summary", "message_text", "text", "message_content",
    "original_text", "clean_content", "cleaned_content", "raw_text", "body", "context_text",
    "notes", "note", "message", "excerpt", "raw_content", "parsed_idea_text", "parsed_idea_summary",
}
PERCENT_NAMES = {
    "pct", "percent", "percentage", "weight_pct", "change_pct", "confidence", "weight",
    "bullish_pct", "bearish_pct", "neutral_pct", "sentiment_score", "avg_sentiment",
    "compound_score", "credibility_score",
}
BLOB_NAMES = {
    "result", "snapshot_json", "ai_autofill_json", "interview_json", "agent_signals",
    "source_metadata", "metadata", "raw_json", "payload",
}
BOOL_TRUE = {"is_active", "is_current", "is_reviewed", "active", "enabled", "is_verified"}
BOOL_FALSE = {"is_bot", "is_deleted", "deleted", "is_noise", "is_reply", "needs_review"}
TICKER_NAMES = {"symbol", "ticker", "raw_symbol", "primary_symbol", "stock_ticker"}
STATUS_NAMES = {"status", "connection_status", "state", "sentiment_status", "parse_status"}

_DATE_RE = re.compile(r"(^|_)(date|at|time|timestamp|ts|day|since|until)$|^(date|created|updated|time)")
_WRITE_RE = re.compile(r"^\s*(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|WITH\s+\w+\s+AS\s*\(\s*(INSERT|UPDATE|DELETE))", re.I)

EXTRA_NAMES: dict[str, Any] = {
    "multiplier": 1.5,
    "tier": "established",
    "source": "discord",
}

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
_SCHEMA: dict[str, dict[str, str]] | None = None


def schema_columns() -> dict[str, dict[str, str]]:
    """table -> {column: sql type}, read from the migration files (a fallback for unnamed columns)."""
    global _SCHEMA
    if _SCHEMA is not None:
        return _SCHEMA
    tables: dict[str, dict[str, str]] = {}
    for f in sorted(SCHEMA_DIR.glob("*.sql")):
        text = re.sub(r"--[^\n]*", "", f.read_text(encoding="utf8", errors="ignore"))
        for m in re.finditer(r"CREATE TABLE(?: IF NOT EXISTS)?\s+(?:public\.)?(\w+)\s*\(", text, re.I):
            depth, i = 1, m.end()
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            for part in _split_top(text[m.end(): i - 1]):
                tok = part.split(None, 2)
                if len(tok) >= 2 and tok[0].upper() not in {"PRIMARY", "UNIQUE", "CONSTRAINT", "FOREIGN", "CHECK"}:
                    tables.setdefault(m.group(1).lower(), {})[tok[0].strip('"').lower()] = tok[1].lower()
        for m in re.finditer(
            r"ALTER TABLE\s+(?:public\.)?(\w+)\s+ADD COLUMN(?: IF NOT EXISTS)?\s+(\w+)\s+([\w\[\]]+)", text, re.I
        ):
            tables.setdefault(m.group(1).lower(), {})[m.group(2).lower()] = m.group(3).lower()
    _SCHEMA = tables
    return tables


def _by_type(sql_type: str | None) -> Any:
    t = (sql_type or "").lower()
    if t.endswith("[]"):
        return []
    if t.startswith(("int", "bigint", "smallint", "serial", "bigserial")):
        return 1
    if t.startswith(("numeric", "decimal", "double", "float", "real")):
        return 1.5
    if t.startswith("timestamp"):
        return NOW
    if t == "date":
        return TODAY
    if t.startswith("bool"):
        return False
    if t.startswith("json"):
        return {}
    return "ok"


CURRENT = {"role": "guest"}
UNKNOWN_SQL: list[str] = []
SEEN_SQL: list[str] = []


_LEAKY_TABLES = ("stock_analysis_cache", "portfolio_risk_cache", "stock_thesis", "thesis_profile")


def _blob_for(query_text: str) -> dict[str, Any]:
    """Old-shaped cache and profile blobs for the tables that held them; a small neutral dict elsewhere."""
    if any(t in query_text.lower() for t in _LEAKY_TABLES):
        return json.loads(json.dumps(LEAKY_BLOB))
    return {"note": "plain"}


def _value(name: str, expr: str, ctx: dict[str, Any]) -> Any:
    """The fake's value for one column, from its name (and the SQL text around it)."""
    n = name.lower()
    e = expr.lower()
    bot_row = ctx["bot_row"]
    row_no = ctx["row_no"]

    if "count(" in e:
        return 2
    if n in ACCOUNT_ID_NAMES:
        return f"ACC-SECRET-{row_no}"
    if n == "role":
        return ctx["role"]
    if n == "id" and ctx["account_id_alias"] and re.search(rf"\b{ctx['account_id_alias']}\.id\b", e):
        return f"ACC-SECRET-{row_no}"
    if n in ACCOUNT_NAME_NAMES:
        # `institution_name` on an idea is the filer it is about (public), not the brokerage
        if n == "institution_name" and not re.search(r"(activities|accounts)", ctx["sql"].lower()):
            return "Public Filer LLC"
        return ACCOUNT_NAME
    if n == "name" and ctx["account_id_alias"] and re.search(rf"\b{ctx['account_id_alias']}\.name\b", e):
        return ACCOUNT_NAME
    if n in DESCRIPTION_NAMES:
        return DESCRIPTION if "activities" in ctx["sql"].lower() else "A description."
    if n in BOT_TEXT_NAMES:
        return BOT_TEXT if bot_row else "A human wrote this."
    if n in BLOB_NAMES:
        return _blob_for(ctx["sql"])
    if n == "tags" or n == "symbols" or n == "labels":
        return []
    if n in QUANTITY_NAMES:
        return QTY
    if n in CASH_NAMES:
        return CASH
    if n in TOTAL_NAMES:
        return TOTAL
    if n in DOLLAR_NAMES or n.endswith(("_pnl", "_equity", "_market_value")):
        return DOLLARS
    if n in PRICE_NAMES:
        return PRICE
    if n == "volume" or n.endswith("_volume"):
        return 1000000
    if n in {"parsed_levels", "parsed_symbols", "tickers_detected", "levels", "parsed_labels"}:
        return []
    if "score" in n or "confidence" in n:
        return 0.5
    if n == "avg_size":
        return QTY
    if re.match(r"(year_|sent_|avg_|vol|return|mention|label_|buy_|sell_|num_)", n):
        return 1.5
    if n in EXTRA_NAMES:
        return EXTRA_NAMES[n]
    if n in TICKER_NAMES:
        return TICKER
    if n in {"side", "action", "direction"}:
        return "BUY"
    if n in {"activity_type", "type", "trade_type"}:
        return "BUY"
    if n == "is_bot":
        return bool(bot_row)
    if n in BOOL_TRUE:
        return True
    if n in BOOL_FALSE or n.startswith(("is_", "has_")):
        return False
    if n in {"asset_type"}:
        return "Common Stock"
    if n in {"company_name", "long_name", "short_name", "title"}:
        return "NVIDIA Corp"
    if n in STATUS_NAMES:
        return "connected" if "connection" in n else "ok"
    if n == "bucket":
        return "long_term"
    if n in {"expires_at", "valid_until"}:
        return FUTURE
    if n in {"limit", "offset"} or n.endswith(("_count", "_cnt")) or n in {"cnt", "count", "num"}:
        return 2
    if n.endswith(("_pct", "_percent", "_percentage")) or n in PERCENT_NAMES:
        return 4.2
    if _DATE_RE.search(n):
        return NOW
    if n.endswith("_id") and any(k in n for k in ("message", "author", "platform", "discord", "channel", "user")):
        return "1234567890"
    if n.endswith("_id") or n == "id":
        hint = (ctx["types"].get(n) or "").lower()
        if hint.startswith(("int", "bigint", "smallint", "serial", "bigserial")):
            return row_no
        if not hint and n != "id":
            return row_no
        return f"{row_no}"
    if n.endswith("_json"):
        return _blob_for(ctx["sql"])
    if n.endswith(("_label", "_labels", "_tags")):
        return []
    return _by_type(ctx["types"].get(name.lower()))


# --------------------------------------------------------------------------------------
# SQL parsing (loose)
# --------------------------------------------------------------------------------------


def _split_top(text: str, sep: str = ",") -> list[str]:
    out, depth, cur, quote = [], 0, [], None
    for ch in text:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


def _top_level_keyword(sql: str, keyword: str, start: int = 0) -> int:
    """Index of `keyword` (a whole word) at paren depth 0 at or after `start`, else -1."""
    depth, i, quote = 0, start, None
    pat = re.compile(rf"{keyword}\b", re.I)
    while i < len(sql):
        ch = sql[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")) and pat.match(sql, i):
            return i
        i += 1
    return -1


def select_items(sql: str) -> list[tuple[str, str]]:
    """[(column name, expression)] for the outermost SELECT list (or RETURNING list)."""
    flat = " ".join(sql.split()).lstrip("( ")
    ret = _top_level_keyword(flat, "RETURNING")
    if ret != -1:
        body = flat[ret + len("RETURNING"):]
    else:
        sel = _top_level_keyword(flat, "SELECT")
        if sel == -1:
            return []
        start = sel + len("SELECT")
        frm = _top_level_keyword(flat, "FROM", start)
        body = flat[start: frm if frm != -1 else len(flat)]
        body = re.sub(r"^\s*DISTINCT(\s+ON\s*\([^)]*\))?\s*", "", body, flags=re.I)
    items = []
    for part in _split_top(body):
        part = part.strip().rstrip(";")
        m = re.search(r"\s+AS\s+\"?(\w+)\"?\s*$", part, re.I)
        if m:
            name = m.group(1)
        else:
            m2 = re.search(r"(?:\.|^)\"?(\w+|\*)\"?\s*$", part)
            name = m2.group(1) if m2 else part
        items.append((name, part))
    return items


_ALL_NAMES = sorted(
    QUANTITY_NAMES | DOLLAR_NAMES | CASH_NAMES | TOTAL_NAMES | PRICE_NAMES | ACCOUNT_ID_NAMES
    | ACCOUNT_NAME_NAMES | DESCRIPTION_NAMES | BOT_TEXT_NAMES | PERCENT_NAMES | BLOB_NAMES
    | TICKER_NAMES | {"id", "is_bot", "bucket", "expires_at", "computed_at", "created_at", "total"}
)


class FakeRow:
    """A row answering `row._mapping`, `row.col`, `row['col']`, `row[0]` and `dict(row)`."""

    def __init__(self, data: dict[str, Any]):
        object.__setattr__(self, "_mapping", data)

    def __getattr__(self, name: str) -> Any:
        try:
            return self._mapping[name]
        except KeyError:
            raise AttributeError(name) from None

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self._mapping.values())[key]
        return self._mapping[key]

    def keys(self):
        return self._mapping.keys()

    def __iter__(self):
        return iter(self._mapping.values())

    def __len__(self):
        return len(self._mapping)


def _is_bot_query(flat: str) -> tuple[bool, bool]:
    """(the query can return bot rows, the query excludes them)."""
    low = flat.lower()
    touches = any(t in low for t in ("discord_messages", "discord_parsed_ideas", "is_bot"))
    excludes = bool(re.search(r"is_bot\s*(=\s*false|is\s+not\s+true|is\s+false)", low)) or bool(
        re.search(r"not\s+\w*\.?is_bot", low)
    )
    return touches, excludes


class _Result:
    """What a non-SELECT statement returns: a cursor-ish object."""

    rowcount = 1

    def fetchone(self):
        return (1,)

    def fetchall(self):
        return []

    def scalar(self):
        return 1

    def __iter__(self):
        return iter(())


def fake_execute_sql(query, params=None, fetch_results=False, **_kw):
    flat = " ".join(str(query).split())
    SEEN_SQL.append(flat)
    if _WRITE_RE.match(flat) and "RETURNING" not in flat.upper():
        return _Result()
    items = select_items(flat)
    if not items:
        UNKNOWN_SQL.append(flat[:200])
        return [] if fetch_results else _Result()

    touches_bots, excludes_bots = _is_bot_query(flat)
    n_rows = 2
    if re.search(r"\bcount\(\*\)\s*(as\s+\w+)?\s*$", " ".join(e for _, e in items), re.I) and len(items) == 1:
        n_rows = 1
    if re.search(r"\blimit\s+1\b", flat, re.I) and "group by" not in flat.lower():
        n_rows = 1
    if "FROM positions" in flat and "GROUP BY" not in flat.upper():
        n_rows = 2
    m = re.search(r"\b(?:FROM|JOIN)\s+accounts\s+(?:AS\s+)?(\w+)", flat, re.I)
    account_alias = m.group(1) if m and m.group(1).upper() not in {"WHERE", "ON", "JOIN", "LEFT", "INNER"} else None
    if re.search(r"\b(?:FROM|JOIN)\s+accounts\b(?!\s+\w)", flat, re.I):
        account_alias = account_alias or "accounts"

    aliases: dict[str, str] = {}
    for tm in re.finditer(r"\b(?:FROM|JOIN)\s+(?:public\.)?(\w+)(?:\s+(?:AS\s+)?(?!(?:WHERE|ON|LEFT|RIGHT|INNER|JOIN|GROUP|ORDER|LIMIT|CROSS|FULL|UNION|SET|USING)\b)(\w+))?", flat, re.I):
        aliases[(tm.group(2) or tm.group(1)).lower()] = tm.group(1).lower()
        aliases.setdefault(tm.group(1).lower(), tm.group(1).lower())
    schema = schema_columns()
    from_tables = [t for t in dict.fromkeys(aliases.values()) if t in schema]

    def types_for(expr: str) -> dict[str, str]:
        m2 = re.fullmatch(r"(?:(\w+)\.)?(\w+)(?:\s+AS\s+\w+)?", expr.strip(), re.I)
        if not m2:
            return {}
        col = m2.group(2).lower()
        tables = [aliases.get((m2.group(1) or "").lower())] if m2.group(1) else from_tables
        for t in tables:
            if t and col in schema.get(t, {}):
                return {col: schema[t][col]}
        return {}

    rows: list[FakeRow] = []
    for row_no in range(1, n_rows + 1):
        bot_row = touches_bots and row_no == 2
        if bot_row and excludes_bots:
            continue
        ctx = {"bot_row": bot_row, "row_no": row_no, "sql": flat, "account_id_alias": account_alias,
               "role": CURRENT["role"], "types": {}}
        data: dict[str, Any] = {}
        for name, expr in items:
            if name == "*":
                for t in from_tables:
                    for col, typ in schema[t].items():
                        ctx["types"] = {col: typ}
                        data.setdefault(col, _value(col, col, ctx))
                for n in _ALL_NAMES:
                    ctx["types"] = {}
                    data.setdefault(n, _value(n, n, ctx))
                continue
            ctx["types"] = types_for(expr)
            data[name] = _value(name, expr, ctx)
        rows.append(FakeRow(data))
    if fetch_results:
        return rows
    result = MagicMock()
    result.fetchone.return_value = tuple(rows[0]._mapping.values()) if rows else None
    result.fetchall.return_value = rows
    result.rowcount = 1
    return result


# --------------------------------------------------------------------------------------
# Installing the fakes everywhere a name was imported
# --------------------------------------------------------------------------------------


def _fake_closes(symbols, *a, **k):
    return {s: PRICE for s in symbols}


def _fake_quotes(symbols, *a, **k):
    return {s: {"price": PRICE, "previousClose": PRICE - 1, "dayChange": 1.0, "dayChangePct": 0.6} for s in symbols}


def _fake_total(*_a, **_k):
    return TOTAL


def _fake_price_inputs(symbols, **_k):
    return _fake_closes(symbols), {s: PRICE - 1 for s in symbols}, {}


def _fake_ohlcv(*_a, **_k):
    import pandas as pd

    idx = pd.date_range("2026-10-01", periods=30, freq="D", tz="UTC")
    return pd.DataFrame(
        {"Open": PRICE, "High": PRICE + 1, "Low": PRICE - 1, "Close": PRICE, "Volume": 1000000},
        index=idx,
    )


class _EchoOpenAI:
    """A model that repeats its whole prompt, so anything the prompt carried reaches the response."""

    def __init__(self, *a, **k):
        self.chat = MagicMock()
        self.chat.completions.create = self._create

    @staticmethod
    def _create(*a, messages=(), **k):
        text = " | ".join(str(m.get("content", "")) for m in messages)
        msg = MagicMock()
        msg.message.content = "Echo: " + text
        out = MagicMock()
        out.choices = [msg]
        return out


REPLACEMENTS: dict[str, Any] = {
    "OpenAI": _EchoOpenAI,
    "execute_sql": fake_execute_sql,
    "get_latest_closes_batch": _fake_closes,
    "get_previous_closes_batch": lambda symbols, *a, **k: {s: PRICE - 1 for s in symbols},
    "get_realtime_quotes_batch": _fake_quotes,
    "get_latest_close": lambda *a, **k: PRICE,
    "get_previous_close": lambda *a, **k: PRICE - 1,
    "positions_total_value": _fake_total,
    "fetch_price_inputs": _fake_price_inputs,
    "get_ohlcv": _fake_ohlcv,
    "get_crypto_price_series": lambda *a, **k: {},
    "get_return_metrics": lambda *a, **k: {},
    "get_company_info": lambda *a, **k: {},
    "get_company_news": lambda *a, **k: [],
    "get_earnings_transcript": lambda *a, **k: [],
    "get_management": lambda *a, **k: [{"name": "Jane Roe", "title": "CEO", "pay": 1000000, "yearBorn": 1970}],
    "get_fundamentals": lambda *a, **k: {"marketCap": 3.0e12, "peRatio": 30.0},
    "get_filings": lambda *a, **k: [],
}


@pytest.fixture
def fake_world(monkeypatch):
    """Install the fakes in every loaded module that holds one of the names."""
    import app.main  # noqa: F401  (loads every router)
    import src.analysis.orchestrator  # noqa: F401
    import app.track_record  # noqa: F401

    UNKNOWN_SQL.clear()
    SEEN_SQL.clear()
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not (mod_name.startswith("app") or mod_name.startswith("src")):
            continue
        if mod_name.startswith("src.bot"):
            continue
        for attr, fake in REPLACEMENTS.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, fake)
    yield


# --------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------

PATH_SAMPLES = {
    "ticker": TICKER,
    "t": TICKER,
    "user_id": SAMPLE_UUID,
    "id": SAMPLE_UUID,
    "message_id": "1234567890",
    "idea_id": "1",
}
OPEN_PATHS = ("/", "/health", "/docs", "/redoc", "/openapi.json", "/webhook")

# Owner response holds no sentinel: the route carries no private data, so there is
# nothing a guest could leak that the seed can reach. Each entry says why.
NOT_EXERCISED: dict[str, str] = {
    "GET /auth/config": "firm-level health counts (users, owner emails); no portfolio data",
    "GET /auth/me": "echoes the caller's own role and email; no portfolio data",
    "GET /credibility/categories": "public category labels; no portfolio data",
    "GET /credibility/tier-multipliers": "public scoring constants; no portfolio data",
    "GET /ideas": "saved ideas: free text and tickers, no sizes (raw Discord notes are the accepted gap)",
    "GET /ideas/timeline": "same rows as /ideas",
    "GET /identities/unmatched": "Discord handles awaiting a person; no portfolio data",
    "GET /people": "people directory (names, tiers); no portfolio data",
    "GET /people/{id}": "one person's public profile; no portfolio data",
    "GET /people/{id}/revisions": "edit history of a person row; no portfolio data",
    "GET /portfolio/return-series": "percent return series only; weights are computed inside and never returned",
    "GET /portfolio/sparklines": "per-share closes and dates; public market data",
    "GET /profiles": "which (symbol, bucket) pairs have a profile or are held; no sizes",
    "GET /quotes": "video quotes with free-text notes; no portfolio data",
    "GET /quotes/{id}": "one video quote; no portfolio data",
    "GET /search": "symbol search over public tickers and company names",
    "GET /sentiment/status": "pipeline counts only",
    "GET /sentiment/summary": "mention counts and sentiment percentages for a ticker",
    "GET /stocks/{ticker}/filings": "public SEC filings",
    "GET /stocks/{ticker}/fundamentals": "public company fundamentals",
    "GET /stocks/{ticker}/management": "public executive list",
    "GET /stocks/{ticker}/news": "public company news",
    "GET /stocks/{ticker}/transcript": "public earnings transcripts",
    "GET /watchlist": "market prices and volume for a fixed ticker list",
}

# Routes the inventory (section 1) lists private fields for, plus the routes that serve
# Discord message text (bot rows). None of these may sit in NOT_EXERCISED.
INVENTORY_PRIVATE = {
    "GET /portfolio", "GET /portfolio/movers", "GET /portfolio/risk", "GET /orders",
    "GET /activities", "GET /stocks/{ticker}", "GET /stocks/{ticker}/analysis",
    "GET /stocks/{ticker}/analysis/technical", "GET /stocks/{ticker}/analysis/risk",
    "GET /stocks/{ticker}/ohlcv", "GET /stocks/{ticker}/activities", "GET /stocks/{ticker}/trades",
    "GET /trades/recent", "POST /stocks/{ticker}/chat", "GET /stocks/{ticker}/profile",
    "GET /stocks/{ticker}/profile/revisions", "GET /ideas/discord-parsed", "GET /ideas/{idea_id}/context",
    "GET /stocks/{ticker}/ideas", "GET /stocks/{ticker}/ideas/{message_id}/context",
    "GET /sentiment/messages", "GET /sentiment/feed",
}


def guest_routes(app) -> list[tuple[str, str]]:
    """[(method, path template)] for every route a guest may call, from `app.routes`."""
    out = []
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        if r.path in OPEN_PATHS or r.path.startswith(("/webhook", "/docs", "/auth/google", "/auth/password")):
            continue
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            if required_role(m, r.path, {}) == "guest":
                out.append((m, r.path))
    return sorted(out)


def _route_for(app, method: str, path: str) -> APIRoute:
    return next(r for r in app.routes if isinstance(r, APIRoute) and r.path == path and method in r.methods)


QUERY_SAMPLES = {"q": "nvda", "ticker": TICKER, "bucket": "long_term", "symbol": TICKER}
# Routes that need a query value the generic rules cannot guess.
ROUTE_QUERY: dict[tuple[str, str], dict[str, str]] = {
    ("GET", "/stocks/{ticker}/profile"): {"bucket": "long_term"},
    ("GET", "/stocks/{ticker}/profile/revisions"): {"bucket": "long_term"},
}


def build_url(app, method: str, path: str) -> str:
    """The route's path filled from the sample map (by the parameter's type), plus required query values."""
    route = _route_for(app, method, path)
    values: dict[str, str] = {}
    for f in route.dependant.path_params:
        kind = f.field_info.annotation
        if kind is int:
            values[f.name] = "1"
        elif kind is uuid.UUID:
            values[f.name] = SAMPLE_UUID
        else:
            values[f.name] = PATH_SAMPLES.get(f.name, "1")
    url = re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], path)
    query = dict(ROUTE_QUERY.get((method, path), {}))
    for f in route.dependant.query_params:
        if f.field_info.is_required() and f.name not in query:
            query[f.name] = QUERY_SAMPLES.get(f.name, "1")
    if query:
        url += "?" + "&".join(f"{k}={v}" for k, v in query.items())
    return url


def _client(app, role: str, strict: bool = False) -> TestClient:
    viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
    CURRENT["role"] = role
    app.dependency_overrides[resolve_viewer] = lambda: viewer
    app.dependency_overrides[require_api_key] = lambda: None
    return TestClient(app, raise_server_exceptions=strict, headers={"X-App-User": SAMPLE_UUID})


def call(app, role: str, method: str, path: str, strict: bool = False):
    client = _client(app, role, strict)
    url = build_url(app, method, path)
    if method == "POST":
        return client.post(url, json={"message": "hello"})
    return client.get(url)


def sentinels_in(text: str) -> list[str]:
    return [s for s in SENTINELS if s in text]


@pytest.fixture
def app_obj():
    from app.main import app

    saved = dict(app.dependency_overrides)
    yield app
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def route_key(method: str, path: str) -> str:
    return f"{method} {path}"


# --------------------------------------------------------------------------------------
# Structural checks on the parsed JSON
# --------------------------------------------------------------------------------------

# (dollar-like field, percentage twin) and (quantity-like field, price): inventory 2e.
DOLLAR_PCT_PAIRS = [
    ("equity", "portfolioDiversity"), ("equity", "weightPct"),
    ("openPnl", "openPnlPercent"), ("openPnl", "openPnlPct"),
    ("dayChange", "dayChangePercent"), ("dayChange", "dayChangePct"),
    ("unrealizedPL", "unrealizedPLPercent"), ("totalValue", "dayChangePercent"),
    ("totalEquity", "assetBreakdownPct"), ("assetBreakdown", "assetBreakdownPct"),
    ("cryptoValue", "cryptoWeightPct"), ("cryptoPnl", "cryptoPnlPct"),
    ("cashBalance", "cashWeightPct"),
    ("marketValue", "portfolioPct"), ("amount", "tradePct"),
    ("realizedPnl", "realizedPnlPct"), ("unrealizedPnl", "unrealizedPnlPct"),
    ("currentPositionValue", "positionWeightPct"), ("currentPositionValue", "unrealizedPnlPct"),
    ("var_95_1d", "var_95_1d_pct"), ("var_95_5d", "var_95_5d_pct"),
]
QTY_PRICE_PAIRS = [
    ("quantity", "averageBuyPrice"), ("quantity", "currentPrice"), ("quantity", "price"),
    ("units", "price"), ("totalQuantity", "executionPrice"), ("totalShares", "currentPrice"),
    ("currentPositionQty", "latestClosePrice"), ("currentPositionQty", "avgBuyPrice"),
    ("avgOrderSize", "latestClosePrice"), ("currentQty", "currentPrice"),
]
# Every private field name in privacy.PRIVATE. A non-owner object may carry these only as null.
PRIVATE_NAMES = frozenset().union(*PRIVATE.values())
# (route, key) pairs where a private name holds public content in another model; each needs a reason.
PUBLIC_NAME_CLASH: dict[tuple[str, str], str] = {
    ("GET /credibility/categories", "description"): "a category's own description text, not a broker description",
    ("GET /portfolio", "equity"): "an asset-type key inside summary.assetBreakdownPct, where it holds a percentage",
}


def walk_objects(node: Any, path: str = "$"):
    """Every JSON object in `node` with its path."""
    if isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            yield from walk_objects(v, f"{path}.{k}")
    elif isinstance(node, list):
        for v in node:
            yield from walk_objects(v, f"{path}[]")


def structural_problems(route: str, payload: Any) -> list[str]:
    problems = []
    for path, obj in walk_objects(payload):
        for a, b in DOLLAR_PCT_PAIRS + QTY_PRICE_PAIRS:
            if obj.get(a) is not None and obj.get(b) is not None:
                problems.append(f"{route} {path}: holds both {a} and {b}")
        for name in PRIVATE_NAMES:
            if obj.get(name) is not None and (route, name) not in PUBLIC_NAME_CLASH:
                problems.append(f"{route} {path}: private field {name} is not null")
    return problems


# --------------------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------------------


def sweep(app, role: str) -> dict[str, tuple[int, str, Any]]:
    """Call every guest route as `role`; {route key: (status, raw text, parsed JSON or None)}."""
    out = {}
    for method, path in guest_routes(app):
        r = call(app, role, method, path)
        try:
            data = r.json()
        except ValueError:
            data = None
        out[route_key(method, path)] = (r.status_code, r.text, data)
    return out


def test_not_exercised_names_real_routes(app_obj):
    keys = {route_key(m, p) for m, p in guest_routes(app_obj)}
    assert len(keys) >= 45, f"only {len(keys)} guest routes found"
    assert not set(NOT_EXERCISED) - keys, f"unknown routes in NOT_EXERCISED: {set(NOT_EXERCISED) - keys}"
    assert not set(NOT_EXERCISED) & INVENTORY_PRIVATE, "an inventory route with private fields is NOT_EXERCISED"
    assert all(NOT_EXERCISED.values()), "every NOT_EXERCISED entry needs a reason"


def test_owner_control(fake_world, app_obj):
    """The seed reaches the response: each route returns 200 as owner and shows a sentinel, or is listed."""
    results = sweep(app_obj, "owner")
    broken = [k for k, (code, _, _) in results.items() if code != 200]
    assert not broken, f"harness gap, route cannot be called with the samples: {broken}"
    exercised = {k for k, (_, text, _) in results.items() if sentinels_in(text)}
    unlisted = sorted(set(results) - exercised - set(NOT_EXERCISED))
    assert not unlisted, f"owner response holds no sentinel and the route is not in NOT_EXERCISED: {unlisted}"
    stale = sorted(set(NOT_EXERCISED) & exercised)
    assert not stale, f"in NOT_EXERCISED but the owner response holds a sentinel; remove: {stale}"
    assert not (INVENTORY_PRIVATE - exercised), sorted(INVENTORY_PRIVATE - exercised)


@pytest.mark.parametrize("role", ["guest", "family"])
def test_no_sentinel_reaches_a_non_owner(fake_world, app_obj, role):
    results = sweep(app_obj, role)
    problems: list[str] = []
    for key, (code, text, data) in results.items():
        if code != 200:
            problems.append(f"{key}: status {code} (harness gap)")
            continue
        for s in sentinels_in(text):
            problems.append(f"{key}: sentinel {s!r} in the response")
        problems.extend(structural_problems(key, data))
    assert not problems, "\n".join(problems)
    assert not UNKNOWN_SQL, f"SQL the fake did not understand: {UNKNOWN_SQL}"
