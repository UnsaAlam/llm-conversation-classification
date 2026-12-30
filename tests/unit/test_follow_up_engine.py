import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from follow_up.follow_up_engine import (  # noqa: E402
    approve_follow_up, check_suppression, create_follow_up,
    determine_eligibility, process_classified_contact, reject_follow_up,
    scan_for_opt_outs, send_follow_up, suppress_contact,
)

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "followup.db"
    c = sqlite3.connect(path)
    c.executescript(SCHEMA_PATH.read_text())
    # Ensure Day 11 tables exist regardless of schema.sql version
    c.executescript("""
        CREATE TABLE IF NOT EXISTS follow_ups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contact_id INTEGER NOT NULL REFERENCES contacts(id),
            thread_id INTEGER NOT NULL REFERENCES threads(id),
            classification TEXT NOT NULL,
            follow_up_type TEXT NOT NULL,
            message_body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            suppression_reason TEXT,
            approved_at TIMESTAMP,
            sent_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS follow_up_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            follow_up_id INTEGER NOT NULL REFERENCES follow_ups(id),
            contact_id INTEGER NOT NULL REFERENCES contacts(id),
            outcome TEXT NOT NULL,
            reason TEXT,
            logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS contact_phone_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contact_id INTEGER NOT NULL REFERENCES contacts(id),
            stable_id TEXT NOT NULL,
            phone_number TEXT,
            status TEXT NOT NULL,
            shared_group_phone TEXT,
            notes TEXT,
            resolved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(contact_id)
        );
    """)
    c.commit()
    c.close()
    return path


def conn(db):
    c = sqlite3.connect(db)
    c.execute("PRAGMA foreign_keys = ON")
    return c


def add_contact(db, stable_id="c1", phone="+15551234567", phone_status="ok"):
    c = sqlite3.connect(db)
    c.execute("PRAGMA foreign_keys = ON")
    cur = c.execute(
        "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
        "VALUES (?, ?, 'e@e.com', 'Test Person', 'en')", (stable_id, phone))
    cid = cur.lastrowid
    c.execute(
        "INSERT INTO contact_phone_status (contact_id, stable_id, phone_number, status) "
        "VALUES (?, ?, ?, ?)", (cid, stable_id, phone, phone_status))
    c.commit()
    c.close()
    return cid


def add_thread(db, contact_id):
    c = sqlite3.connect(db)
    c.execute("PRAGMA foreign_keys = ON")
    cur = c.execute(
        "INSERT INTO threads (contact_id, stable_id, assembled_conversation) "
        "VALUES (?, ?, 'hi')", (contact_id, "thread_%d" % contact_id))
    tid = cur.lastrowid
    c.commit()
    c.close()
    return tid


def add_message(db, contact_id, body, direction="inbound"):
    import hashlib, time as t
    c = sqlite3.connect(db)
    c.execute("PRAGMA foreign_keys = ON")
    stable = hashlib.md5(("%s%s%.6f" % (body, direction, t.time())).encode()).hexdigest()
    c.execute(
        "INSERT INTO messages (stable_id, contact_id, direction, body, received_at) "
        "VALUES (?, ?, ?, ?, '2026-07-01 10:00:00')", (stable, contact_id, direction, body))
    c.commit()
    c.close()


DAYTIME = datetime(2026, 7, 1, 14, 0, 0)    # 2pm UTC — within allowed window
NIGHTTIME = datetime(2026, 7, 1, 22, 0, 0)  # 10pm UTC — quiet hours


# ---------------------------------------------------------------- eligibility
def test_hot_lead_is_eligible_for_tour(db):
    cid = add_contact(db)
    c = conn(db)
    result = determine_eligibility(c, cid, "hot_lead")
    c.close()
    assert result.eligible
    assert result.follow_up_type == "schedule_tour"


def test_nurture_is_eligible_for_listings(db):
    cid = add_contact(db)
    c = conn(db)
    result = determine_eligibility(c, cid, "nurture")
    c.close()
    assert result.eligible
    assert result.follow_up_type == "send_listings"


def test_not_interested_is_not_eligible(db):
    cid = add_contact(db)
    c = conn(db)
    result = determine_eligibility(c, cid, "not_interested")
    c.close()
    assert not result.eligible


def test_wrong_number_is_not_eligible(db):
    cid = add_contact(db)
    c = conn(db)
    result = determine_eligibility(c, cid, "wrong_number")
    c.close()
    assert not result.eligible


def test_second_identical_follow_up_is_blocked(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    result = determine_eligibility(c, cid, "hot_lead")
    c.close()
    assert not result.eligible
    assert "already exists" in result.reason


def test_rejected_follow_up_allows_a_new_one(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    reject_follow_up(c, fid)
    result = determine_eligibility(c, cid, "hot_lead")
    c.close()
    assert result.eligible


# ---------------------------------------------------------------- suppression
def test_contact_on_suppression_list_is_blocked(db):
    cid = add_contact(db)
    c = conn(db)
    suppress_contact(c, cid, "opt_out", "sms_keyword")
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed
    assert "opt_out" in result.reason


def test_missing_phone_status_is_blocked(db):
    c = sqlite3.connect(db)
    c.execute("PRAGMA foreign_keys = ON")
    cur = c.execute(
        "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
        "VALUES ('cx', '+15550000001', 'x@x.com', 'X', 'en')")
    cid = cur.lastrowid
    c.commit()
    c.close()
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed
    assert "entity resolution" in result.reason


def test_malformed_phone_is_blocked(db):
    cid = add_contact(db, phone_status="malformed")
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed
    assert "malformed" in result.reason


def test_shared_duplicate_phone_is_blocked(db):
    cid = add_contact(db, phone_status="shared_duplicate")
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed


def test_shared_primary_phone_is_not_blocked(db):
    cid = add_contact(db, phone_status="shared_primary")
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert not result.suppressed


def test_quiet_hours_at_night_blocks(db):
    cid = add_contact(db)
    c = conn(db)
    result = check_suppression(c, cid, now=NIGHTTIME)
    c.close()
    assert result.suppressed
    assert "quiet hours" in result.reason


def test_quiet_hours_early_morning_blocks(db):
    cid = add_contact(db)
    c = conn(db)
    result = check_suppression(c, cid, now=datetime(2026, 7, 1, 7, 0, 0))
    c.close()
    assert result.suppressed


def test_daytime_is_not_quiet(db):
    cid = add_contact(db)
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert not result.suppressed


def test_suppress_contact_is_idempotent(db):
    cid = add_contact(db)
    c = conn(db)
    suppress_contact(c, cid, "opt_out", "sms_keyword")
    suppress_contact(c, cid, "opt_out", "manual")
    rows = c.execute(
        "SELECT COUNT(*) FROM suppression_list WHERE contact_id = ?", (cid,)).fetchone()[0]
    c.close()
    assert rows == 1


def test_stop_keyword_triggers_opt_out(db):
    cid = add_contact(db)
    add_message(db, cid, "STOP", direction="inbound")
    c = conn(db)
    added = scan_for_opt_outs(c)
    c.close()
    assert added == 1
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed


def test_alto_keyword_triggers_opt_out(db):
    cid = add_contact(db)
    add_message(db, cid, "alto", direction="inbound")
    c = conn(db)
    added = scan_for_opt_outs(c)
    c.close()
    assert added == 1


def test_normal_message_does_not_trigger_opt_out(db):
    cid = add_contact(db)
    add_message(db, cid, "Yes I'm very interested", direction="inbound")
    c = conn(db)
    added = scan_for_opt_outs(c)
    c.close()
    assert added == 0


def test_scan_opt_outs_does_not_duplicate(db):
    cid = add_contact(db)
    add_message(db, cid, "STOP")
    c = conn(db)
    scan_for_opt_outs(c)
    scan_for_opt_outs(c)
    rows = c.execute(
        "SELECT COUNT(*) FROM suppression_list WHERE contact_id = ?", (cid,)).fetchone()[0]
    c.close()
    assert rows == 1


# ---------------------------------------------------------------- approval gate
def test_follow_up_starts_as_pending(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, status = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    c.close()
    assert status == "pending"


def test_approve_moves_to_approved(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    assert approve_follow_up(c, fid)
    row = c.execute("SELECT status FROM follow_ups WHERE id = ?", (fid,)).fetchone()
    c.close()
    assert row[0] == "approved"


def test_cannot_approve_a_suppressed_follow_up(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    suppress_contact(c, cid, "opt_out", "manual")
    fid, status = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    assert status == "suppressed"
    assert not approve_follow_up(c, fid)
    c.close()


def test_reject_moves_to_rejected(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    assert reject_follow_up(c, fid)
    row = c.execute("SELECT status FROM follow_ups WHERE id = ?", (fid,)).fetchone()
    c.close()
    assert row[0] == "rejected"


# ---------------------------------------------------------------- send and idempotency
def test_send_approved_follow_up_calls_quo(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    sent = []
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    approve_follow_up(c, fid)
    ok, reason = send_follow_up(
        c, fid, quo_send_fn=lambda phone, msg: sent.append((phone, msg)), now=DAYTIME)
    c.close()
    assert ok
    assert reason == "sent"
    assert len(sent) == 1
    assert sent[0][0] == "+15551234567"


def test_send_unapproved_follow_up_is_blocked(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    ok, reason = send_follow_up(c, fid, quo_send_fn=lambda p, m: None, now=DAYTIME)
    c.close()
    assert not ok
    assert "not approved" in reason


def test_send_twice_is_idempotency_blocked(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    sent = []
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    approve_follow_up(c, fid)
    send_follow_up(c, fid, quo_send_fn=lambda p, m: sent.append(m), now=DAYTIME)
    ok, reason = send_follow_up(c, fid, quo_send_fn=lambda p, m: sent.append(m), now=DAYTIME)
    c.close()
    assert not ok
    assert "already sent" in reason
    assert len(sent) == 1


def test_send_logs_the_outcome(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    approve_follow_up(c, fid)
    send_follow_up(c, fid, quo_send_fn=lambda p, m: None, now=DAYTIME)
    log = c.execute(
        "SELECT outcome FROM follow_up_log WHERE follow_up_id = ?", (fid,)).fetchone()
    c.close()
    assert log[0] == "sent"


def test_send_error_is_logged_not_raised(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "hot_lead", "schedule_tour", now=DAYTIME)
    approve_follow_up(c, fid)

    def always_fails(p, m):
        raise RuntimeError("network down")

    ok, reason = send_follow_up(c, fid, quo_send_fn=always_fails, now=DAYTIME)
    log = c.execute(
        "SELECT outcome FROM follow_up_log WHERE follow_up_id = ?", (fid,)).fetchone()
    c.close()
    assert not ok
    assert "send error" in reason
    assert log[0] == "error"


# ---------------------------------------------------------------- full pipeline
def test_not_interested_suppresses_and_skips(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    result = process_classified_contact(c, cid, tid, "not_interested", now=DAYTIME)
    c.close()
    assert result["action"] == "skipped"
    c = conn(db)
    suppressed = c.execute(
        "SELECT reason FROM suppression_list WHERE contact_id = ?", (cid,)).fetchone()
    c.close()
    assert suppressed[0] == "opt_out"


def test_hot_lead_in_quiet_hours_creates_suppressed_follow_up(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    result = process_classified_contact(c, cid, tid, "hot_lead", now=NIGHTTIME)
    c.close()
    assert result["action"] == "follow_up_created"
    assert result["status"] == "suppressed"


def test_hot_lead_in_daytime_creates_pending_follow_up(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    result = process_classified_contact(c, cid, tid, "hot_lead", now=DAYTIME)
    c.close()
    assert result["action"] == "follow_up_created"
    assert result["status"] == "pending"
    assert result["follow_up_type"] == "schedule_tour"


def test_full_pipeline_hot_lead_to_sent(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    sent = []
    c = conn(db)
    result = process_classified_contact(c, cid, tid, "hot_lead", now=DAYTIME)
    fid = result["follow_up_id"]
    approve_follow_up(c, fid)
    ok, _ = send_follow_up(c, fid, quo_send_fn=lambda p, m: sent.append(m), now=DAYTIME)
    c.close()
    assert ok
    assert len(sent) == 1
    assert "tour" in sent[0].lower()




# ---------------------------------------------------------------- DNC list
def test_number_on_dnc_list_is_blocked(db):
    from follow_up.follow_up_engine import add_to_dnc_list
    cid = add_contact(db, phone="+15559990001")
    c = conn(db)
    add_to_dnc_list(c, "+15559990001")
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert result.suppressed
    assert "DNC" in result.reason


def test_number_not_on_dnc_list_is_not_blocked_by_dnc(db):
    cid = add_contact(db, phone="+15559990002")
    c = conn(db)
    result = check_suppression(c, cid, now=DAYTIME)
    c.close()
    assert not result.suppressed


def test_dnc_add_is_idempotent(db):
    from follow_up.follow_up_engine import add_to_dnc_list
    c = conn(db)
    add_to_dnc_list(c, "+15559990003")
    add_to_dnc_list(c, "+15559990003")
    rows = c.execute("SELECT COUNT(*) FROM dnc_numbers WHERE phone_number = ?",
                     ("+15559990003",)).fetchone()[0]
    c.close()
    assert rows == 1


# ---------------------------------------------------------------- cadence
def test_nurture_gets_check_in_after_cadence_days_if_still_nurture(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, status = create_follow_up(c, cid, tid, "nurture", "send_listings", now=DAYTIME)
    approve_follow_up(c, fid)
    send_follow_up(c, fid, quo_send_fn=lambda p, m: None, now=DAYTIME)
    c.close()

    later = DAYTIME + __import__("datetime").timedelta(days=4)
    c = conn(db)
    result = determine_eligibility(c, cid, "nurture", now=later)
    c.close()
    assert result.eligible
    assert result.follow_up_type == "check_in"


def test_nurture_does_not_get_check_in_before_cadence_days(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "nurture", "send_listings", now=DAYTIME)
    approve_follow_up(c, fid)
    send_follow_up(c, fid, quo_send_fn=lambda p, m: None, now=DAYTIME)
    c.close()

    soon = DAYTIME + __import__("datetime").timedelta(days=1)
    c = conn(db)
    result = determine_eligibility(c, cid, "nurture", now=soon)
    c.close()
    assert not result.eligible


def test_check_in_is_not_offered_twice(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    fid, _ = create_follow_up(c, cid, tid, "nurture", "send_listings", now=DAYTIME)
    approve_follow_up(c, fid)
    send_follow_up(c, fid, quo_send_fn=lambda p, m: None, now=DAYTIME)
    c.close()

    later = DAYTIME + __import__("datetime").timedelta(days=4)
    c = conn(db)
    create_follow_up(c, cid, tid, "nurture", "check_in", now=later)
    result = determine_eligibility(c, cid, "nurture", now=later)
    c.close()
    assert not result.eligible
    assert "check_in already exists" in result.reason


def test_cadence_does_not_trigger_if_send_listings_never_sent(db):
    cid = add_contact(db)
    tid = add_thread(db, cid)
    c = conn(db)
    create_follow_up(c, cid, tid, "nurture", "send_listings", now=DAYTIME)  # stays pending
    c.close()

    later = DAYTIME + __import__("datetime").timedelta(days=10)
    c = conn(db)
    result = determine_eligibility(c, cid, "nurture", now=later)
    c.close()
    assert not result.eligible
    assert "check_in" not in (result.follow_up_type or "")