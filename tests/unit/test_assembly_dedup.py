import json
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from assembly.build_threads import assemble_threads  # noqa: E402

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()
    conn.close()
    return path


def add_contact(conn, sid):
    cur = conn.execute(
        "INSERT INTO contacts (stable_id, phone_number, full_name, language) VALUES (?, '555-0100', 'Test Person', 'en')",
        (sid,),
    )
    return cur.lastrowid


def add_message(conn, contact_id, sid, body, ts):
    conn.execute(
        "INSERT INTO messages (stable_id, contact_id, direction, body, received_at) VALUES (?, ?, 'inbound', ?, ?)",
        (sid, contact_id, body, ts),
    )


def add_call(conn, contact_id, sid, ts, duration=120):
    cur = conn.execute(
        "INSERT INTO calls (stable_id, contact_id, direction, duration_seconds, status, called_at) VALUES (?, ?, 'inbound', ?, 'completed', ?)",
        (sid, contact_id, duration, ts),
    )
    return cur.lastrowid


def get_thread(db_path, contact_sid):
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT id, message_count, assembly_warnings, assembled_conversation FROM threads WHERE stable_id = ?",
        (f"thread_{contact_sid}",),
    ).fetchone()
    conn.close()
    return row


def test_ingestion_duplicate_is_dropped_and_logged(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c1")
    add_message(conn, cid, "m1", "Can we tour this weekend?", "2026-07-01 10:00:00")
    add_message(conn, cid, "m2", "Can we tour this weekend?", "2026-07-01 10:00:20")
    add_message(conn, cid, "m3", "What's the price?", "2026-07-01 11:00:00")
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    _, message_count, _, conversation = get_thread(db, "c1")
    ids = [e["stable_id"] for e in json.loads(conversation)]
    assert message_count == 2
    assert "m2" not in ids and "m1" in ids and "m3" in ids

    conn = sqlite3.connect(db)
    record = conn.execute(
        "SELECT kept_stable_id, dropped_stable_id, record_type FROM thread_dedup_records"
    ).fetchone()
    conn.close()
    assert record == ("m1", "m2", "message")


def test_repeated_message_at_different_time_is_kept(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c2")
    add_message(conn, cid, "m1", "Not ready yet but keep me posted.", "2026-07-01 10:00:00")
    add_message(conn, cid, "m2", "Not ready yet but keep me posted.", "2026-07-04 09:00:00")
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    _, message_count, warnings, conversation = get_thread(db, "c2")
    events = json.loads(conversation)
    assert message_count == 2
    assert events[0]["is_repeat"] is False
    assert events[1]["is_repeat"] is True
    assert warnings is None

    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM thread_dedup_records").fetchone()[0]
    conn.close()
    assert count == 0


def test_identical_duplicate_transcript_is_dropped(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c3")
    add_message(conn, cid, "m1", "Call me back", "2026-07-01 10:00:00")
    call_id = add_call(conn, cid, "call1", "2026-07-01 11:00:00")
    conn.execute("INSERT INTO transcripts (call_id, raw_text) VALUES (?, 'I want to make an offer')", (call_id,))
    conn.execute("INSERT INTO transcripts (call_id, raw_text) VALUES (?, 'I want to make an offer')", (call_id,))
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    conn = sqlite3.connect(db)
    record_type = conn.execute("SELECT record_type FROM thread_dedup_records").fetchone()[0]
    conn.close()
    assert record_type == "transcript"


def test_conflicting_transcripts_are_flagged(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c4")
    add_message(conn, cid, "m1", "Call me back", "2026-07-01 10:00:00")
    call_id = add_call(conn, cid, "call1", "2026-07-01 11:00:00")
    conn.execute("INSERT INTO transcripts (call_id, raw_text) VALUES (?, 'I want to make an offer')", (call_id,))
    conn.execute("INSERT INTO transcripts (call_id, raw_text) VALUES (?, 'Please remove me from your list')", (call_id,))
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    _, _, warnings, _ = get_thread(db, "c4")
    assert warnings is not None and "conflicting transcripts" in warnings


def test_contact_with_no_messages_is_flagged(db):
    conn = sqlite3.connect(db)
    add_contact(conn, "c5")
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    _, _, warnings, _ = get_thread(db, "c5")
    assert warnings is not None and "No messages found" in warnings


def test_rerun_keeps_thread_ids_and_classification_links(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c6")
    add_message(conn, cid, "m1", "Can we tour this weekend?", "2026-07-01 10:00:00")
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)
    first_id = get_thread(db, "c6")[0]

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("INSERT INTO rule_versions (version, rules_yaml) VALUES ('v1', 'x')")
    conn.execute(
        """INSERT INTO classifications (thread_id, contact_id, rule_version_id, raw_model_output, extracted_label)
           VALUES (?, ?, 1, '{}', 'hot_lead')""",
        (first_id, cid),
    )
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    assert get_thread(db, "c6")[0] == first_id
    conn = sqlite3.connect(db)
    linked = conn.execute(
        "SELECT COUNT(*) FROM classifications c JOIN threads t ON t.id = c.thread_id"
    ).fetchone()[0]
    conn.close()
    assert linked == 1

def test_summary_attached_and_marked_model_generated(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c7")
    add_message(conn, cid, "m1", "Call me back", "2026-07-01 10:00:00")
    call_id = add_call(conn, cid, "call1", "2026-07-01 11:00:00")
    conn.execute("INSERT INTO transcripts (call_id, raw_text) VALUES (?, 'I want to make an offer')", (call_id,))
    conn.execute("INSERT INTO call_summaries (call_id, summary_text) VALUES (?, 'Caller wants to make an offer')", (call_id,))
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    events = json.loads(get_thread(db, "c7")[3])
    call_event = next(e for e in events if e["type"] == "call")
    assert call_event["summary"]["content"] == "Caller wants to make an offer"
    assert call_event["summary"]["source"] == "model_generated"


def test_inbound_and_outbound_with_same_text_are_not_duplicates(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c8")
    add_message(conn, cid, "m1", "Thanks", "2026-07-01 10:00:00")
    conn.execute(
        "INSERT INTO messages (stable_id, contact_id, direction, body, received_at) VALUES ('m2', ?, 'outbound', 'Thanks', '2026-07-01 10:00:10')",
        (cid,),
    )
    conn.commit()
    conn.close()

    assemble_threads(db_path=db, verbose=False)

    _, message_count, _, conversation = get_thread(db, "c8")
    events = json.loads(conversation)
    assert message_count == 2
    assert {e["direction"] for e in events} == {"inbound", "outbound"}

def test_call_without_content_is_counted_not_warned(db):
    conn = sqlite3.connect(db)
    cid = add_contact(conn, "c9")
    add_message(conn, cid, "m1", "Call me back", "2026-07-01 10:00:00")
    add_call(conn, cid, "call1", "2026-07-01 11:00:00")
    conn.commit()
    conn.close()

    result = assemble_threads(db_path=db, verbose=False)

    _, _, warnings, _ = get_thread(db, "c9")
    assert warnings is None
    assert result["calls_with_no_content"] == 1