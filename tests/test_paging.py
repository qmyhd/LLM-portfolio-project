"""A list that fits on its page does not need a second query to be counted."""

import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.paging import known_total


@pytest.mark.parametrize(
    ("offset", "rows", "asked", "total"),
    [(0, 3, 10, 3), (20, 3, 10, 23), (0, 0, 10, 0), (0, 10, 10, None), (20, 0, 10, None)],
)
def test_known_total(offset, rows, asked, total):
    assert known_total(offset, rows, asked) == total


@pytest.mark.parametrize(
    ("module", "url"),
    [
        ("app.routes.orders", "/orders"),
        ("app.routes.ideas", "/ideas"),
        ("app.routes.activities", "/activities"),
        ("app.routes.stocks", "/stocks/NVDA/ideas"),
        ("app.routes.stocks", "/stocks/NVDA/activities"),
    ],
)
def test_a_list_that_fits_is_one_query_and_a_page_past_the_end_is_counted(module, url, monkeypatch):
    monkeypatch.setenv("DISABLE_AUTH", "true")
    counts = []

    class Count:
        _mapping = {"total": 7, "cnt": 7}

    def sql(query, params=None, fetch_results=False, **_):
        if re.search(r"SELECT\s+COUNT", query):
            counts.append(query)
            return [Count()]
        return []

    with patch(f"{module}.execute_sql", side_effect=sql):
        body = TestClient(app).get(url).json()
        assert body["total"] == 0 and counts == []
        if url != "/stocks/NVDA/ideas":  # no offset there
            assert TestClient(app).get(f"{url}?offset=50").json()["total"] == 7
            assert len(counts) == 1
