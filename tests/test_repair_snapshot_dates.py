"""scripts/repair_snapshot_dates.py on a real table (SQLite)."""

import importlib
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text

ET, UTC = ZoneInfo("America/New_York"), ZoneInfo("UTC")
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repair(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    mod = importlib.import_module("repair_snapshot_dates")
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE position_snapshots (account_id TEXT, symbol TEXT, snapshot_date DATE, equity REAL, "
            "created_at TIMESTAMP, PRIMARY KEY (account_id, symbol, snapshot_date))"))

    @contextmanager
    def tx():
        with engine.begin() as conn:
            yield conn

    monkeypatch.setattr(mod, "transaction", tx)
    monkeypatch.setattr(mod._script_env, "bootstrap", lambda: None)
    monkeypatch.setattr(mod, "BACKUP_DIR", tmp_path)
    mod.engine = engine
    yield mod
    sys.modules.pop("repair_snapshot_dates", None)


def add(mod, ran_at: datetime, equity: float, stored: date | None = None, symbols=("AAPL", "BTC")):
    """What a run wrote; `stored` defaults to the old job's date, the UTC day."""
    at = ran_at.astimezone(UTC)
    with mod.engine.begin() as c:
        for s in symbols:
            c.execute(text("INSERT INTO position_snapshots VALUES ('x', :s, :d, :e, :at)"),
                      {"s": s, "d": (stored or at.date()).isoformat(), "e": equity, "at": at.strftime("%Y-%m-%d %H:%M:%S.%f")})


def table(mod) -> dict[str, float]:
    with mod.engine.connect() as c:
        return {str(d): e for d, e in c.execute(text(
            "SELECT snapshot_date, equity FROM position_snapshots WHERE symbol = 'AAPL' ORDER BY 1"))}


def night(d: int, month=12):
    return datetime(2026, month, d, 1, 3, tzinfo=ET)


def test_a_fortnight_of_old_rows(repair, capsys):
    # Equity = the day the job ran. Thu 12/3 to Tue 12/8.
    for d in (3, 4, 5, 6, 7, 8):
        add(repair, night(d), d)
    before = table(repair)

    assert repair.main([]) == 0
    out = capsys.readouterr().out
    assert table(repair) == before and "preview, nothing written" in out
    assert "Sun 2026-12-06 -> session Fri 2026-12-04     2 rows  delete, already covered" in out

    repair.main(["--apply"])
    after = table(repair)
    # Wed 2 (ran Thu), Thu 3 (ran Fri), Fri 4 (ran Sat; Sun and Mon dropped), Mon 7 (ran Tue)
    assert after == {"2026-12-02": 3, "2026-12-03": 4, "2026-12-04": 5, "2026-12-07": 8}
    assert len(list(repair.BACKUP_DIR.glob("*.csv"))) == 1

    repair.main(["--apply"])
    assert table(repair) == after
    assert "0 days moved, 0 deleted, 4 already right" in capsys.readouterr().out


def test_rows_of_the_new_job_stay(repair):
    add(repair, night(8), 8)  # old: Monday's values dated Tuesday
    add(repair, night(10), 10, stored=date(2026, 12, 9))  # new job
    add(repair, night(11), 11, stored=date(2026, 12, 10))
    repair.main(["--apply"])
    assert table(repair) == {"2026-12-07": 8, "2026-12-09": 10, "2026-12-10": 11}


def test_an_old_day_written_over_by_the_new_job_stays(repair):
    # Tuesday's old row was overwritten on Wednesday 1 AM with Tuesday's close and a new created_at.
    add(repair, night(7), 7)
    add(repair, night(9), 9, stored=date(2026, 12, 8))
    repair.main(["--apply"])
    assert table(repair) == {"2026-12-04": 7, "2026-12-08": 9}


def test_holiday_and_evening_runs(repair):
    add(repair, night(26, 11), 26)  # Thanksgiving 1 AM: Wednesday's close
    add(repair, night(27, 11), 27)  # Friday 1 AM: still Wednesday's, dropped
    add(repair, datetime(2026, 12, 1, 18, 0, tzinfo=ET), 1)  # by hand after the close: right already
    add(repair, night(2), 2)  # the same session again: the first run is kept
    add(repair, datetime(2026, 12, 3, 20, 0, tzinfo=ET), 3)  # 8 PM is already 12/4 in UTC
    repair.main(["--apply"])
    assert table(repair) == {"2026-11-25": 26, "2026-12-01": 1, "2026-12-03": 3}


def test_rows_written_by_neither_job_are_left_alone(repair, capsys):
    add(repair, night(8), 1, stored=date(2026, 6, 1))
    repair.main(["--apply"])
    assert table(repair) == {"2026-06-01": 1}
    add(repair, night(2, 6), 2)  # would have to move onto it
    assert repair.main(["--apply"]) == 1
    assert "Nothing written" in capsys.readouterr().out
    assert table(repair) == {"2026-06-01": 1, "2026-06-02": 2}


def test_a_failure_changes_nothing(repair, monkeypatch):
    for d in (3, 4):
        add(repair, night(d), d)
    real = repair.apply

    def broken(conn, plan):
        real(conn, plan)
        raise RuntimeError("lost connection")

    monkeypatch.setattr(repair, "apply", broken)
    with pytest.raises(RuntimeError):
        repair.main(["--apply"])
    assert table(repair) == {"2026-12-03": 3, "2026-12-04": 4}


def test_a_whole_year_never_collides(repair):
    start = night(1, 1)
    for i in range(365):
        add(repair, start + timedelta(days=i), i, symbols=("AAPL",))
    repair.main(["--apply"])
    days = [date.fromisoformat(d) for d in table(repair)]
    from src.market_session import is_trading_day

    assert len(days) == len(set(days)) and all(is_trading_day(d) for d in days)
