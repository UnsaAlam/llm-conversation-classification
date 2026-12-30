import argparse
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"


def explain(thread_stable_id):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT c.extracted_label, c.confidence, c.model_name, c.prompt_version,
               rv.version, rv.description, c.classified_at
        FROM classifications c
        JOIN threads t ON t.id = c.thread_id
        JOIN rule_versions rv ON rv.id = c.rule_version_id
        WHERE t.stable_id = ?
        ORDER BY c.classified_at DESC LIMIT 1
    """, (thread_stable_id,)).fetchone()

    if row is None:
        print(f"No classification found for thread '{thread_stable_id}'.")
        conn.close()
        return

    label, confidence, model, prompt_version, rule_version, rule_desc, when = row
    print(f"Thread: {thread_stable_id}")
    print(f"Classified as: {label} (confidence: {confidence})")
    print(f"Produced by: model={model}, prompt={prompt_version}, rule_version={rule_version}")
    print(f"Rule description: {rule_desc}")
    print(f"Classified at: {when}")

    log = conn.execute("""
        SELECT rcl.change_summary, prv.version
        FROM rule_change_log rcl
        JOIN rule_versions rv ON rv.id = rcl.rule_version_id
        LEFT JOIN rule_versions prv ON prv.id = rcl.previous_version_id
        WHERE rv.version = ?
    """, (rule_version,)).fetchone()

    if log:
        summary, prev = log
        print(f"\nWhat changed to create rule version '{rule_version}':")
        print(f"  Superseded: {prev or '(none, this was the first version)'}")
        print(f"  Reason: {summary}")

    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Show which rule version produced a classification, and why that rule version exists.")
    parser.add_argument("thread_stable_id")
    args = parser.parse_args()
    explain(args.thread_stable_id)