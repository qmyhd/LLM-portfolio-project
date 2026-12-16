from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def client():
    with patch.dict("os.environ", {"DISABLE_AUTH": "true"}):
        from fastapi.testclient import TestClient

        from app.main import app
        with TestClient(app) as c:
            yield c


def _mock_row(data: dict):
    row = MagicMock()
    row._mapping = data
    return row


@patch("app.routes.portfolio.load_splits_by_symbol", return_value={})
@patch("app.routes.portfolio.get_crypto_price_series_batch")
@patch("app.routes.portfolio.get_closes_batch")
@patch("app.routes.portfolio.execute_sql")
def test_return_series_equity_only(mock_sql, mock_closes, mock_crypto, _splits, client):
    mock_sql.return_value = [_mock_row({"symbol": "AAPL", "quantity": 10})]
    mock_closes.return_value = {"AAPL": {"2026-05-01": 100.0, "2026-05-02": 110.0}}
    mock_crypto.return_value = {}

    resp = client.get("/portfolio/return-series?period=1M")
    assert resp.status_code == 200
    data = resp.json()
    assert data["period"] == "1M"
    assert data["points"][0]["returnPct"] == 0.0
    assert data["periodReturnPct"] == 10.0
    mock_crypto.assert_not_called()  # equity symbol must not hit crypto fetch


@patch("app.routes.portfolio.load_splits_by_symbol", return_value={})
@patch("app.routes.portfolio.get_crypto_price_series_batch")
@patch("app.routes.portfolio.get_closes_batch")
@patch("app.routes.portfolio.execute_sql")
def test_return_series_routes_crypto(mock_sql, mock_closes, mock_crypto, _splits, client):
    mock_sql.return_value = [_mock_row({"symbol": "BTC", "quantity": 2})]
    mock_closes.return_value = {}
    mock_crypto.return_value = {"BTC": {"2026-05-01": 100.0, "2026-05-02": 120.0}}

    resp = client.get("/portfolio/return-series?period=1W")
    assert resp.status_code == 200
    data = resp.json()
    assert data["periodReturnPct"] == 20.0
    mock_crypto.assert_called_once()
    assert mock_closes.call_args.args[0] == []  # crypto symbol must not hit Databento OHLCV


@patch("app.routes.portfolio.load_splits_by_symbol")
@patch("app.routes.portfolio.get_crypto_price_series_batch")
@patch("app.routes.portfolio.get_closes_batch")
@patch("app.routes.portfolio.execute_sql")
def test_return_series_adjusts_raw_closes_for_a_split(mock_sql, mock_closes, mock_crypto, mock_splits, client):
    """ohlcv_daily stores raw closes. A 10-for-1 split inside the window must not read as -90%."""
    from datetime import date

    from src.yahoo_history import Split

    mock_sql.return_value = [_mock_row({"symbol": "NVDA", "quantity": 100})]
    mock_closes.return_value = {"NVDA": {"2026-06-05": 1000.0, "2026-06-06": 1100.0, "2026-06-09": 112.0}}
    mock_crypto.return_value = {}
    mock_splits.return_value = {"NVDA": [Split(date(2026, 6, 9), 10.0)]}

    resp = client.get("/portfolio/return-series?period=1M")
    assert resp.status_code == 200
    data = resp.json()
    assert [p["returnPct"] for p in data["points"]] == [0.0, 10.0, 12.0]
    assert data["periodReturnPct"] == 12.0


@patch("app.routes.portfolio.get_crypto_price_series_batch")
@patch("app.routes.portfolio.get_closes_batch")
@patch("app.routes.portfolio.execute_sql")
def test_return_series_empty_portfolio(mock_sql, mock_closes, mock_crypto, client):
    mock_sql.return_value = []
    resp = client.get("/portfolio/return-series?period=3M")
    assert resp.status_code == 200
    data = resp.json()
    assert data["points"] == []
    assert data["periodReturnPct"] is None  # nothing to measure is not a flat month


@patch("app.routes.portfolio.load_splits_by_symbol")
@patch("src.price_service.execute_sql")
@patch("app.routes.portfolio.execute_sql")
def test_sparklines_adjust_raw_closes_for_a_split(mock_sql, mock_closes_sql, mock_splits, client):
    from datetime import date

    from src.yahoo_history import Split

    held = [_mock_row({"symbol": "NVDA"})]
    closes = [
        _mock_row({"symbol": "NVDA", "date": date(2026, 6, 5), "close": 1000.0}),
        _mock_row({"symbol": "NVDA", "date": date(2026, 6, 8), "close": None}),
        _mock_row({"symbol": "NVDA", "date": date(2026, 6, 9), "close": 110.0}),
    ]
    mock_sql.return_value = held
    mock_closes_sql.return_value = closes
    mock_splits.return_value = {"NVDA": [Split(date(2026, 6, 9), 10.0)]}

    resp = client.get("/portfolio/sparklines?period=1M")
    assert resp.status_code == 200
    line = resp.json()["sparklines"][0]
    assert line["dates"] == ["2026-06-05", "2026-06-09"]
    assert line["closes"] == [100.0, 110.0]


def _series(client, held, closes, crypto):
    with (
        patch("app.routes.portfolio.execute_sql", return_value=[_mock_row({"symbol": s, "quantity": 1}) for s in held]),
        patch("app.routes.portfolio.load_splits_by_symbol", return_value={}),
        patch("app.routes.portfolio.get_closes_batch", return_value=closes),
        patch("app.routes.portfolio.get_crypto_price_series_batch", return_value=crypto),
    ):
        resp = client.get("/portfolio/return-series?period=1M")
    assert resp.status_code == 200
    return resp.json()


def test_return_series_names_what_the_curve_leaves_out(client):
    closes = {"AAPL": {"2026-05-01": 100.0, "2026-05-02": 110.0}, "ZERO": {"2026-05-01": 0.0}}
    data = _series(client, ["SOL", "AAPL", "ZERO", "NEWCO", "BTC"], closes, {"SOL": {}})
    assert data["missing"] == ["BTC", "NEWCO", "SOL", "ZERO"]  # no series, an empty one, or no usable close
    assert data["periodReturnPct"] == 10.0


def test_return_series_missing_is_empty_when_complete_and_everything_when_nothing_is_known(client):
    closes = {"AAPL": {"2026-05-01": 100.0, "2026-05-02": 110.0}}
    crypto = {"BTC": {"2026-05-01": 100.0, "2026-05-02": 110.0}}
    assert _series(client, ["AAPL", "BTC"], closes, crypto)["missing"] == []
    nothing = _series(client, ["AAPL", "BTC"], {}, {})
    assert nothing["missing"] == ["AAPL", "BTC"] and nothing["points"] == []
    assert nothing["periodReturnPct"] is None
    flat = _series(client, ["AAPL"], {"AAPL": {"2026-05-01": 100.0, "2026-05-02": 100.0}}, {})
    assert flat["periodReturnPct"] == 0.0  # a real zero stays a zero
    assert _series(client, [], {}, {})["missing"] == []
