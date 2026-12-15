import importlib
import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def pipeline(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import src.env_bootstrap as eb

    monkeypatch.setattr(eb, "bootstrap_env", lambda *a, **k: None)
    sys.modules.pop("nightly_pipeline", None)
    mod = importlib.import_module("nightly_pipeline")
    monkeypatch.setattr(mod, "run_snaptrade_sync", lambda timeout=600: True)
    monkeypatch.setattr(mod, "snapshot_positions", lambda: True)
    yield mod
    sys.modules.pop("nightly_pipeline", None)


def _run_main(mod, monkeypatch, health_json="", yahoo=(True, "")):
    calls = []

    def fake_run_script(script_path, args=None, timeout=600, output=None):
        calls.append((script_path, list(args or []), timeout))
        if script_path.endswith("check_price_health.py"):
            if output is not None:
                output.append(health_json)
            return False
        if script_path.endswith("backfill_yahoo_ohlcv.py"):
            if output is not None:
                output.append(yahoo[1])
            return yahoo[0]
        return True

    monkeypatch.setattr(mod, "run_script", fake_run_script)
    import src.db

    monkeypatch.setattr(src.db, "execute_sql", lambda *a, **k: [(1,)])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    return calls, exc.value.code


def test_new_steps_run_in_order_and_are_non_critical(pipeline, monkeypatch):
    calls, code = _run_main(pipeline, monkeypatch)
    names = [c[0].split("/")[-1] for c in calls]
    i = names.index
    assert i("backfill_ohlcv.py", 0) < i("backfill_yahoo_ohlcv.py")
    assert (
        i("backfill_yahoo_ohlcv.py")
        < i("check_price_health.py")
        < i("recover_order_prices.py")
        < i("ingest_discord.py")
        < i("batch_backfill.py")
        < i("refresh_trade_stories.py")
    )
    by = {c[0].split("/")[-1]: c for c in calls}
    y = by["backfill_yahoo_ohlcv.py"]
    assert (y[1], y[2]) == (["--all-traded", "--recent-days", "10", "--apply"], 600)
    assert (by["check_price_health.py"][1], by["check_price_health.py"][2]) == (["--days", "10"], 120)
    assert (by["recover_order_prices.py"][1], by["recover_order_prices.py"][2]) == (["--apply"], 120)
    assert (by["refresh_trade_stories.py"][1], by["refresh_trade_stories.py"][2]) == (["--apply"], 300)
    # price_health returned False, yet the run's exit status is unaffected
    assert code == 0


def test_price_health_problems_log_warning(pipeline, caplog):
    caplog.set_level(logging.INFO, logger=pipeline.logger.name)
    report = {"missing_days": {"AAPL": ["2026-11-10"]}, "unexplained_moves": {}}
    assert pipeline._price_health_problems(json.dumps(report)) is True
    assert any(r.levelno == logging.WARNING and "AAPL" in r.getMessage() for r in caplog.records)


GOOD_LINE = "SPLIT CHECK: checked 40, no data 0, failed 0, unconfirmed 2, written 1"


@pytest.mark.parametrize(
    ("line", "warns"),
    [
        (GOOD_LINE, False),
        ("SPLIT CHECK: checked 39, no data 0, failed 1, unconfirmed 0, written 0", True),
        ("SPLIT CHECK: checked 39, no data 1, failed 0, unconfirmed 0, written 0", True),
    ],
)
def test_split_check_line_is_logged_as_a_warning_when_anything_failed(pipeline, caplog, line, warns):
    caplog.set_level(logging.INFO, logger=pipeline.logger.name)
    pipeline._log_split_check(f"{{'symbol': 'A'}}\n{line}\n")
    [rec] = [r for r in caplog.records if line in r.getMessage()]
    assert (rec.levelno == logging.WARNING) is warns


def test_missing_split_check_line_is_a_warning(pipeline, caplog):
    pipeline._log_split_check("Traceback ...")
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_the_line_the_backfill_prints_is_the_one_the_pipeline_reads(pipeline):
    import backfill_yahoo_ohlcv as bk

    results = [{"splits": [], "unconfirmed": [], "splits_to_write": 0}]
    for failed, bad in (([], False), (["X"], True)):
        assert pipeline._log_split_check(bk.summary_line(results, [], failed, True)) is bad


def test_yahoo_step_warns_and_stays_non_critical(pipeline, monkeypatch, caplog):
    line = "SPLIT CHECK: checked 3, no data 5, failed 2, unconfirmed 0, written 0"
    _, code = _run_main(pipeline, monkeypatch, yahoo=(False, line))
    assert code == 0
    assert any(r.levelno == logging.WARNING and line in r.getMessage() for r in caplog.records)


def test_price_health_clean_report_does_not_warn(pipeline, caplog):
    caplog.set_level(logging.INFO, logger=pipeline.logger.name)
    assert pipeline._price_health_problems('{"missing_days": {}, "unexplained_moves": {}}') is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_run_script_output_capture_is_optional(pipeline, monkeypatch):
    class R:
        returncode = 0
        stdout = "hello"
        stderr = ""

    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **k: R())
    out: list[str] = []
    assert pipeline.run_script("scripts/check_price_health.py", output=out) is True
    assert out == ["hello"]
    assert pipeline.run_script("scripts/check_price_health.py") is True


def test_refresh_trade_stories_runs_calls_then_scores(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import _script_env
    import src.trade_story.calls as calls
    import src.trade_story.scoring as scoring

    monkeypatch.setattr(_script_env, "bootstrap", lambda: None)
    order = []
    monkeypatch.setattr(calls, "sync_parser_calls", lambda **k: order.append(("calls", k)) or {"n": 1})
    monkeypatch.setattr(scoring, "refresh_scores", lambda **k: order.append(("scores", k)) or {"m": 2})
    sys.modules.pop("refresh_trade_stories", None)
    mod = importlib.import_module("refresh_trade_stories")
    assert mod.main(["--apply"]) == 0
    assert order == [("calls", {"apply": True}), ("scores", {"apply": True})]
    assert json.loads(capsys.readouterr().out) == {"applied": True, "calls": {"n": 1}, "scores": {"m": 2}}

    order.clear()  # the default is a dry run: both run with apply=False
    assert mod.main([]) == 0
    assert order == [("calls", {"apply": False}), ("scores", {"apply": False})]
    assert json.loads(capsys.readouterr().out)["applied"] is False
    assert mod.main(["--dry-run"]) == 0 and order[-1] == ("scores", {"apply": False})
    capsys.readouterr()
    with pytest.raises(SystemExit):
        mod.main(["--dry-run", "--apply"])

    def boom(**k):
        raise RuntimeError("x")

    monkeypatch.setattr(scoring, "refresh_scores", boom)
    assert mod.main(["--apply"]) == 1


def test_validate_pre_push_checks_trade_call_overrides():
    text = (ROOT / "scripts" / "validate_pre_push.py").read_text(encoding="utf-8")
    assert '"trade_call_overrides",' in text
