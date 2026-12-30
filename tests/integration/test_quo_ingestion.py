import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from ingestion.ingest_from_quo import (
    DependencyError, IngestionAborted, RESOURCE_ORDER, format_summary, ingest, latest_ingestion_status,
    require_complete_ingestion,
)
from ingestion.verify_ingestion import compare_databases
from monitoring.alerts import open_alerts


def query(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def scalar(db, sql, params=()):
    return query(db, sql, params)[0][0]


def execute(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def by_resource(result):
    return {r.resource: r for r in result.resources}


# ------------------------------------------------------------ a clean run
def test_first_run_copies_everything_faithfully(quo, target_db):
    result = ingest(quo.client(), target_db)

    assert result.ok
    assert [r.resource for r in result.resources] == list(RESOURCE_ORDER)
    for row in compare_databases(str(quo.server.db_path), str(target_db)):
        assert row["counts_match"] and row["content_match"], row

    log = query(target_db, "SELECT source, expected_count, actual_count, status FROM ingestion_log ORDER BY id")
    assert len(log) == 6
    assert all(expected == actual and status == "ok" for _, expected, actual, status in log)


def test_second_run_adds_nothing_and_raises_no_alerts(quo, target_db):
    first = ingest(quo.client(), target_db)
    before = {t: scalar(target_db, "SELECT COUNT(*) FROM %s" % t)
              for t in ("contacts", "calls", "messages", "transcripts", "call_summaries", "voicemails")}

    second = ingest(quo.client(), target_db)

    assert second.ok
    for r in second.resources:
        assert (r.inserted, r.updated) == (0, 0), r
        assert r.already_present == by_resource(first)[r.resource].inserted
    after = {t: scalar(target_db, "SELECT COUNT(*) FROM %s" % t) for t in before}
    assert after == before
    assert scalar(target_db, "SELECT COUNT(*) FROM alerts") == 0


def test_a_changed_contact_is_updated_not_duplicated(start_quo, target_db):
    env = start_quo()
    ingest(env.client(), target_db)
    execute(env.server.db_path, "UPDATE contacts SET phone_number = '+15559999999' WHERE stable_id = 'contact_001'")

    result = ingest(env.client(), target_db)

    assert by_resource(result)["contacts"].updated == 1
    assert scalar(target_db, "SELECT phone_number FROM contacts WHERE stable_id = 'contact_001'") == "+15559999999"
    assert scalar(target_db, "SELECT COUNT(*) FROM contacts") == 25


def test_new_upstream_records_arrive_on_the_next_run(start_quo, target_db):
    env = start_quo()
    ingest(env.client(), target_db)
    execute(env.server.db_path,
            "INSERT INTO messages (stable_id, contact_id, direction, body, language, is_noisy, received_at) "
            "VALUES ('msg_new', 1, 'inbound', 'A brand new message', 'en', 0, '2026-08-01 09:00:00')")

    result = ingest(env.client(), target_db)

    messages = by_resource(result)["messages"]
    assert (messages.inserted, messages.already_present) == (1, 200)
    assert scalar(target_db, "SELECT body FROM messages WHERE stable_id = 'msg_new'") == "A brand new message"


# ------------------------------------------------------------ source counts and dependencies
def test_records_whose_contact_is_missing_are_orphans_and_not_stored(quo, target_db):
    result = ingest(quo.client(), target_db, resources=["messages"])  # contacts were never ingested

    messages = by_resource(result)["messages"]
    assert not result.ok
    assert messages.status == "partial"
    assert messages.orphans == 200
    assert messages.inserted == 0
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 0
    assert any(a["severity"] == "critical" and "INCOMPLETE" in a["message"]
               for a in open_alerts(sqlite3.connect(str(target_db))))
    with pytest.raises(DependencyError):
        require_complete_ingestion(target_db, resources=["messages"])


def test_dropped_records_are_reported_and_a_rerun_fills_the_gap(quo, target_db):
    quo.fault("partial_page", resource="messages", times=1, drop=5)

    first = ingest(quo.client(), target_db)

    messages = by_resource(first)["messages"]
    assert not first.ok
    assert (messages.expected, messages.received_unique, messages.status) == (200, 195, "partial")
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 195
    alerts = open_alerts(sqlite3.connect(str(target_db)))
    assert any(a["severity"] == "critical" and "messages is INCOMPLETE" in a["message"] for a in alerts)
    with pytest.raises(DependencyError):
        require_complete_ingestion(target_db)

    second = ingest(quo.client(), target_db)

    assert second.ok
    assert by_resource(second)["messages"].inserted == 5
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 200
    require_complete_ingestion(target_db)


def test_cut_short_paging_is_reported_and_a_rerun_fills_the_gap(quo, target_db):
    quo.fault("truncate_pagination", resource="messages", times=1)

    first = ingest(quo.client(), target_db, page_size=50)

    assert (by_resource(first)["messages"].received_unique, by_resource(first)["messages"].status) == (50, "partial")
    second = ingest(quo.client(), target_db, page_size=50)
    assert second.ok
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 200


def test_duplicates_from_quo_are_ignored_but_reported(quo, target_db):
    quo.fault("duplicate_items", resource="messages", times=1)

    result = ingest(quo.client(), target_db)

    messages = by_resource(result)["messages"]
    assert result.ok
    assert messages.duplicates_in_feed == 1
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 200
    assert any(a["severity"] == "warning" and "duplicate" in a["message"]
               for a in open_alerts(sqlite3.connect(str(target_db))))


def test_upstream_that_suddenly_reports_nothing_is_refused(quo, start_quo, target_db):
    ingest(quo.client(), target_db)
    empty = start_quo(empty=True)

    with pytest.raises(IngestionAborted) as info:
        ingest(empty.client(), target_db)

    assert "already holds" in str(info.value)
    assert scalar(target_db, "SELECT COUNT(*) FROM messages") == 200  # nothing was wiped or changed
    assert query(target_db, "SELECT status FROM ingestion_log ORDER BY id DESC LIMIT 1") == [("failed",)]


def test_upstream_with_fewer_records_than_stored_raises_a_warning(start_quo, target_db):
    env = start_quo()
    ingest(env.client(), target_db)
    execute(env.server.db_path, "DELETE FROM messages WHERE id > 195")

    result = ingest(env.client(), target_db)

    assert by_resource(result)["messages"].upstream_shrank is True
    assert any(a["severity"] == "warning" and "fewer messages" in a["message"]
               for a in open_alerts(sqlite3.connect(str(target_db))))


# ------------------------------------------------------------ monitoring and later steps
def test_retries_are_recorded_for_monitoring(quo, target_db):
    quo.fault("rate_limit", resource="calls", times=2, retry_after=1)

    ingest(quo.client(), target_db)

    notes = json.loads(scalar(target_db, "SELECT notes FROM ingestion_log WHERE source = 'quo_calls'"))
    assert notes["api"]["retries"] == 2
    assert notes["api"]["api_errors"] == {"RateLimitError": 2}


def test_dependency_check_states(quo, target_db):
    with pytest.raises(DependencyError) as never:
        require_complete_ingestion(target_db)
    assert "never ingested" in str(never.value)

    ingest(quo.client(), target_db)
    require_complete_ingestion(target_db)
    require_complete_ingestion(target_db, max_age_hours=24)
    assert set(latest_ingestion_status(sqlite3.connect(str(target_db)))) == {"quo_%s" % r for r in RESOURCE_ORDER}

    old = (datetime.utcnow() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    execute(target_db, "UPDATE ingestion_log SET ingested_at = ?", (old,))
    with pytest.raises(DependencyError) as stale:
        require_complete_ingestion(target_db, max_age_hours=24)
    assert "older than" in str(stale.value)
    require_complete_ingestion(target_db)  # without an age limit it still passes


def test_summary_lists_every_resource_and_the_outcome(quo, target_db):
    text = format_summary(ingest(quo.client(), target_db))
    for name in RESOURCE_ORDER:
        assert name in text
    assert "OK" in text