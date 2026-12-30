import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingestion.sample_templates import summarize_call, contains_label_leak  # noqa: E402

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"


def run():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    rows = cur.execute("""
        SELECT s.id, s.summary_text,
               (SELECT t.raw_text FROM transcripts t WHERE t.call_id = s.call_id ORDER BY t.id LIMIT 1)
        FROM call_summaries s
    """).fetchall()
    if not rows:
        raise RuntimeError("No call summaries found. Nothing to rewrite.")

    leaks_before = sum(1 for _, text, _ in rows if contains_label_leak(text))

    for summary_id, _, transcript in rows:
        cur.execute(
            "UPDATE call_summaries SET summary_text = ?, generated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (summarize_call(transcript), summary_id),
        )
    conn.commit()

    after = [r[0] for r in cur.execute("SELECT summary_text FROM call_summaries")]
    leaks_after = sum(1 for text in after if contains_label_leak(text))

    print(f"Summaries rewritten: {len(rows)}")
    print(f"Summaries naming a category before: {leaks_before}")
    print(f"Summaries naming a category after: {leaks_after}")
    print("Examples:")
    for text in after[:3]:
        print(f"  {text}")
    conn.close()

    if leaks_after:
        raise RuntimeError(f"{leaks_after} summaries still name a category. Rewrite failed.")


if __name__ == "__main__":
    run()