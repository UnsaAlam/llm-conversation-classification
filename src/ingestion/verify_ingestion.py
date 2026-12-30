"""
Compares two databases table by table: record counts and a checksum of the actual content.

Rows are matched on stable ids (never on the local integer ids, which differ between databases),
so this proves a copy is faithful, not just the same size.

Run it:  python src/ingestion/verify_ingestion.py --source data/pipeline.db --target data/ingest_check.db
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from typing import Any, Dict, List

# One query per table. Generated columns (created_at defaults) are left out on purpose.
COMPARE_QUERIES = {
    "contacts": "SELECT stable_id, phone_number, email, full_name, language FROM contacts ORDER BY stable_id",
    "calls": "SELECT k.stable_id, c.stable_id, k.direction, k.duration_seconds, k.status, k.called_at "
             "FROM calls k JOIN contacts c ON c.id = k.contact_id ORDER BY k.stable_id",
    "messages": "SELECT m.stable_id, c.stable_id, m.direction, m.body, m.language, m.is_noisy, m.received_at "
                "FROM messages m JOIN contacts c ON c.id = m.contact_id ORDER BY m.stable_id",
    "transcripts": "SELECT k.stable_id, t.raw_text, t.is_noisy, t.language FROM transcripts t "
                   "JOIN calls k ON k.id = t.call_id ORDER BY k.stable_id, t.raw_text",
    "call_summaries": "SELECT k.stable_id, s.summary_text FROM call_summaries s "
                      "JOIN calls k ON k.id = s.call_id ORDER BY k.stable_id, s.summary_text",
    "voicemails": "SELECT v.stable_id, c.stable_id, k.stable_id, v.transcript_text, v.duration_seconds, v.is_noisy, "
                  "v.language, v.received_at FROM voicemails v JOIN contacts c ON c.id = v.contact_id "
                  "LEFT JOIN calls k ON k.id = v.call_id ORDER BY v.stable_id",
}


def _fingerprint(db_path: str, sql: str):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        digest = hashlib.sha256()
        count = 0
        for row in conn.execute(sql):
            digest.update(repr(row).encode("utf-8"))
            count += 1
        return count, digest.hexdigest()
    finally:
        conn.close()


def compare_databases(source_db: str, target_db: str) -> List[Dict[str, Any]]:
    report = []
    for table, sql in COMPARE_QUERIES.items():
        src_count, src_hash = _fingerprint(source_db, sql)
        tgt_count, tgt_hash = _fingerprint(target_db, sql)
        report.append({"table": table, "source": src_count, "target": tgt_count,
                       "counts_match": src_count == tgt_count, "content_match": src_hash == tgt_hash})
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compare two databases by count and content.")
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args(argv)

    report = compare_databases(args.source, args.target)
    print("%-16s %10s %10s  %s" % ("table", "source", "target", "result"))
    ok = True
    for row in report:
        good = row["counts_match"] and row["content_match"]
        ok = ok and good
        print("%-16s %10d %10d  %s" % (row["table"], row["source"], row["target"],
                                       "MATCH" if good else ("COUNT DIFFERS" if not row["counts_match"] else "CONTENT DIFFERS")))
    print("\nRESULT: %s" % ("IDENTICAL" if ok else "DIFFERENCES FOUND"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())