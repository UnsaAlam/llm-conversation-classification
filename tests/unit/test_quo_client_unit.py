import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from api_clients.quo_client import (  # noqa: E402
    ClientRequestError, MalformedResponseError, QuoClient, RateLimitError, SchemaError,
)


def make_client(handler, **kwargs):
    sleeps = []
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://quo.test")
    client = QuoClient(http, "key", sleep=sleeps.append, jitter=0, **kwargs)
    return client, sleeps


def message(**overrides):
    base = {"id": "m1", "contactId": "c1", "direction": "incoming", "text": "hi", "language": "en",
            "isNoisy": False, "createdAt": "2026-07-01 10:00:00"}
    base.update(overrides)
    return base


def envelope(items, total=None, token=None):
    return {"data": items, "totalItems": len(items) if total is None else total, "nextPageToken": token}


def read_first_page(client, resource="messages"):
    return next(client.iter_pages(resource))


def test_unknown_direction_value_is_a_schema_error():
    client, _ = make_client(lambda r: httpx.Response(200, json=envelope([message(direction="sideways")])))
    with pytest.raises(SchemaError) as info:
        read_first_page(client)
    assert "direction" in str(info.value)


def test_missing_total_in_response_is_a_schema_error():
    client, _ = make_client(lambda r: httpx.Response(200, json={"data": []}))
    with pytest.raises(SchemaError):
        read_first_page(client)


def test_extra_new_fields_are_tolerated():
    client, _ = make_client(lambda r: httpx.Response(200, json=envelope([message(brandNewField="x")])))
    assert read_first_page(client)[0].id == "m1"


def test_nullable_text_is_accepted():
    client, _ = make_client(lambda r: httpx.Response(200, json=envelope([message(text=None)])))
    assert read_first_page(client)[0].text is None


def test_response_that_is_not_an_object_is_retried_then_fails():
    client, sleeps = make_client(lambda r: httpx.Response(200, json=["not", "an", "object"]), max_attempts=3)
    with pytest.raises(MalformedResponseError):
        read_first_page(client)
    assert len(sleeps) == 2


def test_other_client_errors_are_permanent():
    client, sleeps = make_client(lambda r: httpx.Response(400, json={"message": "bad request"}))
    with pytest.raises(ClientRequestError):
        read_first_page(client)
    assert sleeps == []
    assert client.stats["requests"] == 1


def test_retry_after_is_capped_so_a_huge_value_cannot_stall_the_run():
    client, sleeps = make_client(
        lambda r: httpx.Response(429, headers={"Retry-After": "600"}), max_attempts=2, backoff_max=8.0)
    with pytest.raises(RateLimitError):
        read_first_page(client)
    assert sleeps == [8.0]


def test_rate_limit_without_retry_after_uses_backoff():
    client, sleeps = make_client(lambda r: httpx.Response(429), max_attempts=3)
    with pytest.raises(RateLimitError):
        read_first_page(client)
    assert sleeps == [0.5, 1.0]


def test_backoff_never_exceeds_the_maximum():
    client, sleeps = make_client(lambda r: httpx.Response(503), max_attempts=6, backoff_base=1.0, backoff_max=3.0)
    with pytest.raises(Exception):
        read_first_page(client)
    assert sleeps == [1.0, 2.0, 3.0, 3.0, 3.0]


def test_the_api_key_is_sent_as_the_raw_authorization_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=envelope([]))

    client, _ = make_client(handler)
    client.count("messages")
    assert seen["auth"] == "key"  # no "Bearer" prefix, matching Quo's documented format


def test_zero_attempts_is_rejected():
    with pytest.raises(ValueError):
        QuoClient(httpx.Client(), "key", max_attempts=0)