"""
Mock Quo API, used to test the Quo integration without a paid Quo account.

What is copied from the real Quo API (checked against Quo's public docs):
  - base path /v1, and the raw API key in the Authorization header (no "Bearer")
  - response envelope: {"data": [...], "totalItems": N, "nextPageToken": "..." or null}
  - paging with maxResults (max 100) and pageToken
  - directions are "incoming" / "outgoing"

What is NOT the same as the real Quo API:
  - the real API scopes message and call lists by phone number and participant. This mock
    exposes bulk lists so a full refresh can be tested. A live integration would need an
    adapter that walks conversations. The reliability layer (auth, retries, rate limits,
    paging, validation, count checks) carries over unchanged.
  - transcripts, summaries and voicemails are bulk lists here, per-call lookups in real Quo.

Faults can be injected on demand (rate limits, outages, timeouts, schema changes, partial pages,
duplicates and more), because a real API will not fail on command.

Run it:  uvicorn mock_services.mock_quo:create_default_app --factory --app-dir src --port 8001
"""
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse, Response

MAX_RESULTS_CAP = 100
DEFAULT_MAX_RESULTS = 10
DIRECTION_OUT = {"inbound": "incoming", "outbound": "outgoing"}

PRE_FAULTS = {"auth_failure", "rate_limit", "server_error", "timeout", "malformed_json"}
POST_FAULTS = {
    "partial_page", "duplicate_items", "schema_change", "empty_page",
    "truncate_pagination", "token_loop",
}


def _b(value):
    return bool(value)


# Each resource: the SELECT (must expose a "rid" column used for paging), the column used to
# look up a single record, how to shape a row into JSON, and how to read an id from a URL.
RESOURCES = {
    "contacts": {
        "select": "SELECT c.id AS rid, c.stable_id, c.phone_number, c.email, c.full_name, c.language "
                  "FROM contacts c",
        "rid": "c.id", "key": "c.stable_id", "count": "contacts",
        "shape": lambda r: {
            "id": r["stable_id"], "phoneNumber": r["phone_number"], "email": r["email"],
            "name": r["full_name"], "language": r["language"],
        },
    },
    "messages": {
        "select": "SELECT m.id AS rid, m.stable_id, c.stable_id AS contact_stable, m.direction, m.body, "
                  "m.language, m.is_noisy, m.received_at "
                  "FROM messages m JOIN contacts c ON c.id = m.contact_id",
        "rid": "m.id", "key": "m.stable_id", "count": "messages",
        "shape": lambda r: {
            "id": r["stable_id"], "contactId": r["contact_stable"],
            "direction": DIRECTION_OUT[r["direction"]], "text": r["body"], "language": r["language"],
            "isNoisy": _b(r["is_noisy"]), "createdAt": r["received_at"],
        },
    },
    "calls": {
        "select": "SELECT k.id AS rid, k.stable_id, c.stable_id AS contact_stable, k.direction, "
                  "k.duration_seconds, k.status, k.called_at "
                  "FROM calls k JOIN contacts c ON c.id = k.contact_id",
        "rid": "k.id", "key": "k.stable_id", "count": "calls",
        "shape": lambda r: {
            "id": r["stable_id"], "contactId": r["contact_stable"],
            "direction": DIRECTION_OUT[r["direction"]], "durationSeconds": r["duration_seconds"],
            "status": r["status"], "createdAt": r["called_at"],
        },
    },
    "call-transcripts": {
        "select": "SELECT t.id AS rid, k.stable_id AS call_stable, t.raw_text, t.is_noisy, t.language, "
                  "t.created_at FROM transcripts t JOIN calls k ON k.id = t.call_id",
        "rid": "t.id", "key": "t.id", "count": "transcripts", "id_prefix": "transcript_",
        "shape": lambda r: {
            "id": "transcript_%d" % r["rid"], "callId": r["call_stable"], "text": r["raw_text"],
            "isNoisy": _b(r["is_noisy"]), "language": r["language"], "createdAt": r["created_at"],
        },
    },
    "call-summaries": {
        "select": "SELECT s.id AS rid, k.stable_id AS call_stable, s.summary_text, s.generated_at "
                  "FROM call_summaries s JOIN calls k ON k.id = s.call_id",
        "rid": "s.id", "key": "s.id", "count": "call_summaries", "id_prefix": "summary_",
        "shape": lambda r: {
            "id": "summary_%d" % r["rid"], "callId": r["call_stable"], "text": r["summary_text"],
            "createdAt": r["generated_at"],
        },
    },
    "call-voicemails": {
        "select": "SELECT v.id AS rid, v.stable_id, c.stable_id AS contact_stable, k.stable_id AS call_stable, "
                  "v.transcript_text, v.duration_seconds, v.is_noisy, v.language, v.received_at "
                  "FROM voicemails v JOIN contacts c ON c.id = v.contact_id "
                  "LEFT JOIN calls k ON k.id = v.call_id",
        "rid": "v.id", "key": "v.stable_id", "count": "voicemails",
        "shape": lambda r: {
            "id": r["stable_id"], "contactId": r["contact_stable"], "callId": r["call_stable"],
            "text": r["transcript_text"], "durationSeconds": r["duration_seconds"],
            "isNoisy": _b(r["is_noisy"]), "language": r["language"], "createdAt": r["received_at"],
        },
    },
}


class FaultPlan:
    """Faults to inject into upcoming list requests. Thread-safe."""

    def __init__(self):
        self._faults: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def add(self, fault: str, resource: str = "*", times: int = 1, **params):
        if fault not in PRE_FAULTS | POST_FAULTS:
            raise ValueError("Unknown fault: %s" % fault)
        with self._lock:
            self._faults.append({"fault": fault, "resource": resource, "remaining": times, "params": params})

    def clear(self):
        with self._lock:
            self._faults = []

    def take(self, resource: str, kinds: set) -> Optional[Dict[str, Any]]:
        with self._lock:
            for f in self._faults:
                if f["remaining"] > 0 and f["fault"] in kinds and f["resource"] in ("*", resource):
                    f["remaining"] -= 1
                    return f
        return None


def _error(status: int, message: str, headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    return JSONResponse({"message": message, "status": status}, status_code=status, headers=headers)


def create_app(source_db: str, api_key: str = "mock-quo-key") -> FastAPI:
    source_path = Path(source_db).resolve()
    if not source_path.exists():
        raise FileNotFoundError("Source database not found: %s" % source_path)
    uri = source_path.as_uri() + "?mode=ro"  # read-only, the mock can never change the source

    app = FastAPI(title="Mock Quo API")
    app.state.faults = FaultPlan()
    app.state.api_key = api_key

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def unauthorized(request: Request) -> bool:
        return request.headers.get("authorization") != app.state.api_key

    @app.get("/v1/{resource}")
    def list_resource(resource: str, request: Request):
        if unauthorized(request):
            return _error(401, "Unauthorized")
        spec = RESOURCES.get(resource)
        if spec is None:
            return _error(404, "Not Found")

        pre = app.state.faults.take(resource, PRE_FAULTS)
        if pre:
            kind, params = pre["fault"], pre["params"]
            if kind == "auth_failure":
                return _error(401, "Unauthorized")
            if kind == "rate_limit":
                return _error(429, "Too Many Requests", {"Retry-After": str(params.get("retry_after", 1))})
            if kind == "server_error":
                return _error(503, "Service Unavailable")
            if kind == "malformed_json":
                return Response(content="{this is not json", media_type="application/json", status_code=200)
            if kind == "timeout":
                time.sleep(float(params.get("delay", 1.0)))

        raw_max = request.query_params.get("maxResults", str(DEFAULT_MAX_RESULTS))
        if not raw_max.isdigit() or not (1 <= int(raw_max) <= MAX_RESULTS_CAP):
            return _error(400, "maxResults must be between 1 and %d" % MAX_RESULTS_CAP)
        limit = int(raw_max)
        page_token = request.query_params.get("pageToken")
        if page_token is not None and not page_token.isdigit():
            return _error(400, "Invalid pageToken")

        conn = connect()
        try:
            rows = conn.execute(
                "%s WHERE %s > ? ORDER BY %s LIMIT ?" % (spec["select"], spec["rid"], spec["rid"]),
                (int(page_token or 0), limit + 1),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM %s" % spec["count"]).fetchone()[0]
        finally:
            conn.close()

        has_more = len(rows) > limit
        rows = rows[:limit]
        next_token = str(rows[-1]["rid"]) if (has_more and rows) else None
        data = [spec["shape"](r) for r in rows]

        post = app.state.faults.take(resource, POST_FAULTS)
        if post:
            kind, params = post["fault"], post["params"]
            if kind == "partial_page":
                data = data[:max(len(data) - int(params.get("drop", 1)), 1)]
            elif kind == "duplicate_items" and data:
                data = data + data[:1]
            elif kind == "schema_change":
                for old, new in params.get("rename", {"text": "body"}).items():
                    for item in data:
                        if old in item:
                            item[new] = item.pop(old)
            elif kind == "empty_page":
                data = []
            elif kind == "truncate_pagination":
                next_token = None
            elif kind == "token_loop":
                next_token = page_token or "0"

        return JSONResponse({"data": data, "totalItems": total, "nextPageToken": next_token})

    @app.get("/v1/{resource}/{item_id}")
    def get_record(resource: str, item_id: str, request: Request):
        if unauthorized(request):
            return _error(401, "Unauthorized")
        spec = RESOURCES.get(resource)
        if spec is None:
            return _error(404, "Not Found")

        key_value: Any = item_id
        prefix = spec.get("id_prefix")
        if prefix:
            digits = item_id[len(prefix):] if item_id.startswith(prefix) else ""
            if not digits.isdigit():
                return _error(404, "Not Found")
            key_value = int(digits)

        conn = connect()
        try:
            row = conn.execute("%s WHERE %s = ?" % (spec["select"], spec["key"]), (key_value,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return _error(404, "Not Found")
        return JSONResponse({"data": spec["shape"](row)})

    @app.post("/_admin/faults")
    def add_fault(body: Dict[str, Any] = Body(...)):
        body = dict(body)
        fault = body.pop("fault")
        app.state.faults.add(fault, resource=body.pop("resource", "*"), times=int(body.pop("times", 1)), **body)
        return {"ok": True}

    @app.delete("/_admin/faults")
    def clear_faults():
        app.state.faults.clear()
        return {"ok": True}

    return app


def create_default_app() -> FastAPI:
    root = Path(__file__).resolve().parents[2]
    return create_app(
        os.getenv("QUO_MOCK_SOURCE_DB", str(root / "data" / "pipeline.db")),
        os.getenv("QUO_API_KEY", "mock-quo-key"),
    )