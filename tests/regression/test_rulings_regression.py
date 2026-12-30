import sqlite3
from pathlib import Path

import pytest

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"


@pytest.fixture
def conn():
    if not DB_PATH.exists():
        pytest.fail(f"Database not found at {DB_PATH}")
    c = sqlite3.connect(DB_PATH)
    yield c
    c.close()


def test_rulings_corpus_is_unique_and_versioned(conn):
    total = conn.execute("SELECT COUNT(*) FROM rulings").fetchone()[0]
    unique = conn.execute("SELECT COUNT(DISTINCT thread_id) FROM rulings").fetchone()[0]
    unversioned = conn.execute("SELECT COUNT(*) FROM rulings WHERE rule_version_id IS NULL").fetchone()[0]
    assert total > 0, "Rulings corpus is empty"
    assert total == unique, f"Duplicate rulings: {total} rows but {unique} unique threads"
    assert unversioned == 0, f"{unversioned} rulings are not tied to a rule version"


def test_baseline_exists(conn):
    row = conn.execute(
        "SELECT id FROM regression_runs WHERE is_baseline = 1 AND status = 'completed'"
    ).fetchone()
    assert row is not None, "No completed baseline. Run: python src/regression/run_regression.py --mode stored --set-baseline"


def test_latest_run_has_no_regressions(conn):
    run = conn.execute("""
        SELECT id, regressions, errors, status FROM regression_runs
        WHERE is_baseline = 0 ORDER BY id DESC LIMIT 1
    """).fetchone()
    assert run is not None, "No regression run found. Run: python src/regression/run_regression.py --mode live"
    run_id, regressions, errors, status = run
    assert status == "completed", f"Latest regression run #{run_id} did not complete (status={status})"

    details = conn.execute("""
        SELECT thread_stable_id, expected_label, baseline_label, actual_label
        FROM regression_results WHERE run_id = ? AND change_type IN ('regression', 'error')
    """, (run_id,)).fetchall()
    assert regressions == 0, f"Run #{run_id} has {regressions} regression(s): {details}"
    assert errors == 0, f"Run #{run_id} has {errors} error(s): {details}"


def test_holdout_never_used_in_regression(conn):
    leaked = conn.execute("""
        SELECT COUNT(*) FROM regression_results rr
        JOIN rulings r ON r.id = rr.ruling_id
        WHERE r.split = 'holdout'
    """).fetchone()[0]
    assert leaked == 0, f"{leaked} holdout rulings were used in regression runs. Holdout must stay untouched."


def test_classifications_are_fully_traceable(conn):
    untraced = conn.execute("""
        SELECT COUNT(*) FROM classifications
        WHERE rule_version_id IS NULL OR model_name IS NULL OR prompt_version IS NULL
    """).fetchone()[0]
    assert untraced == 0, f"{untraced} classifications are missing rule version, model, or prompt version"


def test_every_non_initial_rule_version_has_a_change_log_entry(conn):
    total_versions = conn.execute("SELECT COUNT(*) FROM rule_versions").fetchone()[0]
    logged_versions = conn.execute("SELECT COUNT(DISTINCT rule_version_id) FROM rule_change_log").fetchone()[0]
    assert total_versions == logged_versions, (
        f"{total_versions} rule versions exist but only {logged_versions} have a change log entry. "
        f"Every rule version must record what changed and why."
    )


def test_flagged_for_review_cases_are_not_scored_as_pass_or_fail(conn):
    run = conn.execute("""
        SELECT id FROM regression_runs WHERE is_baseline = 0 AND status = 'completed'
        ORDER BY id DESC LIMIT 1
    """).fetchone()
    if run is None:
        pytest.skip("No completed non-baseline run yet.")
    run_id = run[0]
    reviewed = conn.execute(
        "SELECT COUNT(*) FROM regression_results WHERE run_id = ? AND change_type = 'flagged_for_review'",
        (run_id,),
    ).fetchone()[0]
    regressions = conn.execute(
        "SELECT COUNT(*) FROM regression_results WHERE run_id = ? AND change_type = 'regression'",
        (run_id,),
    ).fetchone()[0]
    overlapping = conn.execute("""
        SELECT COUNT(*) FROM regression_results
        WHERE run_id = ? AND change_type = 'flagged_for_review' AND ruling_id IN (
            SELECT ruling_id FROM regression_results WHERE run_id = ? AND change_type = 'regression'
        )
    """, (run_id, run_id)).fetchone()[0]
    assert overlapping == 0, "A case cannot be both flagged_for_review and regression"