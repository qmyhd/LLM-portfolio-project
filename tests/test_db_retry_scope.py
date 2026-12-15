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


def test_internal_error_is_retried_for_reads_only():
    from sqlalchemy.exc import InternalError

    exc = InternalError("SELECT", {}, Exception("server closed the connection unexpectedly"))
    read = _Engine(exc)
    with patch.object(db, "get_sync_engine", return_value=read), patch.object(db, "get_connection", side_effect=exc), patch.object(db.time, "sleep"):
        with pytest.raises(InternalError):
            db._execute_query("SELECT 1")
    # a write may already have run: it is not replayed
    write = _Engine(exc)
    with patch.object(db, "get_sync_engine", return_value=write), patch.object(db.time, "sleep") as sleep:
        with pytest.raises(InternalError):
            db._execute_query("INSERT INTO t VALUES (1)")
    assert write.calls == 1
    sleep.assert_not_called()


def test_internal_error_read_attempts_three_times():
    from sqlalchemy.exc import InternalError

    exc = InternalError("SELECT", {}, Exception("boom"))
    calls = []

    def conn():
        calls.append(1)
        raise exc

    with patch.object(db, "get_sync_engine", return_value=_Engine(exc)), patch.object(db, "get_connection", side_effect=conn), patch.object(db.time, "sleep"):
        with pytest.raises(InternalError):
            db._execute_query("SELECT 1")
    assert len(calls) == 3
