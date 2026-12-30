"""
Day 12: Production-style logging and monitoring.

One JSON line per event, written to a rotating log file plus stdout. Every event carries a
timestamp, an event type, and a structured payload, so the log can be grepped, parsed, or
shipped to a log aggregator without scraping free-text messages.

This does not replace the alerts table (src/monitoring/alerts.py) or the per-table audit
logs (ingestion_log, follow_up_log, monday_undo_log, thread_dedup_records). Those are the
system of record for specific decisions. This module is the operational log: what ran, when,
how long it took, and whether it succeeded, across every part of the pipeline.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_LOG_DIR = Path(__file__).resolve().parents[2] / "logs"
DEFAULT_LOG_FILE = "pipeline.jsonl"
MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5


class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
        }
        event = getattr(record, "event", None)
        if event is not None:
            payload["event"] = event
        details = getattr(record, "details", None)
        if details is not None:
            payload["details"] = details
        if record.getMessage():
            payload["message"] = record.getMessage()
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_pipeline_logging(
    log_dir: Optional[Path] = None,
    log_file: str = DEFAULT_LOG_FILE,
    level: int = logging.INFO,
    also_console: bool = True,
) -> logging.Logger:
    logger = logging.getLogger("pipeline")
    logger.setLevel(level)

    if logger.handlers:
        return logger

    log_dir = log_dir or DEFAULT_LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)

    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / log_file, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT)
    file_handler.setFormatter(JsonLineFormatter())
    logger.addHandler(file_handler)

    if also_console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(JsonLineFormatter())
        logger.addHandler(console_handler)

    logger.propagate = False
    return logger


def log_event(event: str, level: int = logging.INFO, **details: Any) -> None:
    logger = logging.getLogger("pipeline")
    if not logger.handlers:
        configure_pipeline_logging()
    logger.log(level, "", extra={"event": event, "details": details})


@contextmanager
def timed_stage(stage_name: str, **extra_details: Any):
    start = time.monotonic()
    log_event("%s_started" % stage_name, **extra_details)
    try:
        yield
    except Exception as exc:
        elapsed_ms = (time.monotonic() - start) * 1000
        log_event("%s_failed" % stage_name, level=logging.ERROR,
                  elapsed_ms=round(elapsed_ms, 1), error=str(exc), error_type=type(exc).__name__,
                  **extra_details)
        raise
    else:
        elapsed_ms = (time.monotonic() - start) * 1000
        log_event("%s_completed" % stage_name, elapsed_ms=round(elapsed_ms, 1), **extra_details)


def read_recent_events(log_dir: Optional[Path] = None, log_file: str = DEFAULT_LOG_FILE,
                       limit: int = 100, event_filter: Optional[str] = None) -> list:
    log_dir = log_dir or DEFAULT_LOG_DIR
    path = log_dir / log_file
    if not path.exists():
        return []
    events = []
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event_filter is None or parsed.get("event") == event_filter:
                events.append(parsed)
    return events[-limit:]