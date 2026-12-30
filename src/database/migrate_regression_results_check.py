import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"


def migrate():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = OFF")
    cur = conn.cursor()

    existing = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='regression_results'"
    ).fetchone()
    if existing and "flagged_for_review" in existing[0]:
        print("regression_results already allows 'flagged_for_review'. Nothing to do.")
        conn.close()
        return

    cur.executescript("""
        ALTER TABLE regression_results RENAME TO regression_results_old;

        CREATE TABLE regression_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL REFERENCES regression_runs(id),
            ruling_id INTEGER NOT NULL REFERENCES rulings(id),
            thread_stable_id TEXT NOT NULL,
            input_conversation TEXT,
            expected_label TEXT NOT NULL,
            actual_label TEXT,
            baseline_label TEXT,
            rule_version_id INTEGER REFERENCES rule_versions(id),
            raw_model_output TEXT,
            is_match INTEGER NOT NULL,
            change_type TEXT CHECK(change_type IN ('baseline', 'still_correct', 'still_wrong', 'regression', 'fix', 'no_baseline', 'error', 'transient_failure', 'flagged_for_review')) NOT NULL,
            difference TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        INSERT INTO regression_results
            (id, run_id, ruling_id, thread_stable_id, input_conversation, expected_label,
             actual_label, baseline_label, rule_version_id, raw_model_output, is_match,
             change_type, difference, created_at)
        SELECT
            id, run_id, ruling_id, thread_stable_id, input_conversation, expected_label,
            actual_label, baseline_label, rule_version_id, raw_model_output, is_match,
            change_type, difference, created_at
        FROM regression_results_old;

        DROP TABLE regression_results_old;
    """)
    conn.commit()

    count = cur.execute("SELECT COUNT(*) FROM regression_results").fetchone()[0]
    print(f"Migrated regression_results. {count} existing rows preserved.")
    conn.close()


if __name__ == "__main__":
    migrate()