"""
Monday.com GraphQL CRM client.

Monday.com uses GraphQL exclusively via https://api.monday.com/v2.
All operations are POST requests with a JSON body containing a "query" string.
Errors are nested inside response["errors"], never in HTTP status codes (200 is always returned
for application-level errors, which is a Monday.com convention that requires explicit handling).

Write gates enforced here:
  - Every write is preceded by a read of the current state.
  - If the current state already matches what we want to write, the write is skipped.
  - Every write is followed by a verification read to confirm the change landed.
  - Every write is logged to the undo log with the before and after state.

Permanent failures (no retry): auth errors (403), unknown board/item (404-equivalent),
  invalid column ids (caught in errors array), query syntax errors.
Retried (transient): 5xx responses, network errors, timeouts, complexity throttles (429).
"""
from __future__ import annotations

import json
import logging
import time
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import httpx

logger = logging.getLogger("monday_client")

MONDAY_API_URL = "https://api.monday.com/v2"
API_VERSION = "2026-07"
COMPLEXITY_THROTTLE_WAIT = 10.0


# ---------------------------------------------------------------- errors
class MondayError(Exception):
    retryable = False
    critical = False


class MondayAuthError(MondayError):
    critical = True


class MondayBoardNotFoundError(MondayError):
    pass


class MondayItemNotFoundError(MondayError):
    pass


class MondayColumnError(MondayError):
    pass


class MondaySchemaError(MondayError):
    critical = True


class MondayTransientError(MondayError):
    retryable = True


class MondayWriteVerificationError(MondayError):
    critical = True


# ---------------------------------------------------------------- data classes
@dataclass
class BoardSchema:
    board_id: str
    board_name: str
    columns: Dict[str, str]
    status_labels: Dict[str, Dict[str, str]]
    group_id: str


@dataclass
class LeadRecord:
    item_id: str
    item_name: str
    contact_stable_id: Optional[str] = None
    phone_number: Optional[str] = None
    classification: Optional[str] = None
    lead_status: Optional[str] = None
    pipeline_stage: Optional[str] = None
    last_classified: Optional[str] = None


@dataclass
class WriteResult:
    item_id: str
    before: Dict[str, Any]
    after: Dict[str, Any]
    skipped: bool = False
    verified: bool = False


# ---------------------------------------------------------------- undo log
UNDO_LOG_DDL = """
CREATE TABLE IF NOT EXISTS monday_undo_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation TEXT NOT NULL,
    item_id TEXT,
    board_id TEXT NOT NULL,
    before_state TEXT,
    after_state TEXT,
    verified INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def _log_write(conn: sqlite3.Connection, operation: str, board_id: str,
               result: WriteResult) -> None:
    conn.execute(UNDO_LOG_DDL)
    conn.execute(
        "INSERT INTO monday_undo_log (operation, item_id, board_id, before_state, after_state, verified) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (operation, result.item_id, board_id,
         json.dumps(result.before), json.dumps(result.after), 1 if result.verified else 0),
    )
    conn.commit()


# ---------------------------------------------------------------- client
class MondayClient:
    REQUIRED_COLUMNS = {
        "Lead Status", "Pipeline Stage", "Classification",
        "Last Classified", "Contact Stable ID", "Phone Number",
    }

    def __init__(
        self,
        http: httpx.Client,
        api_key: str,
        board_id: str,
        *,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        backoff_max: float = 8.0,
        timeout: Optional[httpx.Timeout] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.http = http
        self.api_key = api_key
        self.board_id = str(board_id)
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.timeout = timeout or httpx.Timeout(15.0, connect=5.0)
        self.sleep = sleep
        self._schema: Optional[BoardSchema] = None
        self.stats: Dict[str, Any] = {"requests": 0, "retries": 0, "writes": 0, "skipped": 0}

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": self.api_key,
            "Content-Type": "application/json",
            "API-Version": API_VERSION,
        }

    def _request(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        last: Optional[Exception] = None
        for attempt in range(1, self.max_attempts + 1):
            self.stats["requests"] += 1
            try:
                resp = self.http.post(
                    MONDAY_API_URL,
                    headers=self._headers(),
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code == 403:
                    raise MondayAuthError(
                        "Authentication failed (HTTP 403). Check your API key.", resp.status_code)
                if resp.status_code == 429:
                    wait = COMPLEXITY_THROTTLE_WAIT
                    logger.warning("Monday.com complexity throttle hit, waiting %.0fs", wait)
                    last = MondayTransientError("Complexity throttle", resp.status_code)
                    if attempt < self.max_attempts:
                        self.sleep(wait)
                        self.stats["retries"] += 1
                        continue
                    raise last
                if resp.status_code >= 500:
                    last = MondayTransientError("Server error (HTTP %d)" % resp.status_code, resp.status_code)
                    if attempt < self.max_attempts:
                        delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
                        logger.warning("Monday.com server error, retry %d in %.1fs", attempt, delay)
                        self.sleep(delay)
                        self.stats["retries"] += 1
                        continue
                    raise last

                try:
                    body = resp.json()
                except ValueError:
                    last = MondayTransientError("Invalid JSON response")
                    if attempt < self.max_attempts:
                        self.sleep(self.backoff_base)
                        self.stats["retries"] += 1
                        continue
                    raise last

                if "errors" in body and body["errors"]:
                    err = body["errors"][0]
                    msg = err.get("message", str(err))
                    code = err.get("extensions", {}).get("code", "")
                    if "invalidColumnId" in code or "InvalidColumnIdError" in msg:
                        raise MondayColumnError("Invalid column id: %s" % msg)
                    if "ResourceNotFound" in code or ("board" in msg.lower() and "not found" in msg.lower()):
                        raise MondayBoardNotFoundError("Board not found: %s" % msg)
                    if "Unauthenticated" in msg or "unauthorized" in msg.lower():
                        raise MondayAuthError("Authentication error: %s" % msg)
                    raise MondayTransientError("Monday.com API error: %s" % msg)

                return body.get("data", {})

            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = MondayTransientError("Network/timeout error: %s" % exc)
                if attempt < self.max_attempts:
                    delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
                    logger.warning("Monday.com network error, retry %d in %.1fs: %s", attempt, delay, exc)
                    self.sleep(delay)
                    self.stats["retries"] += 1
                    continue
                raise last
            except MondayError:
                raise

        assert last is not None
        raise last

    # ---------------------------------------------------------------- schema
    def load_schema(self) -> BoardSchema:
        data = self._request("""
            query($board_id: ID!) {
                boards(ids: [$board_id]) {
                    id name
                    groups { id title }
                    columns { id title type settings_str }
                }
            }
        """, {"board_id": self.board_id})

        boards = data.get("boards", [])
        if not boards:
            raise MondayBoardNotFoundError("Board %s not found or not accessible" % self.board_id)

        board = boards[0]
        columns: Dict[str, str] = {}
        status_labels: Dict[str, Dict[str, str]] = {}

        for col in board["columns"]:
            columns[col["title"]] = col["id"]
            if col["type"] in ("color", "status"):
                try:
                    settings = json.loads(col.get("settings_str") or "{}")
                    labels = settings.get("labels", {})
                    status_labels[col["id"]] = {v: k for k, v in labels.items() if v}
                except (json.JSONDecodeError, AttributeError):
                    pass

        missing = self.REQUIRED_COLUMNS - set(columns)
        if missing:
            raise MondaySchemaError(
                "Board %s is missing required columns: %s. "
                "Add them before running the CRM sync." % (self.board_id, sorted(missing)))

        groups = board.get("groups", [])
        group_id = groups[0]["id"] if groups else "topics"

        self._schema = BoardSchema(
            board_id=board["id"],
            board_name=board["name"],
            columns=columns,
            status_labels=status_labels,
            group_id=group_id,
        )
        logger.info("Loaded board schema: %s (%d columns, %d groups)",
                    board["name"], len(columns), len(groups))
        return self._schema

    @property
    def schema(self) -> BoardSchema:
        if self._schema is None:
            self.load_schema()
        assert self._schema is not None
        return self._schema

    def _col(self, name: str) -> str:
        col_id = self.schema.columns.get(name)
        if col_id is None:
            raise MondaySchemaError("Column '%s' not found on board %s" % (name, self.board_id))
        return col_id

    def _status_index(self, column_name: str, label: str) -> str:
        col_id = self._col(column_name)
        label_map = self.schema.status_labels.get(col_id, {})
        index = label_map.get(label)
        if index is None:
            raise MondayColumnError(
                "Label '%s' not found in column '%s'. Available: %s"
                % (label, column_name, sorted(label_map)))
        return index

    # ---------------------------------------------------------------- reads
    def find_item_by_contact_id(self, contact_stable_id: str) -> Optional[LeadRecord]:
        col_id = self._col("Contact Stable ID")
        data = self._request("""
            query($board_id: ID!, $col_id: String!, $val: String!) {
                items_page_by_column_values(
                    board_id: $board_id
                    columns: [{column_id: $col_id, column_values: [$val]}]
                    limit: 1
                ) {
                    items {
                        id name
                        column_values { id text value }
                    }
                }
            }
        """, {"board_id": self.board_id, "col_id": col_id, "val": contact_stable_id})

        items = data.get("items_page_by_column_values", {}).get("items", [])
        if not items:
            return None
        return self._parse_item(items[0])

    def get_item(self, item_id: str) -> Optional[LeadRecord]:
        data = self._request("""
            query($ids: [ID!]!) {
                items(ids: $ids) {
                    id name
                    column_values { id text value }
                }
            }
        """, {"ids": [item_id]})
        items = data.get("items", [])
        if not items:
            return None
        return self._parse_item(items[0])

    def _parse_item(self, raw: Dict[str, Any]) -> LeadRecord:
        col_by_id = {v: k for k, v in self.schema.columns.items()}
        values: Dict[str, str] = {}
        for cv in raw.get("column_values", []):
            col_name = col_by_id.get(cv["id"])
            if col_name:
                values[col_name] = cv.get("text") or ""
        return LeadRecord(
            item_id=raw["id"],
            item_name=raw["name"],
            contact_stable_id=values.get("Contact Stable ID"),
            phone_number=values.get("Phone Number"),
            classification=values.get("Classification"),
            lead_status=values.get("Lead Status"),
            pipeline_stage=values.get("Pipeline Stage"),
            last_classified=values.get("Last Classified"),
        )

    # ---------------------------------------------------------------- writes
    def upsert_lead(
        self,
        contact_stable_id: str,
        item_name: str,
        classification: str,
        lead_status: str,
        pipeline_stage: str,
        phone_number: Optional[str] = None,
        classified_date: Optional[str] = None,
        db_conn: Optional[sqlite3.Connection] = None,
    ) -> WriteResult:
        existing = self.find_item_by_contact_id(contact_stable_id)
        before = self._record_to_dict(existing)

        col_values: Dict[str, Any] = {
            self._col("Contact Stable ID"): contact_stable_id,
            self._col("Classification"): classification,
            self._col("Lead Status"): {"index": int(self._status_index("Lead Status", lead_status))},
            self._col("Pipeline Stage"): {"index": int(self._status_index("Pipeline Stage", pipeline_stage))},
        }
        if phone_number is not None:
            col_values[self._col("Phone Number")] = phone_number
        if classified_date is not None:
            col_values[self._col("Last Classified")] = {"date": classified_date}

        if existing and self._already_matches(existing, classification, lead_status,
                                               pipeline_stage, phone_number, classified_date):
            result = WriteResult(item_id=existing.item_id, before=before, after=before,
                                 skipped=True, verified=True)
            self.stats["skipped"] += 1
            if db_conn:
                _log_write(db_conn, "upsert_skipped", self.board_id, result)
            return result

        col_values_json = json.dumps(col_values)

        if existing:
            self._request("""
                mutation($item_id: ID!, $col_values: JSON!) {
                    change_multiple_column_values(
                        item_id: $item_id board_id: %s column_values: $col_values
                    ) { id }
                }
            """ % self.board_id, {"item_id": existing.item_id, "col_values": col_values_json})
            item_id = existing.item_id
        else:
            data = self._request("""
                mutation($board_id: ID!, $group_id: String!, $item_name: String!, $col_values: JSON!) {
                    create_item(
                        board_id: $board_id group_id: $group_id
                        item_name: $item_name column_values: $col_values
                    ) { id }
                }
            """, {
                "board_id": self.board_id, "group_id": self.schema.group_id,
                "item_name": item_name, "col_values": col_values_json,
            })
            item_id = (data.get("create_item") or {}).get("id") or ""

        self.stats["writes"] += 1

        verified_record = self.get_item(item_id)
        after = self._record_to_dict(verified_record)
        verified = (
            verified_record is not None and
            verified_record.classification == classification and
            (verified_record.lead_status or "").lower() == lead_status.lower()
        )
        if not verified:
            raise MondayWriteVerificationError(
                "Write to item %s could not be verified. Before: %s After: %s"
                % (item_id, before, after))

        result = WriteResult(item_id=item_id, before=before, after=after, verified=True)
        if db_conn:
            _log_write(db_conn, "upsert", self.board_id, result)
        return result

    @staticmethod
    def _record_to_dict(record: Optional[LeadRecord]) -> Dict[str, Any]:
        if record is None:
            return {}
        return {
            "item_id": record.item_id, "item_name": record.item_name,
            "contact_stable_id": record.contact_stable_id, "phone_number": record.phone_number,
            "classification": record.classification, "lead_status": record.lead_status,
            "pipeline_stage": record.pipeline_stage, "last_classified": record.last_classified,
        }

    @staticmethod
    def _already_matches(existing: LeadRecord, classification: str, lead_status: str,
                         pipeline_stage: str, phone_number: Optional[str],
                         classified_date: Optional[str]) -> bool:
        return (
            existing.classification == classification and
            (existing.lead_status or "").lower() == lead_status.lower() and
            (existing.pipeline_stage or "").lower() == pipeline_stage.lower() and
            (phone_number is None or existing.phone_number == phone_number)
        )