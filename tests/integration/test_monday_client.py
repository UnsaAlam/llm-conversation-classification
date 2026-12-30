import sqlite3

import pytest

from api_clients.monday_client import MondaySchemaError


def test_load_schema_reads_all_required_columns(monday):
    client = monday.client()
    schema = client.load_schema()
    assert schema.board_name == "Leads Pipeline"
    required = {"Lead Status", "Pipeline Stage", "Classification",
                "Last Classified", "Contact Stable ID", "Phone Number"}
    assert required.issubset(set(schema.columns))


def test_load_schema_reads_status_labels(monday):
    client = monday.client()
    schema = client.load_schema()
    lead_col_id = schema.columns["Lead Status"]
    labels = schema.status_labels[lead_col_id]
    assert set(labels) == {"New", "Nurture", "Hot Lead", "Not Interested", "Wrong Number"}


def test_missing_required_column_raises_schema_error(monday):
    monday.fault("schema_missing_column")
    client = monday.client()
    with pytest.raises(MondaySchemaError) as info:
        client.load_schema()
    assert "Contact Stable ID" in str(info.value)
    assert info.value.critical is True


def test_create_new_lead(monday, target_db):
    client = monday.client()
    conn = sqlite3.connect(str(target_db))
    result = client.upsert_lead(
        contact_stable_id="contact_001",
        item_name="Test Lead",
        classification="Interested Buyer",
        lead_status="New",
        pipeline_stage="Inbound",
        phone_number="+15551234567",
        classified_date="2026-07-01",
        db_conn=conn,
    )
    conn.close()
    assert not result.skipped
    assert result.verified
    assert result.item_id
    assert result.before == {}


def test_find_item_by_contact_id(monday):
    client = monday.client()
    client.upsert_lead("contact_002", "Lead 2", "Nurture", "Nurture", "Qualifying")
    record = client.find_item_by_contact_id("contact_002")
    assert record is not None
    assert record.contact_stable_id == "contact_002"
    assert record.lead_status == "Nurture"


def test_find_nonexistent_contact_returns_none(monday):
    client = monday.client()
    assert client.find_item_by_contact_id("contact_does_not_exist") is None


def test_second_upsert_with_same_values_is_skipped(monday, target_db):
    client = monday.client()
    conn = sqlite3.connect(str(target_db))
    first = client.upsert_lead("contact_003", "Lead 3", "Hot Lead", "Hot Lead", "Active",
                               db_conn=conn)
    second = client.upsert_lead("contact_003", "Lead 3", "Hot Lead", "Hot Lead", "Active",
                                db_conn=conn)
    conn.close()
    assert not first.skipped
    assert second.skipped
    assert client.stats["writes"] == 1
    assert client.stats["skipped"] == 1


def test_update_existing_lead_when_classification_changes(monday, target_db):
    client = monday.client()
    conn = sqlite3.connect(str(target_db))
    client.upsert_lead("contact_004", "Lead 4", "Interested Buyer", "New", "Inbound",
                       db_conn=conn)
    result = client.upsert_lead("contact_004", "Lead 4", "Not Interested", "Not Interested",
                                "Closed", db_conn=conn)
    conn.close()
    assert not result.skipped
    assert result.before["classification"] == "Interested Buyer"
    assert result.after["lead_status"] == "Not Interested"


def test_undo_log_records_before_and_after_state(monday, target_db):
    import json
    client = monday.client()
    conn = sqlite3.connect(str(target_db))
    client.upsert_lead("contact_005", "Lead 5", "Interested Buyer", "New", "Inbound",
                       db_conn=conn)
    client.upsert_lead("contact_005", "Lead 5", "Hot Lead", "Hot Lead", "Active",
                       db_conn=conn)
    rows = conn.execute(
        "SELECT operation, before_state, after_state, verified FROM monday_undo_log ORDER BY id"
    ).fetchall()
    conn.close()
    assert len(rows) == 2
    create_row, update_row = rows
    assert create_row[0] == "upsert"
    assert create_row[3] == 1
    before = json.loads(update_row[1])
    after = json.loads(update_row[2])
    assert before["classification"] == "Interested Buyer"
    assert after["classification"] == "Hot Lead"


def test_invalid_lead_status_label_raises_column_error(monday):
    from api_clients.monday_client import MondayColumnError
    client = monday.client()
    client.load_schema()
    with pytest.raises(MondayColumnError) as info:
        client.upsert_lead("contact_006", "Lead 6", "Interested", "NonExistentLabel", "Inbound")
    assert "NonExistentLabel" in str(info.value)


def test_get_item_by_id(monday):
    client = monday.client()
    result = client.upsert_lead("contact_007", "Lead 7", "Nurture", "Nurture", "Qualifying")
    record = client.get_item(result.item_id)
    assert record is not None
    assert record.item_id == result.item_id


def test_get_item_missing_returns_none(monday):
    client = monday.client()
    assert client.get_item("9999999") is None


def test_schema_is_cached_after_first_load(monday):
    client = monday.client()
    client.load_schema()
    before = client.stats["requests"]
    client.load_schema()
    assert client.stats["requests"] == before