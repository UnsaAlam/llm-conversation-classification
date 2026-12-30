import sqlite3

import pytest

from api_clients.quo_client import FetchAudit, NotFoundError, RESOURCES

# resource -> the source table its total should match
SOURCE_TABLES = {
    "contacts": "contacts", "messages": "messages", "calls": "calls",
    "call-transcripts": "transcripts", "call-summaries": "call_summaries", "call-voicemails": "voicemails",
}


def read_all(client, resource, **kwargs):
    audit = FetchAudit(resource)
    records = []
    for page in client.iter_pages(resource, audit=audit, **kwargs):
        records.extend(page)
    return records, audit


@pytest.mark.parametrize("resource", RESOURCES)
def test_every_resource_is_read_completely(quo, resource):
    records, audit = read_all(quo.client(), resource)
    assert audit.complete
    assert audit.expected_total == quo.source_count(SOURCE_TABLES[resource])
    assert len(records) == audit.expected_total
    assert audit.duplicates == 0


def test_small_pages_still_give_every_record_once(quo):
    records, audit = read_all(quo.client(), "messages", max_results=7)
    assert audit.pages == 29  # 200 messages in pages of 7
    assert audit.complete
    assert len({r.id for r in records}) == 200


def test_page_size_is_capped_at_the_documented_maximum(quo):
    _, audit = read_all(quo.client(), "messages", max_results=5000)
    assert audit.pages == 2  # capped at 100 per page, 200 messages


def test_records_carry_the_source_values(quo):
    records, _ = read_all(quo.client(), "messages")
    first = records[0]
    conn = sqlite3.connect(quo.server.db_path)
    body, received_at, contact = conn.execute(
        "SELECT m.body, m.received_at, c.stable_id FROM messages m JOIN contacts c ON c.id = m.contact_id "
        "WHERE m.stable_id = ?", (first.id,)).fetchone()
    conn.close()
    assert (first.text, first.createdAt, first.contactId) == (body, received_at, contact)
    assert first.direction == "outgoing"  # message 0 is outbound in the source, Quo says outgoing


def test_single_record_lookup(quo):
    record = quo.client().get_record("calls", "call_001")
    assert record.id == "call_001"
    assert record.contactId == "contact_001"


def test_transcript_lookup_by_id(quo):
    records, _ = read_all(quo.client(), "call-transcripts")
    fetched = quo.client().get_record("call-transcripts", records[0].id)
    assert fetched.text == records[0].text


def test_missing_record_is_not_found_and_not_retried(quo):
    client = quo.client()
    with pytest.raises(NotFoundError):
        client.get_record("calls", "call_does_not_exist")
    assert client.stats["requests"] == 1
    assert client.stats["retries"] == 0


def test_count_needs_one_request(quo):
    client = quo.client()
    assert client.count("messages") == 200
    assert client.stats["requests"] == 1