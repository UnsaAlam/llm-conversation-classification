import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from rules.create_rule_version import create_version  # noqa: E402

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"

V1_YAML = """version: "v1"
description: "Initial rules"
categories:
  hot_lead:
    description: "Urgent buying intent"
    signals: ["wants a tour"]
"""

V2_YAML = """version: "v2"
description: "Adds short-message handling"
categories:
  hot_lead:
    description: "Urgent buying intent"
    signals: ["wants a tour"]
  nurture:
    description: "Interested, not urgent"
    signals: ["short ambiguous message with no urgency defaults here"]
"""


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()
    conn.close()
    monkeypatch.setattr("rules.create_rule_version.DB_PATH", db_path)
    return db_path


def write_yaml(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_first_version_has_no_diff_requirement(db, tmp_path):
    path = write_yaml(tmp_path, "v1.yaml", V1_YAML)
    version_id = create_version("v1", path, "Initial ruleset")
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT change_summary, previous_version_id FROM rule_change_log WHERE rule_version_id = ?", (version_id,)).fetchone()
    conn.close()
    assert row[0] == "Initial ruleset"
    assert row[1] is None


def test_second_version_records_diff_against_first(db, tmp_path):
    path1 = write_yaml(tmp_path, "v1.yaml", V1_YAML)
    create_version("v1", path1, "Initial ruleset")

    path2 = write_yaml(tmp_path, "v2.yaml", V2_YAML)
    v2_id = create_version("v2", path2, "Added nurture handling for short ambiguous messages")

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT diff, previous_version_id FROM rule_change_log WHERE rule_version_id = ?", (v2_id,)
    ).fetchone()
    conn.close()
    assert "nurture" in row[0]
    assert row[1] is not None


def test_identical_rules_file_is_rejected(db, tmp_path):
    path1 = write_yaml(tmp_path, "v1.yaml", V1_YAML)
    create_version("v1", path1, "Initial ruleset")

    path_dup = write_yaml(tmp_path, "v1_again.yaml", V1_YAML)
    with pytest.raises(RuntimeError, match="identical"):
        create_version("v1b", path_dup, "No real change")


def test_missing_change_summary_is_rejected(db, tmp_path):
    path = write_yaml(tmp_path, "v1.yaml", V1_YAML)
    with pytest.raises(ValueError, match="change summary"):
        create_version("v1", path, "   ")


def test_duplicate_version_string_is_rejected(db, tmp_path):
    path1 = write_yaml(tmp_path, "v1.yaml", V1_YAML)
    create_version("v1", path1, "Initial ruleset")

    path2 = write_yaml(tmp_path, "v2.yaml", V2_YAML)
    with pytest.raises(RuntimeError, match="already exists"):
        create_version("v1", path2, "Trying to reuse v1")


def test_rules_file_without_categories_is_rejected(db, tmp_path):
    path = write_yaml(tmp_path, "bad.yaml", 'version: "v1"\ndescription: "no categories"\n')
    with pytest.raises(ValueError, match="categories"):
        create_version("v1", path, "Missing structure")