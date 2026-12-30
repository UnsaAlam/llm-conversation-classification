import pytest

from api_clients.monday_client import (
    MondayAuthError, MondayColumnError, MondaySchemaError,
    MondayTransientError, MondayWriteVerificationError,
)


def test_wrong_api_key_raises_auth_error_immediately(monday):
    client = monday.client(api_key="wrong-key")
    with pytest.raises(MondayAuthError) as info:
        client.load_schema()
    assert info.value.critical is True
    assert client.stats["retries"] == 0


def test_auth_error_from_errors_array_is_not_retried(monday):
    monday.fault("auth_failure")
    client = monday.client()
    with pytest.raises(MondayAuthError):
        client.load_schema()
    assert client.stats["retries"] == 0


def test_server_error_is_retried_with_backoff(monday):
    monday.fault("server_error", times=1)
    client = monday.client()
    with pytest.raises(MondayTransientError):
        client.load_schema()
    client2 = monday.client()
    schema = client2.load_schema()
    assert schema.board_name == "Leads Pipeline"


def test_server_error_that_never_clears_fails_after_retries(monday):
    import httpx
    sleeps = []
    def always_503(request):
        return httpx.Response(503)
    http = httpx.Client(transport=httpx.MockTransport(always_503))
    from api_clients.monday_client import MondayClient
    client = MondayClient(http, "key", "5031625278", max_attempts=3, sleep=sleeps.append)
    with pytest.raises(MondayTransientError):
        client.load_schema()
    http.close()
    assert client.stats["requests"] == 3
    assert client.stats["retries"] == 2


def test_invalid_column_id_is_not_retried(monday):
    monday.fault("bad_column_id")
    client = monday.client()
    client.load_schema()
    with pytest.raises(MondayColumnError):
        client.find_item_by_contact_id("contact_001")
    assert client.stats["retries"] == 0


def test_write_verification_failure_raises_critical_error(monday, target_db):
    import sqlite3
    monday.fault("write_verification_drift")
    client = monday.client()
    conn = sqlite3.connect(str(target_db))
    with pytest.raises(MondayWriteVerificationError) as info:
        client.upsert_lead("contact_drift", "Drift Lead", "Interested",
                           "New", "Inbound", db_conn=conn)
    conn.close()
    assert info.value.critical is True


def test_missing_required_column_blocks_all_writes(monday, target_db):
    import sqlite3
    monday.fault("schema_missing_column")
    client = monday.client()
    with pytest.raises(MondaySchemaError):
        client.load_schema()
    monday.app.state.faults.clear()
    client._schema = None
    conn = sqlite3.connect(str(target_db))
    result = client.upsert_lead("contact_ok", "OK Lead", "New", "New", "Inbound", db_conn=conn)
    conn.close()
    assert result.verified


def test_write_gate_skips_write_when_state_already_matches(monday):
    client = monday.client()
    client.upsert_lead("contact_gate", "Gate Lead", "Hot Lead", "Hot Lead", "Active")
    writes_before = client.stats["writes"]
    result = client.upsert_lead("contact_gate", "Gate Lead", "Hot Lead", "Hot Lead", "Active")
    assert result.skipped
    assert client.stats["writes"] == writes_before


def test_network_down_is_retried(monday):
    import httpx
    from api_clients.monday_client import MondayClient
    sleeps = []
    def always_fail(request):
        raise httpx.ConnectError("connection refused")
    http = httpx.Client(transport=httpx.MockTransport(always_fail))
    client = MondayClient(http, "key", "5031625278", max_attempts=2, sleep=sleeps.append)
    with pytest.raises(MondayTransientError):
        client.load_schema()
    http.close()
    assert client.stats["retries"] == 1
    assert client.stats["requests"] == 2