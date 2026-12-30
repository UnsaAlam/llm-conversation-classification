import logging
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from monitoring.alerts import acknowledge, open_alerts, raise_alert  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "src" / "database" / "schema.sql"


@pytest.fixture
def conn(tmp_path):
    c = sqlite3.connect(tmp_path / "alerts.db")
    c.executescript(SCHEMA_PATH.read_text())
    yield c
    c.close()


def test_alert_is_stored_and_returned_with_its_details(conn):
    alert_id = raise_alert(conn, "critical", "ingestion", "Something broke", {"resource": "messages", "missing": 5})
    [alert] = open_alerts(conn)
    assert alert["id"] == alert_id
    assert (alert["severity"], alert["source"], alert["message"]) == ("critical", "ingestion", "Something broke")
    assert alert["details"] == {"resource": "messages", "missing": 5}


def test_alert_is_also_logged_at_a_matching_level(conn, caplog):
    with caplog.at_level(logging.WARNING, logger="alerts"):
        raise_alert(conn, "critical", "ingestion", "Something broke")
    assert any(r.levelno == logging.CRITICAL and "Something broke" in r.getMessage() for r in caplog.records)


def test_alert_works_even_if_the_table_was_never_created(tmp_path):
    bare = sqlite3.connect(tmp_path / "bare.db")  # no schema at all
    raise_alert(bare, "warning", "ingestion", "No migration was run")
    assert len(open_alerts(bare)) == 1


def test_unknown_severity_is_rejected(conn):
    with pytest.raises(ValueError):
        raise_alert(conn, "catastrophic", "ingestion", "nope")


def test_open_alerts_can_be_filtered_by_severity(conn):
    raise_alert(conn, "info", "a", "just so you know")
    raise_alert(conn, "warning", "a", "look at this")
    raise_alert(conn, "critical", "a", "act now")
    assert [a["severity"] for a in open_alerts(conn, min_severity="critical")] == ["critical"]
    assert len(open_alerts(conn, min_severity="warning")) == 2
    assert len(open_alerts(conn, min_severity="info")) == 3


def test_acknowledged_alerts_leave_the_open_list_but_stay_stored(conn):
    alert_id = raise_alert(conn, "critical", "a", "act now")
    acknowledge(conn, alert_id)
    assert open_alerts(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1