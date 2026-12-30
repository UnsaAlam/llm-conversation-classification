"""
Day 12: Drift detection.

Compares the pipeline's current behavior against a stored baseline snapshot, on three signals:
  1. Label distribution — has the mix of hot_lead / nurture / not_interested / wrong_number
     shifted meaningfully since the baseline was taken?
  2. Disagreement rate — among classifications a human has reviewed, what fraction did the
     human disagree with the model on? A rising rate means the model is drifting from what
     a person would decide.
  3. Unknown / invalid rate — the fraction of classifications that failed validation or were
     routed to review because the model couldn't produce a confident, valid label.

This does not retrain or auto-correct anything. It raises an alert when a threshold is
crossed so a person looks at it. Snapshots are cumulative-to-date by default so the pipeline
can be checked at any point without needing a fixed reporting window.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Optional

DISAGREEMENT_RATE_THRESHOLD = 0.15
UNKNOWN_RATE_THRESHOLD = 0.10
LABEL_SHIFT_THRESHOLD = 0.20


@dataclass
class Snapshot:
    total_classified: int
    disagreement_count: int
    disagreement_rate: float
    total_reviewed: int
    unknown_count: int
    unknown_rate: float
    label_distribution: Dict[str, float]


@dataclass
class DriftReport:
    drifted: bool
    reasons: list = field(default_factory=list)
    current: Optional[Snapshot] = None
    baseline: Optional[Snapshot] = None


def compute_current_snapshot(conn: sqlite3.Connection) -> Snapshot:
    total = conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]

    if total == 0:
        return Snapshot(0, 0, 0.0, 0, 0, 0.0, {})

    unknown = conn.execute(
        "SELECT COUNT(*) FROM classifications WHERE is_valid = 0 OR routed_to_review = 1"
    ).fetchone()[0]

    reviewed = conn.execute("SELECT COUNT(*) FROM human_reviews").fetchone()[0]
    disagreements = conn.execute(
        "SELECT COUNT(*) FROM human_reviews WHERE agreed_with_model = 0"
    ).fetchone()[0]

    rows = conn.execute(
        "SELECT extracted_label, COUNT(*) FROM classifications GROUP BY extracted_label"
    ).fetchall()
    distribution = {label: count / total for label, count in rows}

    return Snapshot(
        total_classified=total,
        disagreement_count=disagreements,
        disagreement_rate=(disagreements / reviewed) if reviewed else 0.0,
        total_reviewed=reviewed,
        unknown_count=unknown,
        unknown_rate=unknown / total,
        label_distribution=distribution,
    )


def save_snapshot(conn: sqlite3.Connection, snapshot: Snapshot, snapshot_date: Optional[str] = None) -> int:
    snapshot_date = snapshot_date or date.today().isoformat()
    cur = conn.execute(
        "INSERT INTO drift_snapshots "
        "(snapshot_date, total_classified, disagreement_count, disagreement_rate, "
        "unknown_rate, label_distribution) VALUES (?, ?, ?, ?, ?, ?)",
        (snapshot_date, snapshot.total_classified, snapshot.disagreement_count,
         snapshot.disagreement_rate, snapshot.unknown_rate, json.dumps(snapshot.label_distribution)),
    )
    conn.commit()
    return cur.lastrowid


def get_baseline_snapshot(conn: sqlite3.Connection) -> Optional[Snapshot]:
    row = conn.execute(
        "SELECT total_classified, disagreement_count, disagreement_rate, unknown_rate, label_distribution "
        "FROM drift_snapshots ORDER BY snapshot_date ASC, id ASC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    total, disagreements, disagreement_rate, unknown_rate, dist_json = row
    return Snapshot(
        total_classified=total, disagreement_count=disagreements, disagreement_rate=disagreement_rate,
        total_reviewed=0, unknown_count=0, unknown_rate=unknown_rate,
        label_distribution=json.loads(dist_json),
    )


def check_drift(conn: sqlite3.Connection) -> DriftReport:
    current = compute_current_snapshot(conn)
    baseline = get_baseline_snapshot(conn)

    if baseline is None:
        return DriftReport(drifted=False, reasons=["no baseline snapshot exists yet"], current=current, baseline=None)

    reasons = []

    if current.total_reviewed > 0 and current.disagreement_rate > DISAGREEMENT_RATE_THRESHOLD:
        reasons.append(
            "disagreement rate %.1f%% exceeds threshold %.1f%% (%d of %d reviewed cases)"
            % (current.disagreement_rate * 100, DISAGREEMENT_RATE_THRESHOLD * 100,
               current.disagreement_count, current.total_reviewed))

    if current.unknown_rate > UNKNOWN_RATE_THRESHOLD:
        reasons.append(
            "unknown/invalid rate %.1f%% exceeds threshold %.1f%%"
            % (current.unknown_rate * 100, UNKNOWN_RATE_THRESHOLD * 100))

    all_labels = set(current.label_distribution) | set(baseline.label_distribution)
    for label in sorted(all_labels):
        cur_share = current.label_distribution.get(label, 0.0)
        base_share = baseline.label_distribution.get(label, 0.0)
        shift = abs(cur_share - base_share)
        if shift > LABEL_SHIFT_THRESHOLD:
            reasons.append(
                "label '%s' share shifted %.1f points (baseline %.1f%% -> current %.1f%%)"
                % (label, shift * 100, base_share * 100, cur_share * 100))

    return DriftReport(drifted=bool(reasons), reasons=reasons, current=current, baseline=baseline)


def run_drift_check(conn: sqlite3.Connection, raise_alert_fn=None, save: bool = True) -> DriftReport:
    report = check_drift(conn)

    if report.drifted and raise_alert_fn is not None:
        raise_alert_fn(
            conn, "warning", "drift_detection",
            "Drift detected: " + "; ".join(report.reasons),
            {"reasons": report.reasons,
             "current": report.current.__dict__ if report.current else None,
             "baseline": report.baseline.__dict__ if report.baseline else None},
        )

    if save and report.current is not None:
        save_snapshot(conn, report.current)

    return report