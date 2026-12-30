"""
Alerting. A critical failure must be visible to the team, never just a line in a scrolling terminal.

Every alert is (1) stored in the alerts table, where monitoring and the QC screen can read it, and
(2) logged at a matching level. The table is created on demand, so raising an alert can never fail
just because a migration was not run yet.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Dict, List, Optional

logger = logging.getLogger("alerts")

LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "critical": logging.CRITICAL}
_ORDER = {"info": 0, "warning": 1, "critical": 2}

ALERTS_DDL = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    severity TEXT CHECK(severity IN ('info', 'warning', 'critical')) NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT,
    acknowledged INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def raise_alert(conn: sqlite3.Connection, severity: str, source: str, message: str,
                details: Optional[Dict[str, Any]] = None) -> int:
    """Stores and logs an alert, and commits it. Returns the alert id."""
    if severity not in LEVELS:
        raise ValueError("severity must be one of %s" % sorted(LEVELS))
    conn.execute(ALERTS_DDL)
    cur = conn.execute(
        "INSERT INTO alerts (severity, source, message, details) VALUES (?, ?, ?, ?)",
        (severity, source, message, json.dumps(details, default=str) if details is not None else None),
    )
    conn.commit()
    logger.log(LEVELS[severity], "[%s] %s: %s", severity.upper(), source, message)
    return cur.lastrowid


def open_alerts(conn: sqlite3.Connection, min_severity: str = "warning") -> List[Dict[str, Any]]:
    """Alerts nobody has acknowledged yet, at or above a severity, newest first."""
    conn.execute(ALERTS_DDL)
    rows = conn.execute(
        "SELECT id, severity, source, message, details, created_at FROM alerts "
        "WHERE acknowledged = 0 ORDER BY id DESC").fetchall()
    keep = _ORDER[min_severity]
    return [
        {"id": r[0], "severity": r[1], "source": r[2], "message": r[3],
         "details": json.loads(r[4]) if r[4] else None, "created_at": r[5]}
        for r in rows if _ORDER[r[1]] >= keep
    ]


def acknowledge(conn: sqlite3.Connection, alert_id: int) -> None:
    conn.execute("UPDATE alerts SET acknowledged = 1 WHERE id = ?", (alert_id,))
    conn.commit() 