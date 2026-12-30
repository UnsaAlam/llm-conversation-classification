import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
TARGET_TOTAL = 370
INDEPENDENT_NOTES = (
    "Reviewed and confirmed by owner during curation pass",
    "Corrected during spot-check",
)


def run():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    total_before = cur.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
    unique_before = cur.execute("SELECT COUNT(DISTINCT thread_id) FROM rulings").fetchone()[0]
    print(f"Before: {total_before} rows, {unique_before} unique threads")

    # Keep one row per thread. Prefer an independently reviewed row over an
    # auto-accepted one. If both rows are the same type, keep the newest.
    rows = cur.execute("SELECT id, thread_id, notes FROM rulings ORDER BY id").fetchall()
    keep = {}
    for rid, tid, notes in rows:
        is_indep = notes in INDEPENDENT_NOTES
        if tid not in keep:
            keep[tid] = (rid, is_indep)
        else:
            kept_id, kept_indep = keep[tid]
            if is_indep and not kept_indep:
                keep[tid] = (rid, True)
            elif is_indep == kept_indep and rid > kept_id:
                keep[tid] = (rid, is_indep)

    keep_ids = {v[0] for v in keep.values()}
    delete_ids = [(r[0],) for r in rows if r[0] not in keep_ids]
    cur.executemany("DELETE FROM rulings WHERE id = ?", delete_ids)
    conn.commit()
    print(f"Deleted {len(delete_ids)} duplicate rows")

    # Enforce uniqueness at the database level so this cannot happen again
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_ruling_thread ON rulings(thread_id)")

    # Tie every ruling to the rule version it was made under
    rule_version_id = cur.execute("SELECT id FROM rule_versions WHERE version = 'v1'").fetchone()[0]
    cur.execute("UPDATE rulings SET rule_version_id = ? WHERE rule_version_id IS NULL", (rule_version_id,))
    conn.commit()

    # Top back up to the target with threads not already in the corpus
    current = cur.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
    needed = TARGET_TOTAL - current
    if needed > 0:
        candidates = cur.execute("""
            SELECT t.stable_id, t.contact_id, c.extracted_label
            FROM threads t
            JOIN classifications c ON c.thread_id = t.id
            WHERE t.stable_id NOT IN (SELECT thread_id FROM rulings)
            ORDER BY RANDOM()
            LIMIT ?
        """, (needed,)).fetchall()
        for stable_id, contact_id, label in candidates:
            cur.execute(
                """INSERT INTO rulings (contact_id, thread_id, expected_classification, notes, rule_version_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (contact_id, stable_id, label, "Auto-accepted model label, top-up after dedupe", rule_version_id),
            )
        conn.commit()
        print(f"Topped up {len(candidates)} new unique threads")

    total_after = cur.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
    unique_after = cur.execute("SELECT COUNT(DISTINCT thread_id) FROM rulings").fetchone()[0]
    indep_after = cur.execute(
        f"SELECT COUNT(*) FROM rulings WHERE notes IN ({','.join('?' * len(INDEPENDENT_NOTES))})",
        INDEPENDENT_NOTES,
    ).fetchone()[0]
    print(f"After: {total_after} rows, {unique_after} unique threads, {indep_after} independently reviewed")
    conn.close()


if __name__ == "__main__":
    run()