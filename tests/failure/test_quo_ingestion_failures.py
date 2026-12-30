import sqlite3

import pytest

from api_clients.quo_client import QuoClient, TransientApiError
from ingestion.ingest_from_quo import IngestionAborted, ingest, require_complete_ingestion
from monitoring.alerts import open_alerts


def query(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def count(db, table):
    return query(db, "SELECT COUNT(*) FROM %s" % table)[0][0]


def alerts(db):
    conn = sqlite3.connect(str(db))
    try:
        return open_alerts(conn, min_severity="info")
    finally:
        conn.close()


def statuses(db):
    return dict(query(db, "SELECT source, status FROM ingestion_log"))


# ------------------------------------------------------------ critical failures stop the run
def test_bad_credentials_stop_everything_and_alert(quo, target_db):
    with pytest.raises(IngestionAborted) as info:
        ingest(quo.client(api_key="wrong-key"), target_db)

    result = info.value.result
    assert result.aborted and not result.ok
    assert result.not_run == ["calls", "messages", "call-transcripts", "call-summaries", "call-voicemails"]
    assert statuses(target_db) == {"quo_contacts": "failed"}
    assert count(target_db, "contacts") == 0
    [alert] = alerts(target_db)
    assert alert["severity"] == "critical"
    assert alert["details"]["error_type"] == "AuthenticationError"


def test_schema_change_stops_the_run_but_keeps_what_was_already_complete(quo, target_db):
    quo.fault("schema_change", resource="messages", times=1)

    with pytest.raises(IngestionAborted) as info:
        ingest(quo.client(), target_db)

    assert statuses(target_db) == {"quo_contacts": "ok", "quo_calls": "ok", "quo_messages": "failed"}
    assert info.value.result.not_run == ["call-transcripts", "call-summaries", "call-voicemails"]
    assert count(target_db, "calls") == 40
    assert count(target_db, "messages") == 0
    assert any(a["severity"] == "critical" and a["details"]["error_type"] == "SchemaError" for a in alerts(target_db))
    with pytest.raises(Exception):
        require_complete_ingestion(target_db)


def test_a_source_that_is_down_stops_the_run(quo, target_db):
    client = quo.client(base_url="http://127.0.0.1:1", max_attempts=2)

    with pytest.raises(IngestionAborted):
        ingest(client, target_db)

    assert statuses(target_db) == {"quo_contacts": "failed"}
    assert alerts(target_db)[0]["details"]["error_type"] == "TransientApiError"
    assert alerts(target_db)[0]["details"]["api"]["retries"] == 1


def test_rate_limiting_that_never_clears_stops_the_run(quo, target_db):
    quo.fault("rate_limit", resource="calls", times=99, retry_after=1)

    with pytest.raises(IngestionAborted):
        ingest(quo.client(max_attempts=2), target_db)

    assert statuses(target_db) == {"quo_contacts": "ok", "quo_calls": "failed"}
    assert alerts(target_db)[0]["details"]["error_type"] == "RateLimitError"


def test_an_empty_response_stops_the_run(quo, target_db):
    quo.fault("empty_page", resource="contacts", times=1)

    with pytest.raises(IngestionAborted):
        ingest(quo.client(), target_db)

    assert alerts(target_db)[0]["details"]["error_type"] == "EmptyResponseError"
    assert count(target_db, "contacts") == 0


# ------------------------------------------------------------ a failure in the middle of a resource
class DiesAfterFirstPage(QuoClient):
    """A client whose connection drops after the first page of messages."""

    def iter_pages(self, resource, *args, **kwargs):
        pages = super().iter_pages(resource, *args, **kwargs)
        yield next(pages)
        if resource == "messages":
            raise TransientApiError("connection lost")
        for page in pages:
            yield page


def test_failure_mid_resource_keeps_finished_pages_and_a_rerun_resumes(quo, target_db):
    dying = DiesAfterFirstPage(quo.client().http, "test-quo-key", sleep=lambda s: None, jitter=0)

    with pytest.raises(IngestionAborted):
        ingest(dying, target_db, page_size=50)

    assert count(target_db, "messages") == 50  # the finished page is kept, complete and valid
    assert statuses(target_db)["quo_messages"] == "failed"

    result = ingest(quo.client(), target_db, page_size=50)
    assert result.ok
    assert count(target_db, "messages") == 200
    assert count(target_db, "calls") == 40  # nothing was duplicated by the rerun


def test_a_database_error_rolls_back_the_page_in_flight(quo, target_db):
    conn = sqlite3.connect(str(target_db))
    conn.execute("CREATE TRIGGER block_one BEFORE INSERT ON messages WHEN NEW.stable_id = 'msg_0150' "
                 "BEGIN SELECT RAISE(ABORT, 'simulated disk problem'); END")
    conn.commit()
    conn.close()

    with pytest.raises(IngestionAborted):
        ingest(quo.client(), target_db, page_size=100)

    # page 1 (msg_0000-0099) was committed. Page 2 failed at msg_0150 and none of it was kept.
    assert count(target_db, "messages") == 100
    assert query(target_db, "SELECT COUNT(*) FROM messages WHERE stable_id >= 'msg_0100'") == [(0,)]
    assert statuses(target_db)["quo_messages"] == "failed"
    assert any("simulated disk problem" in a["message"] for a in alerts(target_db))

    conn = sqlite3.connect(str(target_db))
    conn.execute("DROP TRIGGER block_one")
    conn.commit()
    conn.close()
    assert ingest(quo.client(), target_db).ok
    assert count(target_db, "messages") == 200


def test_the_failure_is_visible_to_the_team_not_only_in_the_log(quo, target_db):
    with pytest.raises(IngestionAborted):
        ingest(quo.client(api_key="wrong-key"), target_db)

    conn = sqlite3.connect(str(target_db))
    critical = open_alerts(conn, min_severity="critical")
    conn.close()
    assert len(critical) == 1
    assert "Ingestion stopped on contacts" in critical[0]["message"]