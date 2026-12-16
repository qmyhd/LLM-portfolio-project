"""A sync that could not save everything says so, in the bot and on the site."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from src.expected_schemas import EXPECTED_SCHEMAS
from src.snaptrade_collector import SnapTradeCollector


@pytest.fixture
def collector():
    with patch.object(SnapTradeCollector, "_initialize_client"):
        c = SnapTradeCollector()
    position = c.extract_position_data({"symbol": {"symbol": {"symbol": "AAPL"}}, "units": 1, "price": 10}, "acct")
    c.get_positions = lambda: pd.DataFrame([position])
    return c


def _fetch(collector, data_type):
    """Run `!fetch <data_type>` and return the title and text of the final message."""
    from src.bot.commands import snaptrade_cmd

    commands = {}
    bot = MagicMock()
    bot.command = lambda name, **_: lambda fn: commands.setdefault(name, fn)
    snaptrade_cmd.register(bot)
    message = AsyncMock()
    ctx = MagicMock(send=AsyncMock(return_value=message))
    with patch("src.snaptrade_collector.SnapTradeCollector", return_value=collector):
        asyncio.run(commands["fetch"](ctx, data_type))
    embed = message.edit.call_args.kwargs["embed"]
    return f"{embed.title} {embed.description}"


def test_bot_positions_sync_writes_only_real_columns(collector):
    with patch("src.db.execute_sql") as sql:
        assert "Sync Complete" in _fetch(collector, "positions")
    written = set(sql.call_args.args[1][0])
    assert written <= set(EXPECTED_SCHEMAS["positions"]["required_fields"])


def test_bot_positions_sync_shows_a_failed_save(collector):
    with patch("src.db.execute_sql", side_effect=RuntimeError("no such column")):
        shown = _fetch(collector, "positions")
    assert "Complete" not in shown.replace("Completed with Errors", "") and "1 positions fetched but not saved" in shown


def test_bot_full_sync_shows_partial_failures():
    c = MagicMock()
    c.collect_all_data.return_value = {"success": True, "positions": 3, "errors": ["Orders[abc]: not saved"]}
    assert "Orders[abc]: not saved" in _fetch(c, "all")


@pytest.mark.parametrize("errors, status", [([], "success"), (["Orders[abc]: not saved"], "partial")])
def test_site_sync_is_partial_when_something_was_not_saved(errors, status):
    from app.routes import portfolio

    with patch.object(portfolio, "SnapTradeCollector") as cls:
        cls.return_value.collect_all_data.return_value = {"success": True, "positions": 3, "errors": errors}
        out = portfolio.sync_portfolio()
    assert (out.status, out.errorCount) == (status, len(errors))
