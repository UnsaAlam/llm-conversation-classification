"""
Quo API client. The reliability rules live here, not scattered through the pipeline.

Failure handling:
  RETRIED (temporary):   timeouts, network errors, 5xx, 429 (waits for Retry-After), invalid JSON
  NOT RETRIED (permanent): 401/403 authentication, 404 missing record, other 4xx
  CRITICAL (the run must stop and alert): authentication failure, schema change,
                                          unexpectedly empty response, pagination loop

The client never returns partial or unvalidated data silently. Every page is validated against a
strict schema (a renamed or missing field raises SchemaError), and FetchAudit records what was
expected against what actually arrived, so callers can detect dropped records.
"""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional, Set

import httpx
from pydantic import BaseModel, ValidationError

logger = logging.getLogger("quo_client")

RESOURCES = ("contacts", "messages", "calls", "call-transcripts", "call-summaries", "call-voicemails")
MAX_RESULTS_CAP = 100  # Quo's documented maximum page size


# ---------------------------------------------------------------- errors
class ApiError(Exception):
    retryable = False
    critical = False

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class AuthenticationError(ApiError):
    critical = True


class NotFoundError(ApiError):
    pass


class ClientRequestError(ApiError):
    pass


class RateLimitError(ApiError):
    retryable = True


class TransientApiError(ApiError):
    retryable = True


class MalformedResponseError(ApiError):
    retryable = True


class SchemaError(ApiError):
    critical = True


class EmptyResponseError(ApiError):
    critical = True


class PaginationError(ApiError):
    critical = True


# ---------------------------------------------------------------- schemas
# Fields the pipeline depends on have no default, so a renamed or missing field is caught.
# Extra fields are ignored, so additive API changes do not break us.
Direction = Literal["incoming", "outgoing"]


class Envelope(BaseModel):
    data: List[Dict[str, Any]]
    totalItems: int
    nextPageToken: Optional[str] = None


class ContactRecord(BaseModel):
    id: str
    phoneNumber: Optional[str]
    email: Optional[str]
    name: Optional[str]
    language: Optional[str]


class MessageRecord(BaseModel):
    id: str
    contactId: str
    direction: Direction
    text: Optional[str]
    language: Optional[str]
    isNoisy: bool
    createdAt: str


class CallRecord(BaseModel):
    id: str
    contactId: str
    direction: Direction
    durationSeconds: Optional[int]
    status: Optional[str]
    createdAt: str


class TranscriptRecord(BaseModel):
    id: str
    callId: str
    text: Optional[str]
    isNoisy: bool
    language: Optional[str]
    createdAt: Optional[str]


class SummaryRecord(BaseModel):
    id: str
    callId: str
    text: Optional[str]
    createdAt: Optional[str]


class VoicemailRecord(BaseModel):
    id: str
    contactId: str
    callId: Optional[str]
    text: Optional[str]
    durationSeconds: Optional[int]
    isNoisy: bool
    language: Optional[str]
    createdAt: str


RECORD_MODELS = {
    "contacts": ContactRecord,
    "messages": MessageRecord,
    "calls": CallRecord,
    "call-transcripts": TranscriptRecord,
    "call-summaries": SummaryRecord,
    "call-voicemails": VoicemailRecord,
}


def _describe(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        parts.append("%s: %s" % (".".join(str(p) for p in err["loc"]), err["msg"]))
    return "; ".join(parts)


# ---------------------------------------------------------------- completeness tracking
class FetchAudit:
    """Compares what the API said it has against what actually arrived."""

    def __init__(self, resource: str):
        self.resource = resource
        self.expected_total: Optional[int] = None
        self.pages = 0
        self.delivered = 0
        self.duplicates = 0
        self.total_drifted = False
        self.unique_ids: Set[str] = set()

    def add_page(self, records: List[BaseModel], total: int) -> List[BaseModel]:
        """Records the page and returns only the records not seen before."""
        if self.expected_total is None:
            self.expected_total = total
        elif total != self.expected_total:
            self.total_drifted = True
        self.pages += 1
        fresh = []
        for record in records:
            self.delivered += 1
            if record.id in self.unique_ids:
                self.duplicates += 1
            else:
                self.unique_ids.add(record.id)
                fresh.append(record)
        return fresh

    @property
    def received_unique(self) -> int:
        return len(self.unique_ids)

    @property
    def complete(self) -> bool:
        return self.expected_total is not None and self.received_unique == self.expected_total

    def summary(self) -> Dict[str, Any]:
        return {
            "resource": self.resource, "expected": self.expected_total, "received_unique": self.received_unique,
            "delivered": self.delivered, "duplicates_in_feed": self.duplicates, "pages": self.pages,
            "complete": self.complete, "total_drifted": self.total_drifted,
        }


# ---------------------------------------------------------------- client
class QuoClient:
    def __init__(
        self,
        http: httpx.Client,
        api_key: str,
        *,
        max_attempts: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        jitter: float = 0.25,
        timeout: Optional[httpx.Timeout] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.http = http
        self.api_key = api_key
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.jitter = jitter
        self.timeout = timeout or httpx.Timeout(10.0, connect=3.0)
        self.sleep = sleep
        self.stats: Dict[str, Any] = {"requests": 0, "retries": 0, "failures": 0, "errors": {}}

    # ---- low level
    def _interpret(self, resp: httpx.Response, path: str) -> Dict[str, Any]:
        status = resp.status_code
        if status == 200:
            try:
                body = resp.json()
            except ValueError:
                raise MalformedResponseError("Invalid JSON from %s" % path, status)
            if not isinstance(body, dict):
                raise MalformedResponseError("Unexpected response shape from %s" % path, status)
            return body
        if status in (401, 403):
            raise AuthenticationError("Authentication failed calling %s (HTTP %d)" % (path, status), status)
        if status == 404:
            raise NotFoundError("Not found: %s" % path, status)
        if status == 429:
            raw = resp.headers.get("Retry-After")
            try:
                retry_after: Optional[float] = float(raw) if raw is not None else None
            except ValueError:
                retry_after = None
            raise RateLimitError("Rate limited calling %s" % path, status, retry_after)
        if 500 <= status <= 599:
            raise TransientApiError("Server error calling %s (HTTP %d)" % (path, status), status)
        raise ClientRequestError("Request rejected calling %s (HTTP %d)" % (path, status), status)

    def _delay(self, attempt: int, err: ApiError) -> float:
        if err.retry_after is not None:
            return min(err.retry_after, self.backoff_max)
        delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
        if self.jitter:
            delay += random.uniform(0, delay * self.jitter)
        return delay

    def _request(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        last: Optional[ApiError] = None
        for attempt in range(1, self.max_attempts + 1):
            self.stats["requests"] += 1
            try:
                resp = self.http.get(path, params=params, headers={"Authorization": self.api_key},
                                     timeout=self.timeout)
                return self._interpret(resp, path)
            except httpx.TimeoutException as exc:
                last = TransientApiError("Timeout calling %s (%s)" % (path, type(exc).__name__))
            except httpx.TransportError as exc:
                last = TransientApiError("Network error calling %s (%s: %s)" % (path, type(exc).__name__, exc))
            except ApiError as exc:
                last = exc

            name = type(last).__name__
            self.stats["errors"][name] = self.stats["errors"].get(name, 0) + 1

            if not last.retryable:
                self.stats["failures"] += 1
                logger.error("Quo request failed permanently: %s", last)
                raise last
            if attempt >= self.max_attempts:
                break
            delay = self._delay(attempt, last)
            self.stats["retries"] += 1
            logger.warning("Quo request failed (%s), retry %d/%d in %.1fs: %s",
                           name, attempt, self.max_attempts - 1, delay, last)
            self.sleep(delay)

        self.stats["failures"] += 1
        logger.error("Quo request failed after %d attempts: %s", self.max_attempts, last)
        assert last is not None
        raise last

    # ---- validated reads
    def _envelope(self, body: Dict[str, Any], path: str) -> Envelope:
        try:
            return Envelope.model_validate(body)
        except ValidationError as exc:
            raise SchemaError("Response envelope from %s does not match the expected schema: %s"
                              % (path, _describe(exc)))

    def _records(self, resource: str, items: List[Dict[str, Any]]) -> List[BaseModel]:
        model = RECORD_MODELS[resource]
        out = []
        for item in items:
            try:
                out.append(model.model_validate(item))
            except ValidationError as exc:
                raise SchemaError("%s record does not match the expected schema: %s" % (resource, _describe(exc)))
        return out

    def count(self, resource: str) -> int:
        path = "/v1/%s" % resource
        return self._envelope(self._request(path, {"maxResults": 1}), path).totalItems

    def get_record(self, resource: str, item_id: str) -> BaseModel:
        path = "/v1/%s/%s" % (resource, item_id)
        body = self._request(path)
        if not isinstance(body.get("data"), dict):
            raise SchemaError("Response from %s has no 'data' object" % path)
        return self._records(resource, [body["data"]])[0]

    def iter_pages(self, resource: str, max_results: int = MAX_RESULTS_CAP,
                   audit: Optional[FetchAudit] = None) -> Iterator[List[BaseModel]]:
        """Yields validated pages. Pass an audit to track completeness and duplicates."""
        if resource not in RECORD_MODELS:
            raise ValueError("Unknown resource: %s" % resource)
        max_results = max(1, min(max_results, MAX_RESULTS_CAP))
        path = "/v1/%s" % resource
        token: Optional[str] = None
        seen_tokens: Set[str] = set()
        page_number = 0

        while True:
            params: Dict[str, Any] = {"maxResults": max_results}
            if token:
                params["pageToken"] = token
            envelope = self._envelope(self._request(path, params), path)
            records = self._records(resource, envelope.data)
            page_number += 1

            if not records:
                if envelope.nextPageToken:
                    raise EmptyResponseError("%s returned an empty page but says more pages exist" % path)
                if page_number == 1 and envelope.totalItems > 0:
                    raise EmptyResponseError("%s returned no records but reports %d items"
                                             % (path, envelope.totalItems))

            if audit is not None:
                audit.add_page(records, envelope.totalItems)
            yield records

            if not envelope.nextPageToken:
                return
            if envelope.nextPageToken in seen_tokens or envelope.nextPageToken == token:
                raise PaginationError("%s returned a repeating page token, stopping to avoid an endless loop" % path)
            seen_tokens.add(envelope.nextPageToken)
            token = envelope.nextPageToken