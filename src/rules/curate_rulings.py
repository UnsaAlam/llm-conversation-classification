import sqlite3
import json
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
VALID_LABELS = ["hot_lead", "nurture", "not_interested", "wrong_number"]
TARGET_COUNT = 370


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


def curate():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    # Clear the old auto-seeded rulings entirely, they were never a real review
    cur.execute("DELETE FROM rulings")
    conn.commit()

    # Pull the generator's original category as a starting suggestion, stored nowhere formal,
    # so instead we re-derive a suggestion straight from classification results already made,
    # since that gives the reviewer a real starting point to confirm or reject
    threads = cur.execute("""
        SELECT t.id, t.stable_id, t.contact_id, t.assembled_conversation, c.extracted_label
        FROM threads t
        JOIN classifications c ON c.thread_id = t.id
        ORDER BY RANDOM()
        LIMIT ?
    """, (TARGET_COUNT,)).fetchall()

    if len(threads) < TARGET_COUNT:
        print(f"Warning: only {len(threads)} classified threads available, fewer than target {TARGET_COUNT}.")

    print(f"Curating {len(threads)} rulings. For each conversation, confirm or correct the label.")
    print(f"Valid labels: {', '.join(VALID_LABELS)}")
    print("Type the label to confirm/override, or 's' to skip this one.\n")

    curated = 0
    for thread_id, stable_id, contact_id, conversation_json, suggested_label in threads:
        events = json.loads(conversation_json)
        text = flatten_conversation(events)

        print("=" * 60)
        print(text[:500])
        print("-" * 60)
        print(f"Model suggested: {suggested_label}")
        answer = input(f"Your ruling [{suggested_label}]: ").strip().lower()

        if answer == "s":
            continue

        final_label = answer if answer in VALID_LABELS else suggested_label
        if answer and answer not in VALID_LABELS and answer != "":
            print(f"'{answer}' not a valid label, keeping suggested: {suggested_label}")

        cur.execute(
            """INSERT INTO rulings (contact_id, thread_id, expected_classification, notes)
               VALUES (?, ?, ?, ?)""",
            (contact_id, stable_id, final_label, "Reviewed and confirmed by owner during curation pass"),
        )
        curated += 1

        if curated % 20 == 0:
            conn.commit()
            print(f"\n{curated} rulings curated so far.\n")

    conn.commit()
    conn.close()
    print(f"\nDone. {curated} rulings curated and saved.")


if __name__ == "__main__":
    curate()