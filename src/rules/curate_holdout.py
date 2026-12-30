import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
TARGET = 50
SHORTCUTS = {"1": "hot_lead", "2": "nurture", "3": "not_interested", "4": "wrong_number"}
HOLDOUT_NOTE = "Blind holdout label, reviewed without model suggestion"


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

    columns = [row[1] for row in cur.execute("PRAGMA table_info(rulings)")]
    if "split" not in columns:
        raise RuntimeError("rulings.split is missing. Run python src/database/init_db.py first.")

    rule_version_id = cur.execute("SELECT id FROM rule_versions WHERE version = 'v1'").fetchone()[0]
    labeled = cur.execute("SELECT COUNT(*) FROM rulings WHERE split = 'holdout'").fetchone()[0]
    if labeled >= TARGET:
        print(f"Holdout already has {labeled} cases. Target of {TARGET} met.")
        conn.close()
        return

    # Only threads that are not already in the rulings corpus
    candidates = cur.execute("""
        SELECT stable_id, contact_id, assembled_conversation FROM threads
        WHERE stable_id NOT IN (SELECT thread_id FROM rulings)
        ORDER BY RANDOM()
    """).fetchall()

    print("BLIND HOLDOUT LABELING. No model suggestion is shown. Label from the conversation only.")
    print("  1 = hot_lead        clear urgency: tour, offer, price with intent to move fast")
    print("  2 = nurture         interested but not ready: thinking, comparing, send more options")
    print("  3 = not_interested  declines: stop contacting, remove me, already bought")
    print("  4 = wrong_number    not them: wrong number, never inquired, who is this")
    print("  s = skip (genuinely unclear)    q = save and quit\n")

    for stable_id, contact_id, conversation_json in candidates:
        if labeled >= TARGET:
            break
        text = flatten_conversation(json.loads(conversation_json))
        if not text.strip():
            continue

        print("=" * 60)
        print(f"[{labeled + 1}/{TARGET}]")
        print(text[:800])
        print("-" * 60)

        while True:
            answer = input("Label (1-4, s, q): ").strip().lower()
            if answer in SHORTCUTS or answer in SHORTCUTS.values() or answer in ("s", "q"):
                break
            print("Invalid input. Use 1, 2, 3, 4, s, or q.")

        if answer == "q":
            break
        if answer == "s":
            continue

        label = SHORTCUTS.get(answer, answer)
        cur.execute(
            """INSERT INTO rulings (contact_id, thread_id, expected_classification, notes, rule_version_id, split)
               VALUES (?, ?, ?, ?, ?, 'holdout')""",
            (contact_id, stable_id, label, HOLDOUT_NOTE, rule_version_id),
        )
        conn.commit()  # saved after every label, so quitting never loses work
        labeled += 1

    print(f"\nHoldout cases labeled: {labeled}/{TARGET}")
    for label, count in cur.execute(
        "SELECT expected_classification, COUNT(*) FROM rulings WHERE split = 'holdout' GROUP BY expected_classification"
    ):
        print(f"  {label}: {count}")
    conn.close()


if __name__ == "__main__":
    run()