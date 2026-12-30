import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
from qc.qc_data import get_pending_cases, get_pending_count, get_review_stats, submit_review  # noqa: E402

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "qc.db"
    c = sqlite3.connect(path)
    c.executescript(SCHEMA_PATH.read_text())
    c.commit()
    c.close()
    return path


def conn(db):
    return sqlite3.connect(db)


def add_contact(c, stable_id, name="Test Person"):
    cur = c.execute(
        "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
        "VALUES (?, '+15551234567', 'e@e.com', ?, 'en')", (stable_id, name))
    return cur.lastrowid


def add_thread(c, contact_id, stable_id, convo="Hi, interested in a tour."):
    cur = c.execute(
        "INSERT INTO threads (stable_id, contact_id, assembled_conversation) "
        "VALUES (?, ?, ?)", (stable_id, contact_id, convo))
    return cur.lastrowid


def add_rule_version(c, version="v1"):
    existing = c.execute("SELECT id FROM rule_versions WHERE version = ?", (version,)).fetchone()
    if existing:
        return existing[0]
    cur = c.execute(
        "INSERT INTO rule_versions (version, description, rules_yaml) VALUES (?, 'd', 'y: 1')",
        (version,))
    return cur.lastrowid


def add_classification(c, thread_id, contact_id, rule_version_id, label="hot_lead",
                       is_valid=1, routed=0, confidence="high"):
    cur = c.execute(
        "INSERT INTO classifications (thread_id, contact_id, rule_version_id, model_name, "
        "prompt_version, raw_model_output, extracted_label, confidence, is_valid, "
        "routed_to_review) VALUES (?, ?, ?, 'm', 'p1', '{}', ?, ?, ?, ?)",
        (thread_id, contact_id, rule_version_id, label, confidence, is_valid, routed))
    return cur.lastrowid


def setup_case(c, label="hot_lead", is_valid=1, routed=0, stable_suffix="1"):
    cid = add_contact(c, "contact_%s" % stable_suffix)
    tid = add_thread(c, cid, "thread_%s" % stable_suffix)
    rv = add_rule_version(c)
    return add_classification(c, tid, cid, rv, label=label, is_valid=is_valid, routed=routed)


def test_valid_non_routed_classification_is_not_pending(db):
    c = conn(db)
    setup_case(c, is_valid=1, routed=0)
    c.commit()
    assert get_pending_cases(c) == []
    c.close()


def test_invalid_classification_is_pending(db):
    c = conn(db)
    setup_case(c, is_valid=0, routed=0)
    c.commit()
    cases = get_pending_cases(c)
    c.close()
    assert len(cases) == 1
    assert not cases[0].is_valid


def test_routed_classification_is_pending(db):
    c = conn(db)
    setup_case(c, is_valid=1, routed=1)
    c.commit()
    cases = get_pending_cases(c)
    c.close()
    assert len(cases) == 1
    assert cases[0].routed_to_review


def test_reviewed_case_is_no_longer_pending(db):
    c = conn(db)
    clid = setup_case(c, is_valid=0)
    c.commit()
    submit_review(c, clid, "reviewer_1", "not_interested")
    assert get_pending_cases(c) == []
    c.close()


def test_pending_count_matches_pending_cases(db):
    c = conn(db)
    setup_case(c, is_valid=0, stable_suffix="1")
    setup_case(c, routed=1, stable_suffix="2")
    setup_case(c, is_valid=1, routed=0, stable_suffix="3")
    c.commit()
    assert get_pending_count(c) == 2
    assert len(get_pending_cases(c)) == 2
    c.close()


def test_submit_review_sets_agreed_true_when_matching(db):
    c = conn(db)
    clid = setup_case(c, label="hot_lead", is_valid=0)
    c.commit()
    submit_review(c, clid, "reviewer_1", "hot_lead")
    row = c.execute("SELECT agreed_with_model FROM human_reviews WHERE classification_id = ?",
                    (clid,)).fetchone()
    c.close()
    assert row[0] == 1


def test_submit_review_sets_agreed_false_when_different(db):
    c = conn(db)
    clid = setup_case(c, label="hot_lead", is_valid=0)
    c.commit()
    submit_review(c, clid, "reviewer_1", "not_interested", disagreement_reason="misread intent")
    row = c.execute(
        "SELECT agreed_with_model, disagreement_reason FROM human_reviews WHERE classification_id = ?",
        (clid,)).fetchone()
    c.close()
    assert row[0] == 0
    assert row[1] == "misread intent"


def test_submit_review_on_nonexistent_classification_raises(db):
    c = conn(db)
    with pytest.raises(ValueError, match="does not exist"):
        submit_review(c, 9999, "reviewer_1", "hot_lead")
    c.close()


def test_double_review_is_rejected(db):
    c = conn(db)
    clid = setup_case(c, is_valid=0)
    c.commit()
    submit_review(c, clid, "reviewer_1", "hot_lead")
    with pytest.raises(ValueError, match="already been reviewed"):
        submit_review(c, clid, "reviewer_2", "nurture")
    c.close()


def test_review_stats_computed_correctly(db):
    c = conn(db)
    clid1 = setup_case(c, label="hot_lead", is_valid=0, stable_suffix="1")
    clid2 = setup_case(c, label="nurture", is_valid=0, stable_suffix="2")
    setup_case(c, is_valid=0, stable_suffix="3")
    c.commit()
    submit_review(c, clid1, "reviewer_1", "hot_lead")
    submit_review(c, clid2, "reviewer_1", "hot_lead")
    stats = get_review_stats(c)
    c.close()
    assert stats["total_reviewed"] == 2
    assert stats["agreed"] == 1
    assert stats["agreement_rate"] == 0.5
    assert stats["pending"] == 1
    assert stats["by_reviewer"] == {"reviewer_1": 2}


def test_review_stats_with_no_reviews_yet(db):
    c = conn(db)
    stats = get_review_stats(c)
    c.close()
    assert stats["total_reviewed"] == 0
    assert stats["agreement_rate"] is None


def test_pending_cases_ordered_oldest_first(db):
    c = conn(db)
    cid = add_contact(c, "c1")
    rv = add_rule_version(c)
    tid1 = add_thread(c, cid, "t1")
    cl1 = add_classification(c, tid1, cid, rv, is_valid=0)
    c.execute("UPDATE classifications SET classified_at = '2026-01-01 10:00:00' WHERE id = ?", (cl1,))
    tid2 = add_thread(c, cid, "t2")
    cl2 = add_classification(c, tid2, cid, rv, is_valid=0)
    c.execute("UPDATE classifications SET classified_at = '2026-01-01 09:00:00' WHERE id = ?", (cl2,))
    c.commit()
    cases = get_pending_cases(c)
    c.close()
    assert [case.classification_id for case in cases] == [cl2, cl1]


def test_pending_cases_respects_limit(db):
    c = conn(db)
    for i in range(5):
        setup_case(c, is_valid=0, stable_suffix=str(i))
    c.commit()
    cases = get_pending_cases(c, limit=2)
    c.close()
    assert len(cases) == 2