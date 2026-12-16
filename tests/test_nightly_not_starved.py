"""A slow step must not lose its work or use up the time of the steps after it."""

import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import scripts.nlp.run_batch  # noqa: F401  (patched below)
from scripts import nightly_pipeline
from scripts.nlp import batch_backfill


def test_hung_snaptrade_sync_is_abandoned(monkeypatch):
    monkeypatch.setattr("src.snaptrade_collector.SnapTradeCollector", lambda: time.sleep(5))
    start = time.monotonic()
    assert nightly_pipeline.run_snaptrade_sync(timeout=0.1) is False
    assert time.monotonic() - start < 2


def _done(status="completed"):
    return {"status": status, "output_file_id": "f" if status == "completed" else None}


@pytest.fixture
def batch(tmp_path):
    api = SimpleNamespace(dir=tmp_path, submitted=[], ingested=[], poll=lambda *a, **k: _done())

    def create(client, file_id, description=""):
        api.submitted.append(f"b{len(api.submitted) + 1}")
        return api.submitted[-1]

    with (
        patch("openai.OpenAI", MagicMock()),
        patch("scripts.nlp.run_batch.upload_batch_file", return_value="in"),
        patch("scripts.nlp.run_batch.create_batch", side_effect=create),
        patch("scripts.nlp.run_batch.poll_batch_status", side_effect=lambda *a, **k: api.poll(*a, **k)),
        patch("scripts.nlp.run_batch.download_batch_output"),
        patch.object(batch_backfill, "run_ingestion", side_effect=lambda output_path, dry_run=False: api.ingested.append(output_path.name)),
        patch.object(batch_backfill, "get_pending_stats", return_value={}),
        patch.object(batch_backfill, "run_build_batch", return_value={"chunks_generated": 1}),
        patch.object(batch_backfill, "run_integrity_checks", return_value={}),
        patch.object(batch_backfill, "print_summary"),
    ):
        yield api


def _night(batch, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["x", "--skip-verify", "--output-dir", str(batch.dir)])
    batch_backfill.main()


def test_batch_cut_off_by_the_time_limit_is_ingested_the_next_night(batch, monkeypatch):
    def killed(*a, **k):
        raise KeyboardInterrupt

    batch.poll = killed
    with pytest.raises(KeyboardInterrupt):
        _night(batch, monkeypatch)
    assert json.loads((batch.dir / "open_batch.json").read_text()) == {"batch_id": "b1"}

    batch.poll = lambda *a, **k: _done()
    with patch.object(batch_backfill, "run_build_batch", return_value={"chunks_generated": 0}):
        _night(batch, monkeypatch)
    assert batch.submitted == ["b1"]  # not paid for twice
    assert batch.ingested == ["batch_output_b1.jsonl"]
    assert not (batch.dir / "open_batch.json").exists()


def test_failed_batch_is_reported_as_a_failure(batch, monkeypatch):
    batch.poll = lambda *a, **k: _done("failed")
    with pytest.raises(SystemExit) as exc:
        _night(batch, monkeypatch)
    assert exc.value.code == 1
    assert not (batch.dir / "open_batch.json").exists()
