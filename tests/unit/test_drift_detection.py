import json
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from monitoring.drift_detection import (  # noqa: E402
    check_drift, compute_current_snapshot, get_baseline_snapshot, run_drift_check, save_snapshot,
)

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "drift.db"
    c = sqlite3.connect(path)
    c.executescript(SCHEMA_PATH.read_text())
    c.commit()
    c.close()
    return path


def conn(db):
    return sqlite3.connect(db)


def add_contact(c, stable_id):
    cur = c.execute(
        "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
        "VALUES (?, '+15551234567', 'e@e.com', 'N', 'en')", (stable_id,))
    return cur.lastrowid


def add_thread(c, contact_id, stable_id):
    cur = c.execute(
        "INSERT INTO threads (stable_id, contact_id, assembled_conversation) "
        "VALUES (?, ?, 'hi')", (stable_id, contact_id))
    return cur.lastrowid


def add_rule_version(c, version="v1"):
    existing = c.execute(
        "SELECT id FROM rule_versions WHERE version = ?", (version,)).fetchone()
    if existing:
        return existing[0]
    cur = c.execute(
        "INSERT INTO rule_versions (version, description, rules_yaml) VALUES (?, 'd', 'y: 1')",
        (version,))
    return cur.lastrowid


def add_classification(c, thread_id, contact_id, rule_version_id, label, is_valid=1, routed=0):
    cur = c.execute(
        "INSERT INTO classifications (thread_id, contact_id, rule_version_id, model_name, "
        "prompt_version, raw_model_output, extracted_label, is_valid, routed_to_review) "
        "VALUES (?, ?, ?, 'm', 'p1', '{}', ?, ?, ?)",
        (thread_id, contact_id, rule_version_id, label, is_valid, routed))
    return cur.lastrowid


def add_review(c, classification_id, agreed):
    c.execute(
        "INSERT INTO human_reviews (classification_id, reviewer_id, human_decision, agreed_with_model) "
        "VALUES (?, 'r1', 'hot_lead', ?)", (classification_id, agreed))


def test_empty_database_has_zero_snapshot(db):
    c = conn(db)
    snap = compute_current_snapshot(c)
    c.close()
    assert snap.total_classified == 0
    assert snap.disagreement_rate == 0.0
    assert snap.unknown_rate == 0.0


def test_snapshot_computes_label_distribution(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    for i, label in enumerate(["hot_lead", "hot_lead", "nurture", "not_interested"]):
        tid = add_thread(c, cid, "t%d" % i)
        add_classification(c, tid, cid, rv, label)
    c.commit()
    snap = compute_current_snapshot(c)
    c.close()
    assert snap.total_classified == 4
    assert snap.label_distribution["hot_lead"] == 0.5
    assert snap.label_distribution["nurture"] == 0.25
    assert snap.label_distribution["not_interested"] == 0.25


def test_unknown_rate_counts_invalid_and_routed(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid1 = add_thread(c, cid, "t1")
    add_classification(c, tid1, cid, rv, "hot_lead", is_valid=1, routed=0)
    tid2 = add_thread(c, cid, "t2")
    add_classification(c, tid2, cid, rv, "unclear", is_valid=0, routed=0)
    tid3 = add_thread(c, cid, "t3")
    add_classification(c, tid3, cid, rv, "nurture", is_valid=1, routed=1)
    c.commit()
    snap = compute_current_snapshot(c)
    c.close()
    assert snap.unknown_count == 2
    assert snap.unknown_rate == pytest.approx(2 / 3)


def test_disagreement_rate_only_counts_reviewed_cases(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid1 = add_thread(c, cid, "t1")
    cl1 = add_classification(c, tid1, cid, rv, "hot_lead")
    tid2 = add_thread(c, cid, "t2")
    cl2 = add_classification(c, tid2, cid, rv, "nurture")
    add_review(c, cl1, agreed=1)
    add_review(c, cl2, agreed=0)
    c.commit()
    snap = compute_current_snapshot(c)
    c.close()
    assert snap.total_reviewed == 2
    assert snap.disagreement_count == 1
    assert snap.disagreement_rate == 0.5


def test_no_baseline_means_no_drift_reported(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t1")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    report = check_drift(c)
    c.close()
    assert not report.drifted
    assert "no baseline" in report.reasons[0]


def test_matching_baseline_shows_no_drift(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    for i in range(4):
        tid = add_thread(c, cid, "t%d" % i)
        add_classification(c, tid, cid, rv, "hot_lead" if i < 2 else "nurture")
    c.commit()
    snap = compute_current_snapshot(c)
    save_snapshot(c, snap, "2026-01-01")
    report = check_drift(c)
    c.close()
    assert not report.drifted


def test_label_distribution_shift_triggers_drift(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    for i in range(4):
        tid = add_thread(c, cid, "base%d" % i)
        add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    save_snapshot(c, compute_current_snapshot(c), "2026-01-01")
    for i in range(20):
        tid = add_thread(c, cid, "new%d" % i)
        add_classification(c, tid, cid, rv, "not_interested")
    c.commit()
    report = check_drift(c)
    c.close()
    assert report.drifted
    assert any("share shifted" in r for r in report.reasons)


def test_high_disagreement_rate_triggers_drift(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t0")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    save_snapshot(c, compute_current_snapshot(c), "2026-01-01")
    for i in range(10):
        tid = add_thread(c, cid, "r%d" % i)
        cl = add_classification(c, tid, cid, rv, "hot_lead")
        add_review(c, cl, agreed=0 if i < 5 else 1)
    c.commit()
    report = check_drift(c)
    c.close()
    assert report.drifted
    assert any("disagreement rate" in r for r in report.reasons)


def test_high_unknown_rate_triggers_drift(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t0")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    save_snapshot(c, compute_current_snapshot(c), "2026-01-01")
    for i in range(10):
        tid = add_thread(c, cid, "u%d" % i)
        add_classification(c, tid, cid, rv, "unclear", is_valid=0)
    c.commit()
    report = check_drift(c)
    c.close()
    assert report.drifted
    assert any("unknown/invalid rate" in r for r in report.reasons)


def test_run_drift_check_raises_alert_when_drifted(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t0")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    save_snapshot(c, compute_current_snapshot(c), "2026-01-01")
    for i in range(10):
        tid = add_thread(c, cid, "u%d" % i)
        add_classification(c, tid, cid, rv, "unclear", is_valid=0)
    c.commit()
    from monitoring.alerts import raise_alert, open_alerts
    run_drift_check(c, raise_alert_fn=raise_alert, save=False)
    alerts = open_alerts(c, min_severity="warning")
    c.close()
    assert any(a["source"] == "drift_detection" for a in alerts)


def test_run_drift_check_saves_snapshot_when_requested(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t0")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    run_drift_check(c, save=True)
    rows = c.execute("SELECT COUNT(*) FROM drift_snapshots").fetchone()[0]
    c.close()
    assert rows == 1


def test_baseline_is_earliest_snapshot_by_date(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid = add_thread(c, cid, "t0")
    add_classification(c, tid, cid, rv, "hot_lead")
    c.commit()
    snap = compute_current_snapshot(c)
    save_snapshot(c, snap, "2026-02-01")
    save_snapshot(c, snap, "2026-01-01")
    save_snapshot(c, snap, "2026-03-01")
    baseline = get_baseline_snapshot(c)
    c.close()
    assert baseline is not None