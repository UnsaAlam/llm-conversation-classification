import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"


def backfill():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    v1 = cur.execute("SELECT id FROM rule_versions WHERE version = 'v1'").fetchone()
    if v1 is None:
        raise RuntimeError("Rule version 'v1' not found.")
    v1_id = v1[0]

    existing = cur.execute(
        "SELECT id FROM rule_change_log WHERE rule_version_id = ?", (v1_id,)
    ).fetchone()
    if existing:
        print(f"Version v1 already has a change log entry (id {existing[0]}). Nothing to do.")
        conn.close()
        return

    cur.execute(
        """INSERT INTO rule_change_log (rule_version_id, previous_version_id, change_summary, diff)
           VALUES (?, NULL, ?, ?)""",
        (
            v1_id,
            "Initial ruleset used for the project baseline. Created directly via load_rule_version.py "
            "before the versioned change-log system existed. This entry backfills that gap so every "
            "rule version in the system is traceable, with no exceptions.",
            "No diff available. This was the first rule version and predates the versioning tool.",
        ),
    )
    conn.commit()
    print(f"Backfilled change log entry for rule version 'v1' (id {v1_id}).")
    conn.close()


if __name__ == "__main__":
    backfill()