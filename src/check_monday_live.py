import os
import sys
import json
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

import httpx
sys.path.insert(0, str(Path(__file__).resolve().parent))
from api_clients.monday_client import MondayClient

api_key = os.getenv("MONDAY_API_KEY")
board_id = os.getenv("MONDAY_BOARD_ID", "5031625278")

client = MondayClient(httpx.Client(), api_key, board_id)
schema = client.load_schema()
print("Board:", schema.board_name)

lead_col_id = schema.columns["Lead Status"]
pipe_col_id = schema.columns["Pipeline Stage"]
print("Lead Status labels:", schema.status_labels.get(lead_col_id))
print("Pipeline Stage labels:", schema.status_labels.get(pipe_col_id))

result = client.upsert_lead(
    contact_stable_id="test_contact_001",
    item_name="Test Lead",
    classification="Interested Buyer",
    lead_status="New",
    pipeline_stage="Inbound",
    phone_number="+15551234567",
)
print("Item id:", result.item_id)
print("Verified:", result.verified)
print("Skipped:", result.skipped)
print("Check your Monday.com board — one item should be visible.")