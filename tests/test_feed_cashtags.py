"""The research feed must hand out bare tickers, never cashtags.

`discord_messages.tickers_detected` stores "$CRWV, $MU". On 11/17/2026 the
feed passed the `$` through, the frontend linked to /stock/%24CRWV, and the
stock page showed "This symbol doesn't exist".
"""

from app.routes.sentiment import _parse_tickers_field


def test_cashtags_are_stripped():
    assert _parse_tickers_field("$SPY, $QQQ, $CRWV") == ["SPY", "QQQ", "CRWV"]


def test_mixed_and_list_input():
    assert _parse_tickers_field(["$crwv", "MU", " $ mu "]) == ["CRWV", "MU"]


def test_lone_dollar_and_blanks_dropped():
    assert _parse_tickers_field("$, , $CBRS,") == ["CBRS"]


def test_empty():
    assert _parse_tickers_field(None) == []
    assert _parse_tickers_field("") == []
