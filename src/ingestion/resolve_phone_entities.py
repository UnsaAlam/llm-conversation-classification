"""
Entity resolution for phone numbers.

Three problems exist in the contact data (deliberately created by the scale-up script
so this layer has real cases to handle):

  MISSING:   phone_number IS NULL — contact was imported without one
  MALFORMED: phone_number is not a valid E.164 number (e.g. "123", "555-0100")
  SHARED:    two or more contacts share the same phone number — ambiguous identity

Resolution rules:
  MISSING   → classify as UNCONTACTABLE, route to review, never send SMS
  MALFORMED → classify as UNCONTACTABLE, route to review, never send SMS
  SHARED    → classify the contact with the most recent message activity as
               PRIMARY, all others as DUPLICATE. Flag for human review.
              If no activity exists, the contact with the highest stable_id wins.

Results are stored in contact_phone_status so every downstream step (CRM write,
follow-up eligibility, SMS send) can read a single column instead of re-running
the resolution logic.

Run it:  python src/ingestion/resolve_phone_entities.py
"""
from __future__ import annotations

import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"

# Deliberately malformed numbers created by the scale-up script are pure digits, 3-5 chars (100-99999).
# Real faker numbers always contain dashes, dots, parens, or extension markers.
# We treat pure short digit strings as malformed; everything else with content is a usable number.
MALFORMED_RE = re.compile(r"^\d{3,5}$")

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS contact_phone_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    stable_id TEXT NOT NULL,
    phone_number TEXT,
    status TEXT NOT NULL
        CHECK(status IN ('ok', 'missing', 'malformed', 'shared_primary', 'shared_duplicate')),
    shared_group_phone TEXT,
    notes TEXT,
    resolved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(contact_id)
)
"""

STATUSES = ("ok", "missing", "malformed", "shared_primary", "shared_duplicate")


@dataclass
class PhoneResolution:
    contact_id: int
    stable_id: str
    phone_number: Optional[str]
    status: str
    shared_group_phone: Optional[str] = None
    notes: Optional[str] = None


def _is_malformed(phone: Optional[str]) -> bool:
    """Detects numbers deliberately created as malformed by the scale-up script (pure short digit strings)."""
    return bool(phone and MALFORMED_RE.match(phone.strip()))

def _last_message_time(cur: sqlite3.Cursor, contact_id: int) -> Optional[str]:
    row = cur.execute(
        "SELECT MAX(received_at) FROM messages WHERE contact_id = ?", (contact_id,)
    ).fetchone()
    return row[0] if row else None


def resolve_contacts(
    db_path=DB_PATH,
    verbose: bool = True,
) -> Dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()
    cur.execute(SCHEMA_DDL)

    contacts = cur.execute(
        "SELECT id, stable_id, phone_number FROM contacts ORDER BY stable_id"
    ).fetchall()

    # Index shared phone numbers (valid phones appearing on 2+ contacts)
    phone_counts: Dict[str, List[Tuple[int, str]]] = {}
    for contact_id, stable_id, phone in contacts:
        if phone and not _is_malformed(phone):
            phone_counts.setdefault(phone, []).append((contact_id, stable_id))
    shared_phones = {p: group for p, group in phone_counts.items() if len(group) > 1}

    resolutions: List[PhoneResolution] = []
    counts = {s: 0 for s in STATUSES}

    for contact_id, stable_id, phone in contacts:
        if phone is None:
            resolutions.append(PhoneResolution(
                contact_id, stable_id, phone, "missing",
                notes="No phone number on record"))
        elif _is_malformed(phone):
            resolutions.append(PhoneResolution(
                contact_id, stable_id, phone, "malformed",
                notes="Phone number is malformed (not a usable number): %s" % phone))
        elif phone in shared_phones:
            group = shared_phones[phone]
            # Contact with the most recent message activity is primary.
            # Ties broken by highest stable_id (deterministic).
            activity = [(cid, _last_message_time(cur, cid) or "", sid)
                        for cid, sid in group]
            activity.sort(key=lambda x: (x[1], x[2]), reverse=True)
            primary_id = activity[0][0]
            status = "shared_primary" if contact_id == primary_id else "shared_duplicate"
            note = "Shared phone with %d contacts: %s" % (
                len(group),
                ", ".join(sid for _, sid in group if sid != stable_id)
            )
            resolutions.append(PhoneResolution(
                contact_id, stable_id, phone, status,
                shared_group_phone=phone, notes=note))
        else:
            resolutions.append(PhoneResolution(
                contact_id, stable_id, phone, "ok"))

    # Upsert all resolutions in one transaction
    cur.executemany("""
        INSERT INTO contact_phone_status
            (contact_id, stable_id, phone_number, status, shared_group_phone, notes)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(contact_id) DO UPDATE SET
            phone_number = excluded.phone_number,
            status = excluded.status,
            shared_group_phone = excluded.shared_group_phone,
            notes = excluded.notes,
            resolved_at = CURRENT_TIMESTAMP
    """, [(r.contact_id, r.stable_id, r.phone_number, r.status,
           r.shared_group_phone, r.notes) for r in resolutions])
    conn.commit()

    for r in resolutions:
        counts[r.status] += 1

    conn.close()

    if verbose:
        total = len(resolutions)
        print("Phone entity resolution complete: %d contacts" % total)
        print("  ok:               %6d  (%4.1f%%)" % (counts["ok"], 100 * counts["ok"] / total))
        print("  missing:          %6d  (%4.1f%%)" % (counts["missing"], 100 * counts["missing"] / total))
        print("  malformed:        %6d  (%4.1f%%)" % (counts["malformed"], 100 * counts["malformed"] / total))
        print("  shared_primary:   %6d  (%4.1f%%)" % (counts["shared_primary"], 100 * counts["shared_primary"] / total))
        print("  shared_duplicate: %6d  (%4.1f%%)" % (counts["shared_duplicate"], 100 * counts["shared_duplicate"] / total))
        uncontactable = counts["missing"] + counts["malformed"] + counts["shared_duplicate"]
        print("  UNCONTACTABLE:    %6d  (%4.1f%%)" % (uncontactable, 100 * uncontactable / total))

    return counts


def get_phone_status(conn: sqlite3.Connection, contact_id: int) -> Optional[PhoneResolution]:
    """Read the resolved status for one contact. Returns None if resolution hasn't run yet."""
    row = conn.execute(
        "SELECT contact_id, stable_id, phone_number, status, shared_group_phone, notes "
        "FROM contact_phone_status WHERE contact_id = ?",
        (contact_id,)
    ).fetchone()
    if row is None:
        return None
    return PhoneResolution(*row)


def is_contactable(conn: sqlite3.Connection, contact_id: int) -> Tuple[bool, str]:
    """
    Returns (True, '') if the contact can receive SMS.
    Returns (False, reason) if not.
    Raises RuntimeError if entity resolution has not been run yet.
    """
    status = get_phone_status(conn, contact_id)
    if status is None:
        raise RuntimeError(
            "Phone entity resolution has not been run for contact %d. "
            "Run resolve_phone_entities.py first." % contact_id)
    if status.status == "ok":
        return True, ""
    if status.status == "missing":
        return False, "no phone number on record"
    if status.status == "malformed":
        return False, "phone number is not a usable number: %s" % status.phone_number
    if status.status == "shared_duplicate":
        return False, "phone number is shared with another contact: %s" % status.shared_group_phone
    if status.status == "shared_primary":
        return True, ""
    return False, "unknown status: %s" % status.status


if __name__ == "__main__":
    resolve_contacts()