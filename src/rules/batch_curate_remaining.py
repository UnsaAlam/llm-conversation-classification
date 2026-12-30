import sqlite3
import json
import random
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
TARGET_TOTAL = 370
SPOT_CHECK_COUNT = 25


def flatten_conversation(events):
    lines = []
    for e in events:
        if e["type"] == "message":
            lines.append(f"[SMS] {e['content']}")
        elif e["type"] == "call":
            if e.get("transcript"):
                lines.append(f"[CALL] {e['transcript']['content']}")
            if e.get("voicemail"):
                lines.append(f"[VOICEMAIL] {e['voicemail']['content']}")
    return "\n".join(lines)


def run():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    already_curated = cur.execute("SELECT thread_id FROM rulings").fetchall()
    already_curated_ids = set(r[0] for r in already_curated)

    remaining_needed = TARGET_TOTAL - len(already_curated_ids)
    if remaining_needed <= 0:
        print(f"Already have {len(already_curated_ids)} rulings, target of {TARGET_TOTAL} met.")
        conn.close()
        return

    candidates = cur.execute("""
        SELECT t.id, t.stable_id, t.contact_id, t.assembled_conversation, c.extracted_label
        FROM threads t
        JOIN classifications c ON c.thread_id = t.id
        WHERE t.stable_id NOT IN (SELECT thread_id FROM rulings)
        ORDER BY RANDOM()
        LIMIT ?
    """, (remaining_needed,)).fetchall()

    print(f"Batch-accepting model labels for {len(candidates)} threads (already have {len(already_curated_ids)} manually reviewed).")

    # Insert all as auto-accepted first
    for thread_id, stable_id, contact_id, conversation_json, suggested_label in candidates:
        cur.execute(
            """INSERT INTO rulings (contact_id, thread_id, expected_classification, notes)
               VALUES (?, ?, ?, ?)""",
            (contact_id, stable_id, suggested_label, "Auto-accepted model label, part of spot-checked batch"),
        )
    conn.commit()
    print(f"Inserted {len(candidates)} batch-accepted rulings.")

    # Now select a random spot-check subset for manual review
    spot_check_sample = random.sample(candidates, min(SPOT_CHECK_COUNT, len(candidates)))

    print(f"\nSpot-checking {len(spot_check_sample)} of the batch-accepted rulings.")
    print("Type the corrected label if wrong, or press Enter to confirm.\n")

    corrections = 0
    for thread_id, stable_id, contact_id, conversation_json, suggested_label in spot_check_sample:
        events = json.loads(conversation_json)
        text = flatten_conversation(events)

        print("=" * 60)
        print(text[:500])
        print("-" * 60)
        print(f"Batch-accepted as: {suggested_label}")
        answer = input(f"Confirm or correct [{suggested_label}]: ").strip().lower()

        if answer and answer != suggested_label and answer in {"hot_lead", "nurture", "not_interested", "wrong_number"}:
            cur.execute(
                "UPDATE rulings SET expected_classification = ?, notes = ? WHERE thread_id = ?",
                (answer, "Corrected during spot-check", stable_id),
            )
            corrections += 1
            conn.commit()

    total_final = cur.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
    error_rate = corrections / len(spot_check_sample) if spot_check_sample else 0

    print(f"\nSpot-check complete. {corrections} corrections out of {len(spot_check_sample)} checked ({error_rate:.1%} error rate in this sample).")
    print(f"Total rulings in corpus: {total_final}")

    conn.close()


if __name__ == "__main__":
    run()