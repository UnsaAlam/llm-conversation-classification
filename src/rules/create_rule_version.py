import argparse
import difflib
import sqlite3
from pathlib import Path

import yaml

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
RULES_DIR = Path(__file__).resolve().parent


def get_latest_version(cur):
    row = cur.execute(
        "SELECT id, version, rules_yaml FROM rule_versions ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row


def create_version(version, yaml_path, change_summary):
    yaml_path = Path(yaml_path)
    if not yaml_path.exists():
        raise FileNotFoundError(f"Rules file not found: {yaml_path}")

    new_text = yaml_path.read_text()
    parsed = yaml.safe_load(new_text)
    if not parsed or "categories" not in parsed:
        raise ValueError("Rules file must define at least a 'categories' section.")

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    existing = cur.execute("SELECT id FROM rule_versions WHERE version = ?", (version,)).fetchone()
    if existing:
        conn.close()
        raise RuntimeError(f"Rule version '{version}' already exists. Use a new version string.")

    latest = get_latest_version(cur)

    if latest is None:
        diff_text = "Initial rule version. No prior version to compare against."
        previous_id = None
    else:
        prev_id, prev_version, prev_text = latest
        if prev_text.strip() == new_text.strip():
            conn.close()
            raise RuntimeError(
                f"New rules file is identical to version '{prev_version}'. "
                f"Nothing changed, refusing to create an empty version."
            )
        diff_lines = list(difflib.unified_diff(
            prev_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"rules_{prev_version}.yaml",
            tofile=f"rules_{version}.yaml",
        ))
        diff_text = "".join(diff_lines)
        previous_id = prev_id

    if not change_summary or not change_summary.strip():
        conn.close()
        raise ValueError("A change summary is required. State what changed and why.")

    cur.execute(
        "INSERT INTO rule_versions (version, description, rules_yaml) VALUES (?, ?, ?)",
        (version, parsed.get("description", ""), new_text),
    )
    new_id = cur.lastrowid

    cur.execute(
        """INSERT INTO rule_change_log (rule_version_id, previous_version_id, change_summary, diff)
           VALUES (?, ?, ?, ?)""",
        (new_id, previous_id, change_summary.strip(), diff_text),
    )
    conn.commit()

    print(f"Created rule version '{version}' (id {new_id}).")
    if previous_id:
        print(f"Superseded version id {previous_id}.")
    print(f"Change summary: {change_summary.strip()}")
    print()
    print("Diff:")
    print(diff_text)

    conn.close()
    return new_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Register a new rule version with a required change log entry.")
    parser.add_argument("--version", required=True, help="New version string, e.g. v2")
    parser.add_argument("--file", required=True, help="Path to the new rules YAML file")
    parser.add_argument("--summary", required=True, help="What changed and why")
    args = parser.parse_args()
    create_version(args.version, args.file, args.summary)