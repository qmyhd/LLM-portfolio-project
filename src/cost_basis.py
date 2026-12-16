"""What shares cost and what their sales made: the one place both are worked out.

Rows are dicts from `activities` and `orders` with the keys symbol, side, units, price, amount,
executed_at, source and, when known, account_id, description, option_type, option_ticker.
SnapTrade stores SELL units as negative numbers and order quantities as positive ones, so the
sign is never read: the side says which way shares moved.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from src.market_data_service import _CRYPTO_SYMBOLS
from src.trade_story.prices import ET, adjust_factor
from src.yahoo_history import Split

# SnapTrade rolls option trades into `activities` under the underlying's symbol, as BUY or SELL;
# the description gives them away:
#   "2024-05-17 00:00:00 LONG CALL 1.000 units of NVDA @ $123.00 (OPEN)"
OPTION_DESC_MARKERS = ("LONG CALL", "SHORT CALL", "LONG PUT", "SHORT PUT", "(OPEN)", "(CLOSE)")

TRADE_SIDES = ("BUY", "SELL")
# Activity types that move shares. CONTRIBUTION and WITHDRAWAL are cash, but the ones that carry
# a symbol and units are shares moved in or out (a coin sent to a wallet, stock moved in).
SHARES_IN = ("BUY", "REI", "EXTERNAL_ASSET_TRANSFER_IN", "CONTRIBUTION")
SHARES_OUT = ("SELL", "EXTERNAL_ASSET_TRANSFER_OUT", "WITHDRAWAL")
SHARE_TYPES_SQL = ", ".join(f"'{t}'" for t in SHARES_IN + SHARES_OUT)

# Brokers round share counts: a difference this small is not a missing purchase.
ROUNDING_SHARE = 0.001
ROUNDING_UNITS = 0.001  # stocks only: a thousandth of a coin can be real money


def safe_float_optional(value: Any) -> float | None:
    """Convert value to float, returning None if None, NaN, or invalid."""
    if value is None:
        return None
    try:
        f = float(value)
        return None if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return None


def side_of(trade: dict) -> str:
    return (trade.get("side") or "").upper()


def is_option_row(trade: dict) -> bool:
    """True for an option contract, which is not a share. Orders have no description; theirs is
    the option columns."""
    if trade.get("option_ticker") or trade.get("option_type"):
        return True
    desc = (trade.get("description") or "").upper()
    return any(marker in desc for marker in OPTION_DESC_MARKERS)


def trade_day(value: Any) -> date | None:
    """The New York date of a fill. A timestamp of exactly midnight UTC is a bare trade date
    (converting it would move a split-day trade to the day before)."""
    if not isinstance(value, datetime):
        if isinstance(value, date):
            return value
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        return value.date()
    utc = value.astimezone(UTC)
    if (utc.hour, utc.minute, utc.second) == (0, 0, 0):
        return utc.date()
    return value.astimezone(ET).date()


def round_minute(dt_str: Any) -> str | None:
    """Truncate a datetime or its text to the minute, "YYYY-MM-DD HH:MM", for matching rows."""
    if not dt_str:
        return None
    return str(dt_str).replace("T", " ").split("+")[0].split(".")[0][:16]


def dedup_key(
    symbol: str, executed_at: Any, side: str | None, units: Any, amount: Any, account_id: Any = None
) -> str:
    """Key on which an order and the activity reporting it agree.

    Activities store fee-inclusive net amounts while orders store gross (price * filled_quantity),
    so amounts differ by a few cents. Units match exactly across both sources, so they are used
    when present, and the amount only for rows without shares (DIVIDEND/FEE/etc.). The side keeps
    a DIVIDEND and a BUY apart; the account keeps one trade made in two accounts as two trades.
    """
    minute = round_minute(executed_at) or "none"
    units_f = safe_float_optional(units)
    qty_key = f"u:{abs(round(units_f, 4))}" if units_f else f"a:{round(amount, 2)}"
    return f"{symbol.upper()}|{minute}|{(side or '').upper() or '?'}|{qty_key}|{account_id or ''}"


def merge_and_dedup(activities: list[dict], orders: list[dict]) -> list[dict]:
    """Merge activities + orders, newest first, dropping each order that an activity already reports.

    The activity is kept (it has the fee). Every activity is its own trade, so two equal
    purchases in the same minute stay two, and one activity cancels one order. An order also
    counts as reported when its fills in that minute are separate activities adding up to it.
    """

    def key(t: dict) -> str:
        return dedup_key(
            t["symbol"], t.get("executed_at"), t.get("side"), t.get("units"),
            t.get("amount", 0), t.get("account_id"),
        )

    def slot(t: dict) -> tuple:
        return (t["symbol"].upper(), round_minute(t.get("executed_at")), side_of(t), str(t.get("account_id") or ""))

    def size(t: dict) -> float:
        return abs(safe_float_optional(t.get("units")) or 0.0)

    unmatched = Counter(key(a) for a in activities)
    fills: dict[tuple, float] = defaultdict(float)  # units of activities not matched yet
    for a in activities:
        fills[slot(a)] += size(a)

    rest = []
    for o in orders:
        if unmatched[key(o)] > 0:
            unmatched[key(o)] -= 1
            fills[slot(o)] -= size(o)
        else:
            rest.append(o)

    merged = list(activities)
    for o in rest:
        if size(o) and math.isclose(fills[slot(o)], size(o), rel_tol=1e-4):
            fills[slot(o)] = 0.0
        else:
            merged.append(o)
    merged.sort(key=lambda t: t.get("executed_at") or "", reverse=True)
    return merged


def _cost_in(side: str, units: float, price: float | None, amount: Any) -> float | None:
    """What shares coming in cost, or None when that is not known."""
    if side == "BUY":
        return None if price is None else units * price
    if side == "REI":  # the dividend that bought them
        return abs(safe_float_optional(amount) or 0.0) or (units * price if price else None)
    return None


def walk_cost_basis(trades: list[dict], splits: dict[str, list[Split]] | None = None) -> None:
    """Annotate each row in-place by walking every row that moves shares, oldest first, separately
    for each symbol and account (a sale uses the cost of the account it was made in).

    Average cost: a BUY, or a reinvested dividend (REI), adds its cost and shares; shares going out
    leave at the average cost just before, so the rest keep the same average. Shares moved in from
    elsewhere, or bought at no recorded price, have an unknown cost, and so does every sale until
    they are gone. The walk runs on today's share count (`splits`); per-share figures are written
    on the share count of the trade itself, like its own price:

        - `split_factor`: today's price scale / the trade's (0.1 before a 10-for-1 split)
        - `basis_at_trade`: average cost per share after shares came in, before they went out
        - `opened_at`: the first BUY of the holding this row belongs to
        - `basis_unknown`: True when the cost can't be known: some shares held have no known cost,
          more was sold than is on record (beyond rounding), or shares came in only after the sale
          (so today's average cost describes different shares)
        - `held_after`, `unknown_after`, `cost_after`: shares held, how many of them have no known
          cost, and the cost of the others, on today's share count

    Options, and rows without units, are skipped.
    """
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in trades:
        sym = (t.get("symbol") or "").upper()
        if sym:
            groups[(sym, str(t.get("account_id") or ""))].append(t)

    for (sym, _account), group in groups.items():
        # At the same moment (often a bare date) shares come in before they go out.
        group.sort(key=lambda t: (str(t.get("executed_at") or ""), side_of(t) in SHARES_OUT))
        sym_splits = (splits or {}).get(sym, [])
        smallest = 0.0 if sym in _CRYPTO_SYMBOLS else ROUNDING_UNITS
        held = unknown = cost = 0.0
        opened_at = None
        no_basis: list[dict] = []  # sales so far with nothing on record before them
        for t in group:
            side = side_of(t)
            day = trade_day(t.get("executed_at")) if sym_splits else None
            factor = adjust_factor(sym_splits, day) if day else 1.0
            t["split_factor"] = factor
            raw_units = abs(safe_float_optional(t.get("units")) or 0.0)
            if not raw_units or side not in SHARES_IN + SHARES_OUT or is_option_row(t):
                continue
            units = raw_units / factor

            def rounding(n: float, least: float = smallest / factor) -> float:
                return max(n * ROUNDING_SHARE, least)

            if side in SHARES_IN:
                for s in no_basis:
                    s["basis_unknown"] = True
                no_basis = []
                added = _cost_in(side, raw_units, safe_float_optional(t.get("price")), t.get("amount"))
                held += units
                if added is None:
                    unknown += units
                else:
                    cost += added
                if side == "BUY" and opened_at is None:
                    opened_at = t.get("executed_at")
            elif held == 0:
                if side == "SELL":
                    t["basis_at_trade"] = None
                    no_basis.append(t)
                continue

            known = held - unknown
            t["basis_at_trade"] = cost / known / factor if known > 0 else None
            t["opened_at"] = opened_at
            if unknown > rounding(held):
                t["basis_unknown"] = True

            if side in SHARES_OUT:
                if units - held > rounding(units):
                    t["basis_unknown"] = True
                left = held - units
                if left <= max(held * 1e-6, min(smallest / factor, held * 0.01)):
                    held = unknown = cost = 0.0  # flat, allowing for rounding
                    opened_at = None
                else:
                    cost *= left / held
                    unknown *= left / held
                    held = left
            t["held_after"], t["unknown_after"], t["cost_after"] = held, unknown, cost


@dataclass(frozen=True)
class Sale:
    """One sale of shares with a known cost, in dollars."""

    trade: dict
    cost: float
    pnl: float

    @property
    def pct(self) -> float:
        return self.pnl / self.cost * 100


def sale_result(trade: dict, fallback_basis: float | None = None) -> Sale | None:
    """What a walked SELL made, or None when its price or cost is not known.

    `fallback_basis` (per share, on the trade's share count) is used when nothing was on record
    before the sale. A price more than 10 times off the cost means a split is missing from
    `stock_splits`: no result rather than a phantom +900% or -90%.
    """
    price, units = safe_float_optional(trade.get("price")), safe_float_optional(trade.get("units"))
    if side_of(trade) != "SELL" or is_option_row(trade) or trade.get("basis_unknown") or not price or not units:
        return None
    basis = safe_float_optional(trade.get("basis_at_trade")) or fallback_basis
    if not basis or basis < 0 or not 0.1 <= price / basis <= 10:
        return None
    return Sale(trade, basis * abs(units), (price - basis) * abs(units))


def realized_sales(trades: list[dict]) -> list[Sale]:
    """Every sale in walked `trades` with a known cost. The track record and the position report
    count sales only through here, so leaving some out (sales made to raise cash) belongs here."""
    return [s for s in map(sale_result, trades) if s is not None]
