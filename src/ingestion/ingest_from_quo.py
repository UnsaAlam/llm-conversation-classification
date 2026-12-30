"""
Quo -> SQLite ingestion.

Rules this job enforces:
  * Safe to run twice. Records are matched on their stable id, so a re-run (or a retry after a
    crash) adds nothing that already exists. Contacts are updated if they changed.
  * Every page is written in its own transaction. A failure rolls back that page only, and
    everything already committed is complete and valid.
  * Source counts. For every resource we compare what Quo says it has against what actually
    arrived and was stored. A gap is never hidden: the resource is logged as 'partial' and an alert
    is raised. Re-running fills the gap.
  * Dependencies. A message, call, transcript, summary or voicemail whose contact or call is not
    in the database is an orphan. It is not stored, it is counted, and it makes the run incomplete.
  * Critical failures stop the run (bad credentials, schema change, empty or looping responses,
    retries exhausted). The failure is logged to ingestion_log, an alert is raised, and
    IngestionAborted is raised. Nothing continues silently.
  * require_complete_ingestion() lets later steps refuse to run on incomplete data.

Run it:  python src/ingestion/ingest_from_quo.py --target data/ingest_check.db --init-target
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api_clients.quo_client import ApiError, EmptyResponseError, FetchAudit, QuoClient  # noqa: E402
from monitoring.alerts import raise_alert  # noqa: E402

logger = logging.getLogger("quo_ingestion")

# Contacts first, because everything else points at a contact or a call.
RESOURCE_ORDER = ("contacts", "calls", "messages", "call-transcripts", "call-summaries", "call-voicemails")
TARGET_TABLES = {
    "contacts": "contacts", "calls": "calls", "messages": "messages",
    "call-transcripts": "transcripts", "call-summaries": "call_summaries", "call-voicemails": "voicemails",
}
NEEDS_MAPS = {
    "contacts": ("contacts",), "calls": ("contacts",), "messages": ("contacts",),
    "call-transcripts": ("calls",), "call-summaries": ("calls",), "call-voicemails": ("contacts", "calls"),
}
DIRECTION = {"incoming": "inbound", "outgoing": "outbound"}
MAP_TABLES = {"contacts": "contacts", "calls": "calls"}
ORPHAN_SAMPLE_SIZE = 20


# ---------------------------------------------------------------- results
@dataclass
class ResourceResult:
    resource: str
    status: str = "ok"  # ok | partial | failed
    expected: Optional[int] = None
    received_unique: int = 0
    inserted: int = 0
    updated: int = 0
    already_present: int = 0
    duplicates_in_feed: int = 0
    orphans: int = 0
    orphan_sample: List[str] = field(default_factory=list)
    pages: int = 0
    upstream_shrank: bool = False
    error: Optional[str] = None


@dataclass
class IngestionResult:
    requested: List[str] = field(default_factory=list)
    resources: List[ResourceResult] = field(default_factory=list)
    aborted: bool = False

    @property
    def not_run(self) -> List[str]:
        done = {r.resource for r in self.resources}
        return [r for r in self.requested if r not in done]

    @property
    def ok(self) -> bool:
        return not self.aborted and not self.not_run and all(r.status == "ok" for r in self.resources)


class IngestionAborted(Exception):
    def __init__(self, message: str, result: IngestionResult):
        super().__init__(message)
        self.result = result


class DependencyError(Exception):
    """Raised by require_complete_ingestion when upstream data is missing, incomplete or stale."""


# ---------------------------------------------------------------- helpers
def _stats_delta(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    errors = {k: v - before["errors"].get(k, 0) for k, v in after["errors"].items()
              if v - before["errors"].get(k, 0)}
    return {"requests": after["requests"] - before["requests"], "retries": after["retries"] - before["retries"],
            "failures": after["failures"] - before["failures"], "api_errors": errors}


def _snapshot(stats: Dict[str, Any]) -> Dict[str, Any]:
    return {"requests": stats["requests"], "retries": stats["retries"], "failures": stats["failures"],
            "errors": dict(stats["errors"])}


def _load_map(conn: sqlite3.Connection, name: str) -> Dict[str, int]:
    return dict(conn.execute("SELECT stable_id, id FROM %s" % MAP_TABLES[name]).fetchall())


def _write_page(conn: sqlite3.Connection, resource: str, page: Sequence[Any],
                maps: Dict[str, Dict[str, int]]) -> Dict[str, Any]:
    """Writes one validated page. Returns counts and the ids of any orphaned records."""
    inserted = updated = already = 0
    orphans: List[str] = []

    if resource == "contacts":
        contact_map = maps["contacts"]
        for rec in page:
            language = rec.language or "en"
            existing = contact_map.get(rec.id)
            if existing is None:
                cur = conn.execute(
                    "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) "
                    "VALUES (?, ?, ?, ?, ?)", (rec.id, rec.phoneNumber, rec.email, rec.name, language))
                contact_map[rec.id] = cur.lastrowid
                inserted += 1
            else:
                cur = conn.execute(
                    "UPDATE contacts SET phone_number = ?, email = ?, full_name = ?, language = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                    "(phone_number IS NOT ? OR email IS NOT ? OR full_name IS NOT ? OR language IS NOT ?)",
                    (rec.phoneNumber, rec.email, rec.name, language, existing,
                     rec.phoneNumber, rec.email, rec.name, language))
                if cur.rowcount:
                    updated += 1
                else:
                    already += 1

    elif resource in ("messages", "calls"):
        contact_map = maps["contacts"]
        rows = []
        for rec in page:
            contact_id = contact_map.get(rec.contactId)
            if contact_id is None:
                orphans.append(rec.id)
                continue
            if resource == "messages":
                rows.append((rec.id, contact_id, DIRECTION[rec.direction], rec.text, rec.language or "en",
                             int(rec.isNoisy), rec.createdAt))
            else:
                rows.append((rec.id, contact_id, DIRECTION[rec.direction], rec.durationSeconds, rec.status,
                             rec.createdAt))
        before = conn.total_changes
        # ON CONFLICT DO NOTHING only skips a repeated stable id. Any other constraint problem raises.
        if resource == "messages":
            conn.executemany(
                "INSERT INTO messages (stable_id, contact_id, direction, body, language, is_noisy, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(stable_id) DO NOTHING", rows)
        else:
            conn.executemany(
                "INSERT INTO calls (stable_id, contact_id, direction, duration_seconds, status, called_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(stable_id) DO NOTHING", rows)
        inserted = conn.total_changes - before
        already = len(rows) - inserted

    elif resource in ("call-transcripts", "call-summaries"):
        call_map = maps["calls"]
        for rec in page:
            call_id = call_map.get(rec.callId)
            if call_id is None:
                orphans.append(rec.id)
                continue
            if resource == "call-transcripts":
                exists = conn.execute("SELECT 1 FROM transcripts WHERE call_id = ? AND raw_text IS ? LIMIT 1",
                                      (call_id, rec.text)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO transcripts (call_id, raw_text, is_noisy, language, created_at) "
                        "VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
                        (call_id, rec.text, int(rec.isNoisy), rec.language or "en", rec.createdAt))
            else:
                exists = conn.execute("SELECT 1 FROM call_summaries WHERE call_id = ? AND summary_text IS ? LIMIT 1",
                                      (call_id, rec.text)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO call_summaries (call_id, summary_text, generated_at) "
                        "VALUES (?, ?, COALESCE(?, CURRENT_TIMESTAMP))", (call_id, rec.text, rec.createdAt))
            if exists:
                already += 1
            else:
                inserted += 1

    elif resource == "call-voicemails":
        contact_map, call_map = maps["contacts"], maps["calls"]
        rows = []
        for rec in page:
            contact_id = contact_map.get(rec.contactId)
            call_id = call_map.get(rec.callId) if rec.callId else None
            if contact_id is None or (rec.callId and call_id is None):
                orphans.append(rec.id)
                continue
            rows.append((rec.id, contact_id, call_id, rec.text, rec.durationSeconds, int(rec.isNoisy),
                         rec.language or "en", rec.createdAt))
        before = conn.total_changes
        conn.executemany(
            "INSERT INTO voicemails (stable_id, contact_id, call_id, transcript_text, duration_seconds, is_noisy, "
            "language, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(stable_id) DO NOTHING", rows)
        inserted = conn.total_changes - before
        already = len(rows) - inserted

    else:
        raise ValueError("Unknown resource: %s" % resource)

    return {"inserted": inserted, "updated": updated, "already": already, "orphans": orphans}


def _log_resource(conn: sqlite3.Connection, res: ResourceResult, audit: FetchAudit,
                  api: Dict[str, Any]) -> None:
    accounted = audit.received_unique - res.orphans
    notes = {
        "inserted": res.inserted, "updated": res.updated, "already_present": res.already_present,
        "duplicates_in_feed": res.duplicates_in_feed, "orphans": res.orphans, "orphan_sample": res.orphan_sample,
        "pages": res.pages, "upstream_shrank": res.upstream_shrank, "error": res.error, "api": api,
    }
    conn.execute(
        "INSERT INTO ingestion_log (source, expected_count, actual_count, status, notes) VALUES (?, ?, ?, ?, ?)",
        ("quo_%s" % res.resource, res.expected, accounted, res.status, json.dumps(notes)))
    conn.commit()


# ---------------------------------------------------------------- the job
def _ingest_resource(conn: sqlite3.Connection, client: QuoClient, resource: str, page_size: int,
                     result: IngestionResult) -> None:
    table = TARGET_TABLES[resource]
    res = ResourceResult(resource)
    audit = FetchAudit(resource)
    before = _snapshot(client.stats)
    orphan_ids: Set[str] = set()

    try:
        existing_rows = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        maps = {name: _load_map(conn, name) for name in NEEDS_MAPS[resource]}

        for page in client.iter_pages(resource, page_size, audit=audit):
            if res.pages == 0:
                # Quo's total arrives with the first page, so the sanity checks run there.
                expected = audit.expected_total
                if expected == 0 and existing_rows > 0:
                    raise EmptyResponseError(
                        "Quo reports 0 %s but the database already holds %d. Refusing to treat that as valid."
                        % (resource, existing_rows))
                if expected is not None and expected < existing_rows:
                    res.upstream_shrank = True
                    raise_alert(conn, "warning", "quo_ingestion",
                                "Quo reports fewer %s (%d) than are already stored (%d)"
                                % (resource, expected, existing_rows),
                                {"resource": resource, "quo_total": expected, "stored": existing_rows})
            outcome = _write_page(conn, resource, page, maps)
            conn.commit()  # one transaction per page
            res.pages += 1
            res.inserted += outcome["inserted"]
            res.updated += outcome["updated"]
            res.already_present += outcome["already"]
            for oid in outcome["orphans"]:
                if oid not in orphan_ids:
                    orphan_ids.add(oid)
                    if len(res.orphan_sample) < ORPHAN_SAMPLE_SIZE:
                        res.orphan_sample.append(oid)

    except (ApiError, sqlite3.Error) as exc:
        conn.rollback()  # undo the page that was in flight, keep everything already committed
        res.status = "failed"
        res.error = "%s: %s" % (type(exc).__name__, exc)
        res.expected, res.received_unique = audit.expected_total, audit.received_unique
        res.orphans, res.duplicates_in_feed = len(orphan_ids), audit.duplicates
        api = _stats_delta(before, _snapshot(client.stats))
        _log_resource(conn, res, audit, api)
        result.resources.append(res)
        result.aborted = True
        raise_alert(conn, "critical", "quo_ingestion",
                    "Ingestion stopped on %s: %s" % (resource, res.error),
                    {"resource": resource, "error_type": type(exc).__name__, "progress": audit.summary(), "api": api})
        raise IngestionAborted("Ingestion stopped on %s: %s" % (resource, res.error), result) from exc

    res.expected = audit.expected_total
    res.received_unique = audit.received_unique
    res.duplicates_in_feed = audit.duplicates
    res.orphans = len(orphan_ids)
    if not audit.complete or res.orphans:
        res.status = "partial"
    api = _stats_delta(before, _snapshot(client.stats))
    _log_resource(conn, res, audit, api)
    result.resources.append(res)

    if res.status == "partial":
        raise_alert(conn, "critical", "quo_ingestion",
                    "%s is INCOMPLETE: Quo has %s, received %d unique, %d orphaned. Re-run to fill the gap."
                    % (resource, res.expected, res.received_unique, res.orphans),
                    {"resource": resource, "expected": res.expected, "received_unique": res.received_unique,
                     "orphans": res.orphans, "orphan_sample": res.orphan_sample})
    if res.duplicates_in_feed:
        raise_alert(conn, "warning", "quo_ingestion",
                    "Quo sent %d duplicate %s records (ignored)" % (res.duplicates_in_feed, resource),
                    {"resource": resource, "duplicates": res.duplicates_in_feed})


def ingest(client: QuoClient, db_path: Any, *, resources: Sequence[str] = RESOURCE_ORDER,
           page_size: int = 100) -> IngestionResult:
    """Pulls the requested resources from Quo into the database. Raises IngestionAborted on a critical failure."""
    for name in resources:
        if name not in TARGET_TABLES:
            raise ValueError("Unknown resource: %s" % name)
    result = IngestionResult(requested=list(resources))
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        for resource in resources:
            _ingest_resource(conn, client, resource, page_size, result)
    finally:
        conn.close()
    return result


# ---------------------------------------------------------------- dependency check for later steps
def latest_ingestion_status(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    rows = conn.execute(
        "SELECT source, status, expected_count, actual_count, ingested_at FROM ingestion_log WHERE id IN "
        "(SELECT MAX(id) FROM ingestion_log WHERE source LIKE 'quo_%' GROUP BY source)").fetchall()
    return {r[0]: {"status": r[1], "expected": r[2], "actual": r[3], "ingested_at": r[4]} for r in rows}


def require_complete_ingestion(db_path: Any, resources: Sequence[str] = RESOURCE_ORDER,
                               max_age_hours: Optional[float] = None) -> None:
    """Call this before any step that depends on Quo data. Raises DependencyError if it cannot be trusted."""
    conn = sqlite3.connect(str(db_path))
    try:
        status = latest_ingestion_status(conn)
    finally:
        conn.close()
    problems = []
    for name in resources:
        entry = status.get("quo_%s" % name)
        if entry is None:
            problems.append("%s: never ingested" % name)
            continue
        if entry["status"] != "ok":
            problems.append("%s: last ingestion was '%s' (expected %s, stored %s)"
                            % (name, entry["status"], entry["expected"], entry["actual"]))
        elif max_age_hours is not None:
            ingested = datetime.strptime(entry["ingested_at"], "%Y-%m-%d %H:%M:%S")  # stored in UTC
            if datetime.utcnow() - ingested > timedelta(hours=max_age_hours):
                problems.append("%s: last successful ingestion was at %s UTC, older than %s hours"
                                % (name, entry["ingested_at"], max_age_hours))
    if problems:
        raise DependencyError("Upstream data is not ready: " + "; ".join(problems))


# ---------------------------------------------------------------- command line
def format_summary(result: IngestionResult) -> str:
    lines = ["%-18s %9s %9s %9s %8s %8s %7s %6s  %s" % (
        "resource", "expected", "received", "inserted", "updated", "already", "orphan", "dupes", "status")]
    for r in result.resources:
        lines.append("%-18s %9s %9d %9d %8d %8d %7d %6d  %s" % (
            r.resource, r.expected if r.expected is not None else "-", r.received_unique, r.inserted, r.updated,
            r.already_present, r.orphans, r.duplicates_in_feed, r.status.upper()))
    for name in result.not_run:
        lines.append("%-18s %s" % (name, "NOT RUN"))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    import httpx
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(description="Pull Quo data into the SQLite database.")
    parser.add_argument("--target", required=True, help="Database to write into (required, so it is always explicit).")
    parser.add_argument("--init-target", action="store_true", help="Create the target from schema.sql if missing.")
    parser.add_argument("--base-url", default=os.getenv("QUO_BASE_URL", "http://127.0.0.1:8001"))
    parser.add_argument("--api-key", default=os.getenv("QUO_API_KEY", "mock-quo-key"))
    parser.add_argument("--resources", nargs="+", default=list(RESOURCE_ORDER), choices=list(RESOURCE_ORDER))
    parser.add_argument("--page-size", type=int, default=100)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    target = Path(args.target)
    if not target.exists():
        if not args.init_target:
            print("Target database %s does not exist. Add --init-target to create it from schema.sql." % target)
            return 2
        schema = Path(__file__).resolve().parents[1] / "database" / "schema.sql"
        conn = sqlite3.connect(str(target))
        conn.executescript(schema.read_text())
        conn.close()
        print("Created %s from schema.sql" % target)

    client = QuoClient(httpx.Client(base_url=args.base_url), args.api_key)
    try:
        result = ingest(client, target, resources=args.resources, page_size=args.page_size)
    except IngestionAborted as exc:
        print(format_summary(exc.result))
        print("\nABORTED: %s" % exc)
        return 2
    print(format_summary(result))
    print("\nAPI: %d requests, %d retries, %d failures" % (
        client.stats["requests"], client.stats["retries"], client.stats["failures"]))
    if result.ok:
        print("RESULT: COMPLETE. Every record Quo reported is stored.")
        return 0
    print("RESULT: INCOMPLETE. See the alerts table. Re-running fills the gaps.")
    return 1


if __name__ == "__main__":
    sys.exit(main()) 