import sqlite3
import yaml
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
RULES_PATH = Path(__file__).resolve().parent / "rules_v1.yaml"


def load_rule_version():
    with open(RULES_PATH, "r") as f:
        rules_yaml_text = f.read()
        parsed = yaml.safe_load(rules_yaml_text)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """INSERT OR IGNORE INTO rule_versions (version, description, rules_yaml)
           VALUES (?, ?, ?)""",
        (parsed["version"], parsed["description"], rules_yaml_text),
    )
    conn.commit()

    row = cur.execute("SELECT id FROM rule_versions WHERE version = ?", (parsed["version"],)).fetchone()
    print(f"Rule version '{parsed['version']}' loaded with id {row[0]}")
    conn.close()


if __name__ == "__main__":
    load_rule_version()