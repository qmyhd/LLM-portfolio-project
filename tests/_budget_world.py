"""A fake database and a fake Yahoo that count what a request costs: 30 holdings, two of them
crypto, one equity (NOBARS) without stored bars."""

import threading
from contextlib import ExitStack
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

EQUITIES = [f"EQ{i:02d}" for i in range(27)]
NO_BARS = "NOBARS"
CRYPTO = ["BTC", "SOL"]
HELD = [*EQUITIES, NO_BARS, *CRYPTO]
SQL_MODULES = (
    "app.routes.portfolio", "app.portfolio_total", "app.warm", "src.price_service",
    "src.trade_story.prices", "src.return_metrics",
)


class Row(tuple):
    """Reads like a SQLAlchemy Row: by position and through `_mapping`."""

    def __new__(cls, **kw):
        row = super().__new__(cls, kw.values())
        row._mapping = kw
        return row


def sessions(count: int) -> list[date]:
    """The last `count` weekdays before today, oldest first."""
    out, d = [], date.today()
    while len(out) < count:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return out[::-1]


class World:
    def __init__(self):
        self.sql: list[str] = []
        self.yahoo: list[tuple[str, str]] = []  # (what, yahoo symbol)
        self.gate = threading.Event()  # Yahoo answers once this is set
        self.gate.set()
        self.down = False
        days = sessions(300)
        self.bars = {s: [(d, 100.0 + i + n * 0.1) for n, d in enumerate(days)] for i, s in enumerate(EQUITIES)}

    # ---- database
    def execute_sql(self, query, params=None, fetch_results=False, **_):
        q, p = " ".join(str(query).split()), params or {}
        self.sql.append(q)
        if "to_regclass" in q:
            return [Row(ok=True)]
        if "FROM stock_splits" in q:
            return []
        if "FROM ohlcv_daily" in q:
            return self._bars(q, p)
        if "MAX(sync_timestamp)" in q:
            return [Row(last_update="2026-12-15T12:00:00+00:00")]
        if "FROM account_balances" in q:
            return [Row(total_cash=1000, total_buying_power=1000)]
        if "connection_status" in q and "FROM accounts" in q and "positions" not in q:
            return [Row(status="connected")]
        if "SUM(p.quantity)" in q:
            return [Row(symbol=s, quantity=10) for s in HELD]
        if "DISTINCT" in q:
            return [Row(symbol=s) for s in HELD]
        if "FROM positions" in q:
            return [
                Row(symbol=s, quantity=10, average_cost=90, snaptrade_price=105, raw_symbol=s, account_id="ACC-1",
                    exchange_code=None, asset_type="equity", company_name=s)
                for s in HELD
            ]
        raise AssertionError(f"unexpected SQL: {q[:120]}")

    def _bars(self, q, p):
        if "latest_dates" in q:  # the query GET /portfolio used before this change
            return [Row(symbol=s, close=self.bars[s][-1][1]) for s in p["symbols"] if s in self.bars]
        if "LIMIT 1" in q:
            return [Row(close=c) for _, c in self.bars.get(p["symbol"], [])[-1:]]
        if "LATERAL" in q:
            n = p.get("bars", 2)
            return [Row(symbol=s, date=d, close=c) for s in p["symbols"] for d, c in self.bars.get(s, [])[-n:]]
        lo, hi = (date.fromisoformat(str(p[k])) for k in ("start_date", "end_date"))
        if "symbols" in p:
            return [
                Row(symbol=s, date=d, close=c)
                for s in p["symbols"] for d, c in self.bars.get(s, []) if lo <= d <= hi
            ]
        return [Row(date=d, open=c, high=c, low=c, close=c, volume=1)
                for d, c in self.bars.get(p["symbol"], []) if lo <= d <= hi]

    # ---- Yahoo
    def _call(self, what, symbol):
        self.yahoo.append((what, symbol))
        self.gate.wait(20)
        if self.down:
            raise ConnectionError("Yahoo is down")

    def ticker(self, symbol):
        world = self

        class Ticker:
            @property
            def info(self):
                world._call("info", symbol)
                return {"regularMarketPrice": 50.0, "regularMarketPreviousClose": 40.0, "shortName": symbol}

            def history(self, **_):
                world._call("history", symbol)
                days = sessions(300)
                return pd.DataFrame({"Close": [50.0 + n * 0.1 for n in range(300)]}, index=pd.to_datetime(days))

        return Ticker()

    def tickers(self, symbols):
        return SimpleNamespace(tickers={s: self.ticker(s) for s in symbols.split()})

    def installed(self) -> ExitStack:
        import importlib

        stack = ExitStack()
        for name in SQL_MODULES:
            try:
                importlib.import_module(name)
            except ModuleNotFoundError:
                continue
            stack.enter_context(patch(f"{name}.execute_sql", side_effect=self.execute_sql))
        stack.enter_context(patch("yfinance.Ticker", side_effect=self.ticker))
        stack.enter_context(patch("yfinance.Tickers", side_effect=self.tickers))
        return stack

    def spent(self, call):
        """(result, queries, Yahoo calls) of `call`, counted up to the moment it returns."""
        sql, yahoo = len(self.sql), len(self.yahoo)
        result = call()
        return result, len(self.sql) - sql, len(self.yahoo) - yahoo
