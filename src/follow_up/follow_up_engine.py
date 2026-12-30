"""
Day 11: Follow-up eligibility, suppression, approval gating, and idempotency.

Flow for every classified contact:
  1. determine_eligibility()  — is a follow-up warranted given the classification?
  2. check_suppression()      — is the contact suppressed (opt-out, DNC, wrong number, quiet hours, bad phone)?
  3. create_follow_up()       — write a PENDING follow-up (never sent automatically)
  4. approve_follow_up()      — human or automated gate flips status to APPROVED
  5. send_follow_up()         — idempotency check, then send via Quo, then log

Rules enforced here:
  - hot_lead    → schedule_tour follow-up
  - nurture     → send_listings, then a check_in follow-up after CADENCE_DAYS if still nurture
  - not_interested / wrong_number → suppress, no follow-up
  - Any contact on the suppression list → no follow-up, logged as suppressed
  - Any contact on the DNC list (by phone number) → no follow-up
  - Quiet hours 9pm–8am (contact's local timezone assumed UTC for now) → hold
  - Uncontactable phone → no follow-up
  - A contact cannot receive the same follow_up_type twice unless the previous one was rejected
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional, Tuple

logger = logging.getLogger("follow_up")

QUIET_START = time(21, 0)
QUIET_END = time(8, 0)

OPT_OUT_KEYWORDS = {"stop", "unsubscribe", "cancel", "quit", "end", "alto", "parar"}

ELIGIBLE_CLASSIFICATIONS = {
    "hot_lead": "schedule_tour",
    "nurture": "send_listings",
}
# Cadence: a nurture contact who received send_listings and never converted gets a
# check_in follow-up this many days after the last SENT follow-up, if still classified nurture.
CADENCE_DAYS = 3

TEMPLATES = {
    "schedule_tour": (
        "Hi {name}, thanks for your interest! I'd love to schedule a tour for you. "
        "What time works best this week?"
    ),
    "send_listings": (
        "Hi {name}, I have some new listings that match what you're looking for. "
        "I'll send them over — let me know if any catch your eye."
    ),
    "check_in": (
        "Hi {name}, just checking in to see if you're still looking. "
        "Happy to help whenever you're ready."
    ),
}


@dataclass
class EligibilityResult:
    eligible: bool
    follow_up_type: Optional[str]
    reason: str


def determine_eligibility(
    conn: sqlite3.Connection,
    contact_id: int,
    classification: str,
    now: Optional[datetime] = None,
) -> EligibilityResult:
    """Determine whether a follow-up is warranted for this classification, including cadence."""
    now = now or datetime.utcnow()
    follow_up_type = ELIGIBLE_CLASSIFICATIONS.get(classification)

    if follow_up_type is None:
        return EligibilityResult(
            eligible=False,
            follow_up_type=None,
            reason="classification '%s' does not warrant a follow-up" % classification,
        )

    existing = conn.execute(
        "SELECT id, status, sent_at FROM follow_ups "
        "WHERE contact_id = ? AND follow_up_type = ? AND status != 'rejected' "
        "ORDER BY created_at DESC LIMIT 1",
        (contact_id, follow_up_type),
    ).fetchone()

    if existing is None:
        return EligibilityResult(eligible=True, follow_up_type=follow_up_type, reason="eligible")

    existing_id, existing_status, sent_at = existing

    # Cadence: a nurture contact whose send_listings follow-up was SENT more than
    # CADENCE_DAYS ago, and who is still classified nurture, becomes eligible for a
    # check_in follow-up. This only applies to the send_listings -> check_in path.
    if classification == "nurture" and follow_up_type == "send_listings" and existing_status == "sent" and sent_at:
        try:
            sent_dt = datetime.strptime(sent_at, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            sent_dt = None
        if sent_dt is not None and (now - sent_dt).days >= CADENCE_DAYS:
            checkin_existing = conn.execute(
                "SELECT id, status FROM follow_ups "
                "WHERE contact_id = ? AND follow_up_type = 'check_in' AND status != 'rejected' "
                "ORDER BY created_at DESC LIMIT 1",
                (contact_id,),
            ).fetchone()
            if checkin_existing is None:
                return EligibilityResult(eligible=True, follow_up_type="check_in",
                                         reason="cadence: %d+ days since send_listings, still nurture" % CADENCE_DAYS)
            return EligibilityResult(
                eligible=False, follow_up_type="check_in",
                reason="check_in already exists with status '%s' (id %d)"
                       % (checkin_existing[1], checkin_existing[0]))

    return EligibilityResult(
        eligible=False,
        follow_up_type=follow_up_type,
        reason="follow_up '%s' already exists with status '%s' (id %d)"
               % (follow_up_type, existing_status, existing_id),
    )


@dataclass
class SuppressionResult:
    suppressed: bool
    reason: Optional[str]


def check_suppression(
    conn: sqlite3.Connection,
    contact_id: int,
    now: Optional[datetime] = None,
) -> SuppressionResult:
    now = now or datetime.utcnow()

    row = conn.execute(
        "SELECT reason FROM suppression_list WHERE contact_id = ? ORDER BY added_at DESC LIMIT 1",
        (contact_id,),
    ).fetchone()
    if row:
        return SuppressionResult(suppressed=True, reason="on suppression list: %s" % row[0])

    # DNC list (checked by phone number, independent of the contact-level suppression list)
    phone = (conn.execute(
        "SELECT phone_number FROM contacts WHERE id = ?", (contact_id,)
    ).fetchone() or (None,))[0]
    if check_dnc_list(conn, phone):
        return SuppressionResult(suppressed=True, reason="phone number is on the DNC list")

    phone_row = conn.execute(
        "SELECT status FROM contact_phone_status WHERE contact_id = ?", (contact_id,)
    ).fetchone()
    if phone_row is None:
        return SuppressionResult(
            suppressed=True,
            reason="phone entity resolution has not been run — cannot verify phone is contactable")
    if phone_row[0] not in ("ok", "shared_primary"):
        return SuppressionResult(
            suppressed=True,
            reason="phone status is '%s' — contact is not reachable by SMS" % phone_row[0])

    current_time = now.time()
    in_quiet = current_time >= QUIET_START or current_time < QUIET_END
    if in_quiet:
        return SuppressionResult(
            suppressed=True,
            reason="quiet hours (%s UTC, window is %s–%s)"
                   % (current_time.strftime("%H:%M"), QUIET_START.strftime("%H:%M"),
                      QUIET_END.strftime("%H:%M")))

    return SuppressionResult(suppressed=False, reason=None)


def check_dnc_list(conn: sqlite3.Connection, phone_number: Optional[str]) -> bool:
    """Checks a phone number against the dnc_numbers table. Returns True if it is on the DNC list."""
    if not phone_number:
        return False
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dnc_numbers ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, phone_number TEXT UNIQUE NOT NULL, "
        "added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    row = conn.execute(
        "SELECT 1 FROM dnc_numbers WHERE phone_number = ?", (phone_number,)
    ).fetchone()
    return row is not None


def add_to_dnc_list(conn: sqlite3.Connection, phone_number: str) -> None:
    """Adds a phone number to the DNC list. Safe to call multiple times."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dnc_numbers ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, phone_number TEXT UNIQUE NOT NULL, "
        "added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO dnc_numbers (phone_number) VALUES (?)", (phone_number,)
    )
    conn.commit()


def suppress_contact(
    conn: sqlite3.Connection,
    contact_id: int,
    reason: str,
    source: str,
) -> None:
    phone = (conn.execute(
        "SELECT phone_number FROM contacts WHERE id = ?", (contact_id,)
    ).fetchone() or (None,))[0]
    existing = conn.execute(
        "SELECT id FROM suppression_list WHERE contact_id = ? AND reason = ?",
        (contact_id, reason),
    ).fetchone()
    if not existing:
        conn.execute(
            "INSERT INTO suppression_list (contact_id, phone_number, reason) "
            "VALUES (?, ?, ?)",
            (contact_id, phone, reason),
        )
    conn.commit()
    logger.info("Suppressed contact %d: %s (source: %s)", contact_id, reason, source)


def scan_for_opt_outs(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT DISTINCT m.contact_id, m.body FROM messages m "
        "WHERE m.direction = 'inbound' "
        "AND m.contact_id NOT IN "
        "  (SELECT contact_id FROM suppression_list WHERE reason = 'opt_out')"
    ).fetchall()
    added = 0
    for contact_id, body in rows:
        words = set((body or "").lower().split())
        if words & OPT_OUT_KEYWORDS:
            suppress_contact(conn, contact_id, "opt_out", "sms_keyword")
            added += 1
    return added


def create_follow_up(
    conn: sqlite3.Connection,
    contact_id: int,
    thread_id: int,
    classification: str,
    follow_up_type: str,
    contact_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[int, str]:
    now = now or datetime.utcnow()
    suppression = check_suppression(conn, contact_id, now=now)
    name = contact_name or "there"
    message = TEMPLATES[follow_up_type].format(name=name)

    if suppression.suppressed:
        cur = conn.execute(
            "INSERT INTO follow_ups (contact_id, thread_id, classification, follow_up_type, "
            "message_body, status, suppression_reason) VALUES (?, ?, ?, ?, ?, 'suppressed', ?)",
            (contact_id, thread_id, classification, follow_up_type, message, suppression.reason),
        )
        follow_up_id = cur.lastrowid
        conn.execute(
            "INSERT INTO follow_up_log (follow_up_id, contact_id, outcome, reason) "
            "VALUES (?, ?, 'suppressed', ?)",
            (follow_up_id, contact_id, suppression.reason),
        )
        conn.commit()
        return follow_up_id, "suppressed"

    cur = conn.execute(
        "INSERT INTO follow_ups (contact_id, thread_id, classification, follow_up_type, "
        "message_body, status) VALUES (?, ?, ?, ?, ?, 'pending')",
        (contact_id, thread_id, classification, follow_up_type, message),
    )
    follow_up_id = cur.lastrowid
    conn.commit()
    return follow_up_id, "pending"


def approve_follow_up(conn: sqlite3.Connection, follow_up_id: int) -> bool:
    row = conn.execute("SELECT status FROM follow_ups WHERE id = ?", (follow_up_id,)).fetchone()
    if row is None:
        raise ValueError("Follow-up %d does not exist" % follow_up_id)
    if row[0] != "pending":
        return False
    conn.execute(
        "UPDATE follow_ups SET status = 'approved', approved_at = CURRENT_TIMESTAMP WHERE id = ?",
        (follow_up_id,))
    conn.commit()
    return True


def reject_follow_up(conn: sqlite3.Connection, follow_up_id: int) -> bool:
    row = conn.execute("SELECT status FROM follow_ups WHERE id = ?", (follow_up_id,)).fetchone()
    if row is None:
        raise ValueError("Follow-up %d does not exist" % follow_up_id)
    if row[0] != "pending":
        return False
    conn.execute("UPDATE follow_ups SET status = 'rejected' WHERE id = ?", (follow_up_id,))
    conn.commit()
    return True


def send_follow_up(
    conn: sqlite3.Connection,
    follow_up_id: int,
    quo_send_fn,
    now: Optional[datetime] = None,
) -> Tuple[bool, str]:
    now = now or datetime.utcnow()
    row = conn.execute(
        "SELECT fu.status, fu.contact_id, fu.message_body, fu.follow_up_type, c.phone_number "
        "FROM follow_ups fu JOIN contacts c ON c.id = fu.contact_id WHERE fu.id = ?",
        (follow_up_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Follow-up %d does not exist" % follow_up_id)

    status, contact_id, message, follow_up_type, phone = row

    if status == "sent":
        conn.execute(
            "INSERT INTO follow_up_log (follow_up_id, contact_id, outcome, reason) "
            "VALUES (?, ?, 'duplicate_blocked', 'already sent')",
            (follow_up_id, contact_id))
        conn.commit()
        return False, "already sent (idempotency block)"

    if status != "approved":
        return False, "follow-up is not approved (status: %s)" % status

    suppression = check_suppression(conn, contact_id, now=now)
    if suppression.suppressed:
        conn.execute(
            "UPDATE follow_ups SET status = 'suppressed', suppression_reason = ? WHERE id = ?",
            (suppression.reason, follow_up_id))
        conn.execute(
            "INSERT INTO follow_up_log (follow_up_id, contact_id, outcome, reason) "
            "VALUES (?, ?, 'suppressed', ?)",
            (follow_up_id, contact_id, suppression.reason))
        conn.commit()
        return False, "suppressed at send time: %s" % suppression.reason

    try:
        quo_send_fn(phone, message)
        conn.execute(
            "UPDATE follow_ups SET status = 'sent', sent_at = ? WHERE id = ?",
            (now.strftime("%Y-%m-%d %H:%M:%S"), follow_up_id))
        conn.execute(
            "INSERT INTO follow_up_log (follow_up_id, contact_id, outcome) VALUES (?, ?, 'sent')",
            (follow_up_id, contact_id))
        conn.commit()
        return True, "sent"
    except Exception as exc:
        conn.execute(
            "INSERT INTO follow_up_log (follow_up_id, contact_id, outcome, reason) "
            "VALUES (?, ?, 'error', ?)",
            (follow_up_id, contact_id, str(exc)))
        conn.commit()
        return False, "send error: %s" % exc


def process_classified_contact(
    conn: sqlite3.Connection,
    contact_id: int,
    thread_id: int,
    classification: str,
    contact_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    now = now or datetime.utcnow()

    if classification in ("not_interested", "wrong_number"):
        suppress_contact(conn, contact_id, "opt_out", "classification")

    eligibility = determine_eligibility(conn, contact_id, classification, now=now)
    if not eligibility.eligible:
        return {"action": "skipped", "reason": eligibility.reason}

    follow_up_id, status = create_follow_up(
        conn, contact_id, thread_id, classification,
        eligibility.follow_up_type, contact_name=contact_name, now=now)

    return {
        "action": "follow_up_created",
        "follow_up_id": follow_up_id,
        "follow_up_type": eligibility.follow_up_type,
        "status": status,
    }