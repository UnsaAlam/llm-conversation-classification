import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from ingestion.scale_sample_data import scale_up  # noqa: E402
from ingestion.sample_templates import (  # noqa: E402
    CATEGORIES, OUTBOUND_TEMPLATES, SMS_ONLY, TEMPLATES, contains_label_leak, templates_for,
)

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"
ANCHOR = datetime(2026, 9, 1, 12, 0, 0)
SMALL_TARGETS = {"messages": 3000, "calls": 400, "transcripts": 50, "summaries": 200}


def make_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()
    conn.close()


def query(db, sql):
    conn = sqlite3.connect(db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    return rows


def count(db, sql):
    return query(db, sql)[0][0]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "scale.db"
    make_db(path)
    scale_up(db_path=path, num_contacts=300, targets=SMALL_TARGETS, seed=11, anchor=ANCHOR, verbose=False)
    return path


def test_totals_hit_targets_exactly(db):
    assert count(db, "SELECT COUNT(*) FROM contacts") == 300
    assert count(db, "SELECT COUNT(*) FROM messages") == 3000
    assert count(db, "SELECT COUNT(*) FROM calls") == 400
    assert count(db, "SELECT COUNT(*) FROM transcripts") == 50
    assert count(db, "SELECT COUNT(*) FROM call_summaries") == 200


def test_every_contact_has_an_inbound_message(db):
    missing = count(db, """
        SELECT COUNT(*) FROM contacts c
        WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.contact_id = c.id AND m.direction = 'inbound')
    """)
    assert missing == 0


def test_outbound_messages_exist(db):
    assert count(db, "SELECT COUNT(*) FROM messages WHERE direction = 'outbound'") > 0


def test_spanish_covers_all_four_categories(db):
    bodies = {r[0] for r in query(db, "SELECT body FROM messages")}
    for category in CATEGORIES:
        assert bodies & set(templates_for("es", category)), f"No Spanish {category} messages generated"


def test_no_summary_names_a_category(db):
    for (text,) in query(db, "SELECT summary_text FROM call_summaries"):
        assert not contains_label_leak(text), text


def test_transcripts_only_on_answered_calls_and_voicemails_only_on_missed(db):
    assert count(db, """
        SELECT COUNT(*) FROM transcripts t JOIN calls c ON c.id = t.call_id WHERE c.status != 'completed'
    """) == 0
    assert count(db, """
        SELECT COUNT(*) FROM voicemails v JOIN calls c ON c.id = v.call_id WHERE c.status != 'no_answer'
    """) == 0


def test_noisy_flag_matches_real_noise(db):
    clean = {text for lang in TEMPLATES.values() for pool in lang.values() for text, _ in pool}
    clean |= {t for lang in SMS_ONLY.values() for pool in lang.values() for t in pool}
    clean |= set(OUTBOUND_TEMPLATES)
    noisy = [r[0] for r in query(db, "SELECT body FROM messages WHERE is_noisy = 1")]
    assert noisy, "No noisy messages generated"
    assert not any(body in clean for body in noisy), "A message is flagged noisy but its text is clean"


def test_refuses_to_add_the_same_batch_twice(db):
    with pytest.raises(RuntimeError):
        scale_up(db_path=db, num_contacts=300, targets=SMALL_TARGETS, seed=11, anchor=ANCHOR, verbose=False)
    assert count(db, "SELECT COUNT(*) FROM messages") == 3000


def test_same_seed_gives_identical_data(tmp_path):
    targets = {"messages": 800, "calls": 120, "transcripts": 10, "summaries": 50}
    paths = [tmp_path / "a.db", tmp_path / "b.db"]
    for p in paths:
        make_db(p)
        scale_up(db_path=p, num_contacts=100, targets=targets, seed=5, anchor=ANCHOR, verbose=False)
    sql = "SELECT stable_id, direction, body, received_at FROM messages ORDER BY stable_id"
    assert query(paths[0], sql) == query(paths[1], sql)