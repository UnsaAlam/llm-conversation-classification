import httpx
import pytest

from api_clients.quo_client import (
    AuthenticationError, EmptyResponseError, FetchAudit, MalformedResponseError, PaginationError,
    RateLimitError, SchemaError, TransientApiError,
)


def read_all(client, resource, **kwargs):
    audit = FetchAudit(resource)
    records = []
    for page in client.iter_pages(resource, audit=audit, **kwargs):
        records.extend(page)
    return records, audit


# ------------------------------------------------------------ authentication (permanent, critical)
def test_wrong_api_key_fails_at_once_without_retrying(quo):
    client = quo.client(api_key="wrong-key")
    with pytest.raises(AuthenticationError) as info:
        client.count("messages")
    assert info.value.critical is True
    assert client.stats["requests"] == 1
    assert client.stats["retries"] == 0
    assert quo.sleeps == []


def test_authentication_lost_mid_run_is_not_retried(quo):
    quo.fault("auth_failure", resource="messages", times=1)
    client = quo.client()
    with pytest.raises(AuthenticationError):
        client.count("messages")
    assert client.stats["retries"] == 0


# ------------------------------------------------------------ rate limits (retried, honours Retry-After)
def test_rate_limit_then_success_waits_as_told(quo):
    quo.fault("rate_limit", resource="messages", times=2, retry_after=1)
    client = quo.client()
    assert client.count("messages") == 200
    assert client.stats["retries"] == 2
    assert quo.sleeps == [1.0, 1.0]


def test_rate_limit_that_never_clears_gives_up(quo):
    quo.fault("rate_limit", resource="messages", times=99, retry_after=1)
    client = quo.client(max_attempts=3)
    with pytest.raises(RateLimitError):
        client.count("messages")
    assert client.stats["requests"] == 3
    assert client.stats["retries"] == 2
    assert client.stats["failures"] == 1


# ------------------------------------------------------------ outages and timeouts (retried with backoff)
def test_server_error_then_success_backs_off(quo):
    quo.fault("server_error", resource="calls", times=2)
    client = quo.client()
    assert client.count("calls") == 40
    assert quo.sleeps == [0.5, 1.0]


def test_server_error_that_never_clears_gives_up(quo):
    quo.fault("server_error", resource="calls", times=99)
    client = quo.client(max_attempts=3)
    with pytest.raises(TransientApiError):
        client.count("calls")
    assert client.stats["failures"] == 1


def test_timeout_is_retried_and_recovers(quo):
    quo.fault("timeout", resource="contacts", times=1, delay=1.0)
    client = quo.client(timeout=httpx.Timeout(0.3))
    assert client.count("contacts") == 25
    assert client.stats["retries"] == 1
    assert client.stats["errors"] == {"TransientApiError": 1}


def test_server_that_is_down_fails_loudly_after_retries(quo):
    client = quo.client(base_url="http://127.0.0.1:1", max_attempts=2)
    with pytest.raises(TransientApiError):
        client.count("messages")
    assert client.stats["requests"] == 2
    assert client.stats["failures"] == 1


def test_invalid_json_is_retried_and_recovers(quo):
    quo.fault("malformed_json", resource="messages", times=1)
    client = quo.client()
    assert client.count("messages") == 200
    assert client.stats["errors"] == {"MalformedResponseError": 1}


# ------------------------------------------------------------ schema changes (permanent, critical)
def test_renamed_field_is_caught_and_not_retried(quo):
    quo.fault("schema_change", resource="messages", times=1)  # "text" becomes "body"
    client = quo.client()
    with pytest.raises(SchemaError) as info:
        read_all(client, "messages")
    assert "text" in str(info.value)
    assert info.value.critical is True
    assert client.stats["retries"] == 0


# ------------------------------------------------------------ empty and partial responses
def test_empty_page_when_more_pages_exist_is_rejected(quo):
    quo.fault("empty_page", resource="messages", times=1)
    with pytest.raises(EmptyResponseError):
        read_all(quo.client(), "messages", max_results=7)


def test_empty_first_page_when_records_exist_is_rejected(quo):
    quo.fault("empty_page", resource="contacts", times=1)
    with pytest.raises(EmptyResponseError):
        read_all(quo.client(), "contacts")


def test_dropped_records_are_visible_in_the_audit(quo):
    quo.fault("partial_page", resource="messages", times=1, drop=5)
    _, audit = read_all(quo.client(), "messages", max_results=50)
    assert audit.expected_total == 200
    assert audit.received_unique == 195
    assert audit.complete is False


def test_cut_short_pagination_is_visible_in_the_audit(quo):
    quo.fault("truncate_pagination", resource="messages", times=1)
    _, audit = read_all(quo.client(), "messages", max_results=7)
    assert audit.received_unique == 7
    assert audit.complete is False


# ------------------------------------------------------------ duplicates and loops
def test_duplicate_records_are_counted_and_do_not_break_completeness(quo):
    quo.fault("duplicate_items", resource="messages", times=1)
    records, audit = read_all(quo.client(), "messages")
    assert audit.duplicates == 1
    assert audit.delivered == 201
    assert audit.received_unique == 200
    assert audit.complete is True


def test_repeating_page_token_stops_instead_of_looping_forever(quo):
    quo.fault("token_loop", resource="messages", times=99)
    with pytest.raises(PaginationError):
        read_all(quo.client(), "messages", max_results=7)