"""Load a few example conversations into the review queue, so a fresh deployment has cases to review.

Every contact here is invented. Run after init_db.py. Running it twice adds nothing.
"""
import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"

# name, inbound message, agent reply, model label, confidence, reasoning
EXAMPLES = [
    ("Example Contact A", "I might be interested later in the year, not sure yet.",
     "No problem, shall I check back in a few months?", "nurture", "low",
     "Interest is mentioned but no timeline is committed."),
    ("Example Contact B", "Can you call me tomorrow? I want to know the cost.",
     "Sure, we will call you tomorrow.", "hot_lead", "low",
     "Asks for a call and pricing, but the thread is very short."),
    ("Example Contact C", "Who is this? I never asked about anything.",
     "Sorry for the confusion.", "wrong_number", "low",
     "The contact does not recognise the enquiry. Could also be not interested."),
    ("Example Contact D", "We already went with someone else, thanks.",
     "Thanks for letting us know.", "not_interested", "low",
     "Clear decline, routed for a confidence check."),
]


def seed(db_path=DB_PATH):
    conn = sqlite3.connect(db_path)
    with conn:
        if conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]:
            return
        rule_id = conn.execute(
            "INSERT INTO rule_versions (version, rules_yaml) VALUES ('example', '')"
        ).lastrowid
        for i, (name, inbound, reply, label, confidence, reasoning) in enumerate(EXAMPLES, 1):
            contact_id = conn.execute(
                "INSERT INTO contacts (stable_id, full_name) VALUES (?, ?)", ("example-%d" % i, name)
            ).lastrowid
            conversation = json.dumps([
                {"type": "message", "direction": "inbound", "content": inbound},
                {"type": "message", "direction": "outbound", "content": reply},
            ])
            thread_id = conn.execute(
                "INSERT INTO threads (stable_id, contact_id, message_count, assembled_conversation) "
                "VALUES (?, ?, 2, ?)", ("example-thread-%d" % i, contact_id, conversation)
            ).lastrowid
            conn.execute(
                "INSERT INTO classifications (thread_id, contact_id, rule_version_id, model_name, "
                "raw_model_output, extracted_label, confidence, reasoning, routed_to_review) "
                "VALUES (?, ?, ?, 'example', ?, ?, ?, ?, 1)",
                (thread_id, contact_id, rule_id, json.dumps({"label": label}), label, confidence, reasoning),
            )
    conn.close()


if __name__ == "__main__":
    seed()
