"""
Mock Monday.com GraphQL API. Used to test the Monday.com client without a live account.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

BOARD_ID = "5031625278"
BOARD_NAME = "Leads Pipeline"
GROUP_ID = "topics"

COLUMNS = [
    {"id": "name", "title": "Name", "type": "name", "settings_str": "{}"},
    {"id": "lead_status", "title": "Lead Status", "type": "status",
     "settings_str": json.dumps({"labels": {"1": "New", "2": "Nurture", "3": "Hot Lead",
                                             "4": "Not Interested", "5": "Wrong Number"}})},
    {"id": "pipeline_stage", "title": "Pipeline Stage", "type": "status",
     "settings_str": json.dumps({"labels": {"1": "Inbound", "2": "Qualifying",
                                             "3": "Active", "4": "Closed"}})},
    {"id": "classification", "title": "Classification", "type": "text", "settings_str": "{}"},
    {"id": "last_classified", "title": "Last Classified", "type": "date", "settings_str": "{}"},
    {"id": "contact_stable_id", "title": "Contact Stable ID", "type": "text", "settings_str": "{}"},
    {"id": "phone_number", "title": "Phone Number", "type": "text", "settings_str": "{}"},
]

LEAD_STATUS_LABELS = {"1": "New", "2": "Nurture", "3": "Hot Lead", "4": "Not Interested", "5": "Wrong Number"}
PIPELINE_STAGE_LABELS = {"1": "Inbound", "2": "Qualifying", "3": "Active", "4": "Closed"}


class FaultPlan:
    def __init__(self):
        self._faults: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def add(self, fault: str, times: int = 1, **params):
        with self._lock:
            self._faults.append({"fault": fault, "remaining": times, "params": params})

    def clear(self):
        with self._lock:
            self._faults = []

    def take(self, kind: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for f in self._faults:
                if f["remaining"] > 0 and f["fault"] == kind:
                    f["remaining"] -= 1
                    return f
        return None

    def peek(self, kind: str) -> bool:
        with self._lock:
            return any(f["remaining"] > 0 and f["fault"] == kind for f in self._faults)


class ItemStore:
    def __init__(self):
        self._items: Dict[str, Dict[str, Any]] = {}
        self._next_id = 1000
        self._lock = threading.Lock()

    def reset(self):
        with self._lock:
            self._items = {}
            self._next_id = 1000

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._items.values())

    def get(self, item_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._items.get(str(item_id))

    def find_by_col(self, col_id: str, value: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for item in self._items.values():
                if item["columns"].get(col_id) == value:
                    return item
        return None

    def create(self, name: str, col_values: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            item_id = str(self._next_id)
            self._next_id += 1
            item = {"id": item_id, "name": name, "columns": {}}
            self._apply_col_values(item, col_values)
            self._items[item_id] = item
            return item

    def update(self, item_id: str, col_values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._items.get(str(item_id))
            if item is None:
                return None
            self._apply_col_values(item, col_values)
            return item

    @staticmethod
    def _apply_col_values(item: Dict[str, Any], col_values: Dict[str, Any]):
        for col_id, val in col_values.items():
            if isinstance(val, dict):
                if "index" in val:
                    item["columns"][col_id] = str(val["index"])
                elif "date" in val:
                    item["columns"][col_id] = val["date"]
                else:
                    item["columns"][col_id] = str(val)
            else:
                item["columns"][col_id] = str(val) if val is not None else ""


def _item_to_gql(item: Dict[str, Any], drift: bool = False) -> Dict[str, Any]:
    col_values = []
    for col in COLUMNS:
        cid = col["id"]
        if cid == "name":
            continue
        raw = item["columns"].get(cid, "")
        if cid == "lead_status":
            text = LEAD_STATUS_LABELS.get(raw, "") if not drift else "WrongValue"
        elif cid == "pipeline_stage":
            text = PIPELINE_STAGE_LABELS.get(raw, "")
        else:
            text = raw
        col_values.append({"id": cid, "text": text, "value": json.dumps(raw)})
    return {"id": item["id"], "name": item["name"], "column_values": col_values}


def create_app(api_key: str = "mock-monday-key") -> FastAPI:
    app = FastAPI(title="Mock Monday.com API")
    app.state.faults = FaultPlan()
    app.state.items = ItemStore()
    app.state.api_key = api_key

    @app.post("/v2")
    async def graphql(request: Request):
        faults = app.state.faults
        if faults.take("auth_failure"):
            return JSONResponse({"errors": [{"message": "Unauthenticated",
                                             "extensions": {"code": "Unauthenticated"}}]})
        if faults.take("server_error"):
            return Response(status_code=503)
        if faults.take("malformed_json"):
            return Response(content="{not valid json", media_type="application/json", status_code=200)
        if faults.take("timeout"):
            time.sleep(2.0)

        if request.headers.get("authorization") != app.state.api_key:
            return JSONResponse(status_code=403, content={"error": "Forbidden"})

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"errors": [{"message": "Invalid JSON body"}]})

        query: str = body.get("query", "")
        variables: Dict[str, Any] = body.get("variables") or {}
        items: ItemStore = app.state.items

        if "boards(" in query:
            cols = list(COLUMNS)
            if faults.peek("schema_missing_column"):
                faults.take("schema_missing_column")
                cols = [c for c in cols if c["title"] != "Contact Stable ID"]
            return JSONResponse({"data": {"boards": [{
                "id": BOARD_ID, "name": BOARD_NAME,
                "groups": [{"id": GROUP_ID, "title": "Main Group"}],
                "columns": cols,
            }]}})

        if "items_page_by_column_values" in query:
            col_id = (variables.get("col_id") or "contact_stable_id")
            val = variables.get("val", "")
            if faults.take("bad_column_id"):
                return JSONResponse({"errors": [{"message": "InvalidColumnIdError: col not found",
                                                 "extensions": {"code": "invalidColumnId"}}]})
            item = items.find_by_col(col_id, val)
            result = [_item_to_gql(item)] if item else []
            return JSONResponse({"data": {"items_page_by_column_values": {"items": result}}})

        if "items(ids" in query:
            ids = variables.get("ids", [])
            result = []
            drift = faults.take("write_verification_drift") is not None
            for iid in ids:
                item = items.get(str(iid))
                if item:
                    result.append(_item_to_gql(item, drift=drift))
            return JSONResponse({"data": {"items": result}})

        if "create_item" in query:
            name = variables.get("item_name", "Lead")
            try:
                col_values = json.loads(variables.get("col_values", "{}"))
            except (json.JSONDecodeError, TypeError):
                col_values = {}
            item = items.create(name, col_values)
            return JSONResponse({"data": {"create_item": {"id": item["id"]}}})

        if "change_multiple_column_values" in query:
            item_id = str(variables.get("item_id", ""))
            try:
                col_values = json.loads(variables.get("col_values", "{}"))
            except (json.JSONDecodeError, TypeError):
                col_values = {}
            item = items.update(item_id, col_values)
            if item is None:
                return JSONResponse({"errors": [{"message": "Item not found",
                                                 "extensions": {"code": "ResourceNotFound"}}]})
            return JSONResponse({"data": {"change_multiple_column_values": {"id": item_id}}})

        return JSONResponse({"errors": [{"message": "Unknown operation"}]})

    @app.post("/_admin/faults")
    async def add_fault(request: Request):
        body = await request.json()
        body = dict(body)
        fault = body.pop("fault")
        app.state.faults.add(fault, times=int(body.pop("times", 1)), **body)
        return {"ok": True}

    @app.delete("/_admin/faults")
    def clear_faults():
        app.state.faults.clear()
        return {"ok": True}

    @app.delete("/_admin/items")
    def clear_items():
        app.state.items.reset()
        return {"ok": True}

    return app