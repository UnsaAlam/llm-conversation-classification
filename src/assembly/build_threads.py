import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from assembly.conversation_format import flatten_conversation  # noqa: E402

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
DUPLICATE_WINDOW_SECONDS = 60
MIN_SQLITE_VERSION = (3, 24, 0)  # required for ON CONFLICT ... DO UPDATE


def normalize_text(text):
    return " ".join((text or "").lower().split())


def parse_ts(value):
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def within_window(ts_a, ts_b, seconds=DUPLICATE_WINDOW_SECONDS):
    if ts_a is None or ts_b is None:
        return False
    return abs((ts_a - ts_b).total_seconds()) <= seconds


def dedupe_messages(messages, warnings):
    """
    Ingestion duplicate: same direction and same normalized text within DUPLICATE_WINDOW_SECONDS.
    Dropped and logged.
    Repeated content: same text at a different time. Real behavior. Kept and flagged is_repeat.
    An inbound and an outbound message with the same text are never duplicates of each other.
    """
    kept, dropped = [], []
    seen = {}  # (direction, normalized text) -> list of (timestamp, stable_id)
    repeat_count = 0

    for stable_id, direction, body, received_at, lang, is_noisy in messages:
        norm = normalize_text(body)
        if not norm:
            warnings.append(f"message {stable_id} has an empty body, excluded")
            continue

        ts = parse_ts(received_at)
        if ts is None:
            warnings.append(f"message {stable_id} has an unparseable timestamp '{received_at}'")

        key = (direction, norm)
        prior = seen.get(key, [])
        duplicate_of = next((sid for pts, sid in prior if within_window(pts, ts)), None)
        if duplicate_of:
            dropped.append(("message", duplicate_of, stable_id, f"same text within {DUPLICATE_WINDOW_SECONDS}s"))
            continue

        is_repeat = len(prior) > 0
        if is_repeat:
            repeat_count += 1
        prior.append((ts, stable_id))
        seen[key] = prior

        kept.append({
            "type": "message",
            "stable_id": stable_id,
            "direction": direction,
            "timestamp": received_at,
            "language": lang,
            "is_noisy": bool(is_noisy),
            "is_repeat": is_repeat,
            "content": body,
        })

    return kept, dropped, repeat_count


def dedupe_calls(calls):
    kept, dropped = [], []
    for call_id, stable_id, called_at, duration in calls:
        ts = parse_ts(called_at)
        duplicate = next(
            (k for k in kept if k["duration"] == duration and within_window(k["ts"], ts)), None
        )
        if duplicate:
            dropped.append(("call", duplicate["stable_id"], stable_id,
                            f"same duration within {DUPLICATE_WINDOW_SECONDS}s"))
            continue
        kept.append({"call_id": call_id, "stable_id": stable_id, "called_at": called_at,
                     "ts": ts, "duration": duration})
    return kept, dropped


def event_signature(events):
    return [(e.get("type"), e.get("stable_id")) for e in events]


def assemble_threads(db_path=DB_PATH, verbose=True):
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old, need 3.24+ for safe in-place thread updates."
        )

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    contacts = cur.execute("SELECT id, stable_id, language FROM contacts").fetchall()

    summary = {
        "assembled": 0, "threads_with_warnings": 0, "dropped_duplicates": 0,
        "repeated_messages_kept": 0, "threads_content_changed": 0,
        "threads_classifier_input_changed": 0, "calls_with_summary": 0, "outbound_messages": 0,
        "calls_total": 0, "calls_with_transcript": 0, "calls_with_no_content": 0,
    }

    for contact_id, contact_stable_id, contact_lang in contacts:
        thread_stable_id = f"thread_{contact_stable_id}"
        warnings, dropped = [], []

        messages = cur.execute(
            """SELECT stable_id, direction, body, received_at, language, is_noisy
               FROM messages WHERE contact_id = ? ORDER BY received_at ASC""",
            (contact_id,),
        ).fetchall()
        msg_events, msg_dropped, repeats = dedupe_messages(messages, warnings)
        dropped.extend(msg_dropped)
        summary["repeated_messages_kept"] += repeats
        summary["outbound_messages"] += sum(1 for m in msg_events if m["direction"] == "outbound")

        if len(messages) == 0:
            warnings.append("No messages found for this contact")

        calls = cur.execute(
            """SELECT id, stable_id, called_at, duration_seconds
               FROM calls WHERE contact_id = ? ORDER BY called_at ASC""",
            (contact_id,),
        ).fetchall()
        calls_kept, calls_dropped = dedupe_calls(calls)
        dropped.extend(calls_dropped)
        kept_call_ids = {c["call_id"] for c in calls_kept}

        voicemails = cur.execute(
            """SELECT stable_id, call_id, transcript_text, received_at, is_noisy
               FROM voicemails WHERE contact_id = ? ORDER BY received_at ASC""",
            (contact_id,),
        ).fetchall()
        vm_by_call = {}
        for vm_sid, vm_call_id, vm_text, vm_received_at, vm_noisy in voicemails:
            if vm_call_id is None:
                warnings.append(f"voicemail {vm_sid} is not linked to any call, excluded")
                continue
            if vm_call_id not in kept_call_ids:
                dropped.append(("voicemail", None, vm_sid,
                                "attached to a call that is missing or was dropped as a duplicate"))
                continue
            if vm_call_id in vm_by_call:
                dropped.append(("voicemail", vm_by_call[vm_call_id]["stable_id"], vm_sid,
                                "second voicemail on the same call"))
                continue
            vm_by_call[vm_call_id] = {
                "stable_id": vm_sid, "timestamp": vm_received_at,
                "is_noisy": bool(vm_noisy), "content": vm_text,
            }

        languages_seen = {m["language"] for m in msg_events if m["language"]}
        languages_seen.add(contact_lang)

        call_events = []
        calls_missing_transcript = 0
        for call in calls_kept:
            transcript_rows = cur.execute(
                "SELECT id, raw_text, is_noisy, language FROM transcripts WHERE call_id = ? ORDER BY id",
                (call["call_id"],),
            ).fetchall()

            transcript = None
            if transcript_rows:
                first = transcript_rows[0]
                transcript = {"content": first[1], "is_noisy": bool(first[2]), "language": first[3]}
                if first[3]:
                    languages_seen.add(first[3])
                conflicting = 0
                for extra in transcript_rows[1:]:
                    if normalize_text(extra[1]) == normalize_text(first[1]):
                        dropped.append(("transcript", f"transcript_{first[0]}", f"transcript_{extra[0]}",
                                        "identical transcript stored twice for the same call"))
                    else:
                        conflicting += 1
                if conflicting:
                    warnings.append(
                        f"call {call['stable_id']} has {len(transcript_rows)} conflicting transcripts, first kept"
                    )
            else:
                calls_missing_transcript += 1

            # Call summaries are model-generated paraphrase: stored and clearly marked, never treated as source
            summary_rows = cur.execute(
                "SELECT id, summary_text, generated_at FROM call_summaries WHERE call_id = ? ORDER BY id",
                (call["call_id"],),
            ).fetchall()
            call_summary = None
            if summary_rows:
                call_summary = {
                    "content": summary_rows[0][1],
                    "source": "model_generated",
                    "generated_at": summary_rows[0][2],
                }
                summary["calls_with_summary"] += 1
                if len(summary_rows) > 1:
                    warnings.append(
                        f"call {call['stable_id']} has {len(summary_rows)} summaries, first kept"
                    )

            voicemail = vm_by_call.get(call["call_id"])
            # Missing call content is normal at real coverage levels, so it is tracked as a metric, not a warning
            summary["calls_total"] += 1
            if transcript is not None:
                summary["calls_with_transcript"] += 1
            if transcript is None and voicemail is None and call_summary is None:
                summary["calls_with_no_content"] += 1

            call_events.append({
                "type": "call",
                "stable_id": call["stable_id"],
                "timestamp": call["called_at"],
                "duration_seconds": call["duration"],
                "transcript": transcript,
                "voicemail": voicemail,
                "summary": call_summary,
            })

        events = msg_events + call_events
        events.sort(key=lambda e: str(e["timestamp"]))

        old = cur.execute(
            "SELECT assembled_conversation FROM threads WHERE stable_id = ?", (thread_stable_id,)
        ).fetchone()
        if old and old[0] is not None:
            old_events = json.loads(old[0])
            if event_signature(old_events) != event_signature(events):
                summary["threads_content_changed"] += 1
            if flatten_conversation(old_events) != flatten_conversation(events):
                summary["threads_classifier_input_changed"] += 1

        warnings_str = "; ".join(warnings) if warnings else None
        if warnings:
            summary["threads_with_warnings"] += 1

        # In-place upsert: keeps threads.id stable so classifications and rulings stay linked
        cur.execute(
            """INSERT INTO threads
               (stable_id, contact_id, message_count, has_transcript, has_voicemail,
                language, is_multilingual, assembly_warnings, assembled_conversation, assembled_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(stable_id) DO UPDATE SET
                 contact_id = excluded.contact_id,
                 message_count = excluded.message_count,
                 has_transcript = excluded.has_transcript,
                 has_voicemail = excluded.has_voicemail,
                 language = excluded.language,
                 is_multilingual = excluded.is_multilingual,
                 assembly_warnings = excluded.assembly_warnings,
                 assembled_conversation = excluded.assembled_conversation,
                 assembled_at = CURRENT_TIMESTAMP""",
            (
                thread_stable_id, contact_id, len(msg_events),
                1 if any(c["transcript"] for c in call_events) else 0,
                1 if vm_by_call else 0,
                contact_lang,
                1 if len(languages_seen) > 1 else 0,
                warnings_str,
                json.dumps(events, default=str),
            ),
        )

        # Dedup records reflect the current state of each thread
        cur.execute("DELETE FROM thread_dedup_records WHERE thread_stable_id = ?", (thread_stable_id,))
        for record_type, kept_sid, dropped_sid, reason in dropped:
            cur.execute(
                """INSERT INTO thread_dedup_records
                   (thread_stable_id, record_type, kept_stable_id, dropped_stable_id, reason)
                   VALUES (?, ?, ?, ?, ?)""",
                (thread_stable_id, record_type, kept_sid, dropped_sid, reason),
            )
        summary["dropped_duplicates"] += len(dropped)
        summary["assembled"] += 1

    conn.commit()

    status = "ok" if summary["assembled"] == len(contacts) else "partial"
    cur.execute(
        """INSERT INTO ingestion_log (source, expected_count, actual_count, status, notes)
           VALUES ('thread_assembly', ?, ?, ?, ?)""",
        (len(contacts), summary["assembled"], status,
         "; ".join(f"{k}={v}" for k, v in summary.items())),
    )
    conn.commit()
    conn.close()

    if verbose:
        print(f"Assembled {summary['assembled']} threads (expected {len(contacts)}).")
        print(f"Threads with data warnings: {summary['threads_with_warnings']}")
        print(f"Ingestion duplicates dropped and logged: {summary['dropped_duplicates']}")
        print(f"Repeated customer messages kept (flagged is_repeat): {summary['repeated_messages_kept']}")
        print(f"Outbound messages in threads: {summary['outbound_messages']}")
        print(f"Calls with a model-generated summary attached: {summary['calls_with_summary']}")
        print(f"Threads whose events changed vs previous assembly: {summary['threads_content_changed']}")
        print(f"Threads whose classifier input changed vs previous assembly: {summary['threads_classifier_input_changed']}")

    return summary


if __name__ == "__main__":
    assemble_threads()