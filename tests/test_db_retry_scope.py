"""_execute_query retries connection failures only.

It retried every SQLAlchemyError, so a syntax error, a missing table or an integrity
error was run three times with 1 s + 2 s sleeps before it surfaced (backlog 11/16).
"""

from unittest.mock import patch

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

import src.db as db


class _Engine:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def connect(self):
        self.calls += 1
        raise self.exc

    begin = connect

    def dispose(self):
        pass


@pytest.mark.parametrize(
    "exc",
    [
        IntegrityError("INSERT", {}, Exception("duplicate key")),
        ProgrammingError("SELECT", {}, Exception('relation "x" does not exist')),
    ],
)
def test_statement_errors_are_not_retried(exc):
    engine = _Engine(exc)
    with patch.object(db, "get_sync_engine", return_value=engine), patch.object(db.time, "sleep") as sleep:
        with pytest.raises(type(exc)):
            db._execute_query("SELECT 1")
    assert engine.calls == 1
    sleep.assert_not_called()


def test_connection_errors_are_still_retried():
    engine = _Engine(OperationalError("SELECT", {}, Exception("server closed the connection")))
    with patch.object(db, "get_sync_engine", return_value=engine), patch.object(db.time, "sleep"):
        with pytest.raises(OperationalError):
            db._execute_query("SELECT 1")
    assert engine.calls == 3
