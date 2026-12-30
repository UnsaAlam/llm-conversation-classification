import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from follow_up.crm_sync import sync_classification_to_crm  # noqa: E402


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "crm_sync.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE monday_undo_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL, item_id TEXT, board_id TEXT NOT NULL,
            before_state TEXT, after_state TEXT, verified INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    c.commit()
    c.close()
    return path


def conn(db):
    return sqlite3.connect(db)


@pytest.mark.parametrize("classification,expected_status,expected_stage", [
    ("hot_lead", "Hot Lead", "Active"),
    ("nurture", "Nurture", "Qualifying"),
    ("not_interested", "Not Interested", "Closed"),
    ("wrong_number", "Wrong Number", "Closed"),
])
def test_classification_maps_to_correct_crm_status(monday, db, classification, expected_status, expected_stage):
    client = monday.client()
    c = conn(db)
    result = sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_001",
        contact_name="Test Lead", phone_number="+15551234567",
        classification=classification, classified_date="2026-07-01")
    c.close()

    assert result is not None
    assert result.verified

    record = client.find_item_by_contact_id("contact_001")
    assert record.lead_status == expected_status
    assert record.pipeline_stage == expected_stage


def test_unknown_classification_is_skipped_not_written(monday, db):
    client = monday.client()
    c = conn(db)
    result = sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_002",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="unknown_category")
    c.close()
    assert result is None
    assert client.find_item_by_contact_id("contact_002") is None


def test_resyncing_same_classification_is_skipped(monday, db):
    client = monday.client()
    c = conn(db)
    sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_003",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="hot_lead")
    result = sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_003",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="hot_lead")
    c.close()
    assert result.skipped


def test_reclassification_updates_crm(monday, db):
    client = monday.client()
    c = conn(db)
    sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_004",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="nurture")
    result = sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_004",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="hot_lead")
    c.close()

    assert not result.skipped
    record = client.find_item_by_contact_id("contact_004")
    assert record.lead_status == "Hot Lead"


def test_sync_writes_to_undo_log(monday, db):
    client = monday.client()
    c = conn(db)
    sync_classification_to_crm(
        client, c, contact_id=1, contact_stable_id="contact_005",
        contact_name="Test Lead", phone_number="+15551234567",
        classification="hot_lead")
    rows = c.execute("SELECT COUNT(*) FROM monday_undo_log").fetchone()[0]
    c.close()
    assert rows == 1