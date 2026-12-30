import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from ingestion.resolve_phone_entities import (  # noqa: E402
    PhoneResolution, get_phone_status, is_contactable, resolve_contacts,
)

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "entities.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()
    conn.close()
    return path


def add_contact(db, stable_id, phone):
    conn = sqlite3.connect(db)
    cur = conn.execute(
        "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
        "VALUES (?, ?, 'e@e.com', 'Name', 'en')", (stable_id, phone))
    cid = cur.lastrowid
    conn.commit()
    conn.close()
    return cid


def add_message(db, contact_id, received_at):
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO messages (stable_id, contact_id, direction, body, received_at) "
        "VALUES (?, ?, 'inbound', 'hi', ?)",
        ("msg_%s" % contact_id, contact_id, received_at))
    conn.commit()
    conn.close()


def test_valid_e164_phone_is_ok(db):
    cid = add_contact(db, "c1", "+15551234567")
    resolve_contacts(db, verbose=False)
    conn = sqlite3.connect(db)
    s = get_phone_status(conn, cid)
    conn.close()
    assert s.status == "ok"


def test_missing_phone_is_uncontactable(db):
    cid = add_contact(db, "c1", None)
    resolve_contacts(db, verbose=False)
    conn = sqlite3.connect(db)
    contactable, reason = is_contactable(conn, cid)
    conn.close()
    assert not contactable
    assert "no phone" in reason


def test_malformed_phone_is_uncontactable(db):
    cid = add_contact(db, "c1", "123")
    resolve_contacts(db, verbose=False)
    conn = sqlite3.connect(db)
    s = get_phone_status(conn, cid)
    contactable, reason = is_contactable(conn, cid)
    conn.close()
    assert s.status == "malformed"
    assert not contactable
    assert "not a usable" in reason


def test_dash_formatted_phone_is_treated_as_ok(db):
    cid = add_contact(db, "c1", "555-123-4567")
    resolve_contacts(db, verbose=False)
    conn = sqlite3.connect(db)
    assert get_phone_status(conn, cid).status == "ok"
    conn.close()


def test_shared_phone_most_recent_activity_is_primary(db):
    cid1 = add_contact(db, "c1", "+15550000001")
    cid2 = add_contact(db, "c2", "+15550000001")
    add_message(db, cid1, "2026-07-01 10:00:00")
    add_message(db, cid2, "2026-08-01 10:00:00")  # more recent

    resolve_contacts(db, verbose=False)

    conn = sqlite3.connect(db)
    s1 = get_phone_status(conn, cid1)
    s2 = get_phone_status(conn, cid2)
    conn.close()
    assert s1.status == "shared_duplicate"
    assert s2.status == "shared_primary"


def test_shared_phone_no_activity_highest_stable_id_wins(db):
    cid1 = add_contact(db, "c1", "+15550000002")
    cid2 = add_contact(db, "c2", "+15550000002")
    # no messages for either

    resolve_contacts(db, verbose=False)

    conn = sqlite3.connect(db)
    s1 = get_phone_status(conn, cid1)
    s2 = get_phone_status(conn, cid2)
    conn.close()
    # sort is descending by stable_id when activity is tied, so c2 > c1 => c2 is primary
    assert s1.status == "shared_duplicate"
    assert s2.status == "shared_primary"


def test_shared_duplicate_is_uncontactable(db):
    cid1 = add_contact(db, "c1", "+15550000003")
    cid2 = add_contact(db, "c2", "+15550000003")
    add_message(db, cid1, "2026-09-01 10:00:00")

    resolve_contacts(db, verbose=False)

    conn = sqlite3.connect(db)
    contactable, reason = is_contactable(conn, cid2)
    conn.close()
    assert not contactable
    assert "shared" in reason


def test_shared_primary_is_contactable(db):
    cid1 = add_contact(db, "c1", "+15550000004")
    cid2 = add_contact(db, "c2", "+15550000004")
    add_message(db, cid1, "2026-09-01 10:00:00")

    resolve_contacts(db, verbose=False)

    conn = sqlite3.connect(db)
    contactable, _ = is_contactable(conn, cid1)
    conn.close()
    assert contactable


def test_resolution_is_idempotent(db):
    cid = add_contact(db, "c1", "+15551234567")
    resolve_contacts(db, verbose=False)
    resolve_contacts(db, verbose=False)

    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT COUNT(*) FROM contact_phone_status WHERE contact_id = ?", (cid,)).fetchone()[0]
    conn.close()
    assert rows == 1


def test_is_contactable_raises_if_not_resolved(db):
    cid = add_contact(db, "c1", "+15551234567")
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE IF NOT EXISTS contact_phone_status (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contact_id INTEGER NOT NULL REFERENCES contacts(id),
        stable_id TEXT NOT NULL,
        phone_number TEXT,
        status TEXT NOT NULL,
        shared_group_phone TEXT,
        notes TEXT,
        resolved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(contact_id)
    )""")
    conn.commit()
    with pytest.raises(RuntimeError, match="not been run"):
        is_contactable(conn, cid)
    conn.close()


def test_counts_match_what_was_inserted(db):
    add_contact(db, "c1", "+15551000001")
    add_contact(db, "c2", "+15551000002")
    add_contact(db, "c3", None)
    add_contact(db, "c4", "123")            # malformed (pure short digit string)
    add_contact(db, "c5", "+15550000099")
    add_contact(db, "c6", "+15550000099")

    counts = resolve_contacts(db, verbose=False)

    assert counts["ok"] == 2
    assert counts["missing"] == 1
    assert counts["malformed"] == 1
    assert counts["shared_primary"] + counts["shared_duplicate"] == 2