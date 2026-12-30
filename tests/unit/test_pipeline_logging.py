import json
import logging
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from monitoring.pipeline_logging import (  # noqa: E402
    configure_pipeline_logging, log_event, read_recent_events, timed_stage,
)


@pytest.fixture(autouse=True)
def reset_logger():
    logger = logging.getLogger("pipeline")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    yield
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


def test_configure_creates_log_directory_and_file(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    log_event("test_event", foo="bar")
    assert (tmp_path / "pipeline.jsonl").exists()


def test_log_event_writes_valid_json_lines(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    log_event("classification_done", contact_id=42, label="hot_lead")
    content = (tmp_path / "pipeline.jsonl").read_text().strip()
    parsed = json.loads(content)
    assert parsed["event"] == "classification_done"
    assert parsed["details"] == {"contact_id": 42, "label": "hot_lead"}
    assert "timestamp" in parsed
    assert parsed["level"] == "INFO"


def test_configure_is_idempotent(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    logger = logging.getLogger("pipeline")
    assert len(logger.handlers) == 1


def test_timed_stage_logs_started_and_completed(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    with timed_stage("ingest_quo", resource="messages"):
        pass
    events = read_recent_events(log_dir=tmp_path)
    event_names = [e["event"] for e in events]
    assert "ingest_quo_started" in event_names
    assert "ingest_quo_completed" in event_names
    completed = [e for e in events if e["event"] == "ingest_quo_completed"][0]
    assert "elapsed_ms" in completed["details"]
    assert completed["details"]["resource"] == "messages"


def test_timed_stage_logs_failure_and_reraises(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    with pytest.raises(ValueError):
        with timed_stage("risky_stage"):
            raise ValueError("something broke")
    events = read_recent_events(log_dir=tmp_path)
    failed = [e for e in events if e["event"] == "risky_stage_failed"]
    assert len(failed) == 1
    assert failed[0]["level"] == "ERROR"
    assert failed[0]["details"]["error"] == "something broke"
    assert failed[0]["details"]["error_type"] == "ValueError"


def test_read_recent_events_filters_by_event_name(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    log_event("event_a", x=1)
    log_event("event_b", x=2)
    log_event("event_a", x=3)
    filtered = read_recent_events(log_dir=tmp_path, event_filter="event_a")
    assert len(filtered) == 2
    assert all(e["event"] == "event_a" for e in filtered)


def test_read_recent_events_respects_limit(tmp_path):
    configure_pipeline_logging(log_dir=tmp_path, also_console=False)
    for i in range(10):
        log_event("many_events", i=i)
    limited = read_recent_events(log_dir=tmp_path, limit=3)
    assert len(limited) == 3
    assert limited[-1]["details"]["i"] == 9


def test_read_recent_events_on_missing_file_returns_empty(tmp_path):
    events = read_recent_events(log_dir=tmp_path / "does_not_exist")
    assert events == []


def test_log_event_auto_configures_if_not_set_up(tmp_path, monkeypatch):
    import monitoring.pipeline_logging as pl
    monkeypatch.setattr(pl, "DEFAULT_LOG_DIR", tmp_path)
    log_event("auto_configured_event")
    assert (tmp_path / "pipeline.jsonl").exists()