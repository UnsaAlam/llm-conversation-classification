import argparse
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from faker import Faker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingestion.sample_templates import (  # noqa: E402
    NOISY_TRANSCRIPT_FRAGMENTS,
    OUTBOUND_TEMPLATES,
    SMS_ONLY,
    VOICEMAIL_TEMPLATES,
    add_sms_noise,
    summarize_call,
    templates_for,
)

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"

BATCH_TAG = "s2"
NEW_CONTACTS = 25_000
HISTORY_DAYS = 270
# Totals the spec describes for the production system
SPEC_TARGETS = {"messages": 500_000, "calls": 67_000, "transcripts": 7_000, "summaries": 36_000}

CATEGORY_WEIGHTS = {"hot_lead": 25, "nurture": 35, "not_interested": 20, "wrong_number": 20}
# Activity by hour of day: mostly daytime, some late night (needed later for quiet-hours tests)
HOUR_WEIGHTS = [1, 1, 1, 1, 1, 2, 4, 8, 10, 12, 12, 12, 12, 12, 12, 12, 12, 12, 10, 9, 7, 5, 3, 2]

SPANISH_SHARE = 0.15
MIXED_LANGUAGE_SHARE = 0.03
EVOLVING_SHARE = 0.05          # threads that start undecided and turn urgent later
NOISY_SMS_SHARE = 0.08
SMS_ONLY_REPLY_SHARE = 0.15    # STOP / ALTO style replies inside not_interested threads
ANSWERED_CALL_SHARE = 0.70
VOICEMAIL_ON_MISSED_SHARE = 0.60
NOISY_CALL_SHARE = 0.14
PARTLY_NOISY_CALL_SHARE = 0.06
MISSING_PHONE_SHARE = 0.02
MALFORMED_PHONE_SHARE = 0.02
SHARED_PHONE_SHARE = 0.01

TABLES = {"messages": "messages", "calls": "calls", "transcripts": "transcripts", "summaries": "call_summaries"}


def count_rows(cur, table):
    return cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def pick_language(rng):
    r = rng.random()
    if r < SPANISH_SHARE:
        return "es"
    if r < SPANISH_SHARE + MIXED_LANGUAGE_SHARE:
        return "mixed"
    return "en"


def pick_phone(rng, generator, phones_seen):
    r = rng.random()
    if r < MISSING_PHONE_SHARE:
        return None
    if r < MISSING_PHONE_SHARE + MALFORMED_PHONE_SHARE:
        return str(rng.randint(100, 99999))
    if r < MISSING_PHONE_SHARE + MALFORMED_PHONE_SHARE + SHARED_PHONE_SHARE and phones_seen:
        return rng.choice(phones_seen)
    return generator.phone_number()


def event_time(rng, start, span_days):
    day = start + timedelta(days=rng.uniform(0, span_days))
    hour = rng.choices(range(24), weights=HOUR_WEIGHTS)[0]
    return day.replace(hour=hour, minute=rng.randint(0, 59), second=rng.randint(0, 59), microsecond=0)


def inbound_text(rng, contact, position):
    category = contact["category"]
    if contact["evolving"]:
        category = "nurture" if position < 0.5 else "hot_lead"
    lang = contact["lang"]
    if lang == "mixed":
        lang = "es" if rng.random() < 0.3 else "en"
    sms_only = SMS_ONLY.get(lang, {}).get(category)
    if sms_only and rng.random() < SMS_ONLY_REPLY_SHARE:
        return rng.choice(sms_only), lang
    return rng.choice(templates_for(lang, category)), lang


def spoken_call_text(rng, contact):
    lang = "es" if contact["lang"] == "es" else "en"
    pool = templates_for(lang, contact["category"])
    clear = " ".join(rng.sample(pool, k=min(rng.randint(1, 2), len(pool))))
    r = rng.random()
    if r < NOISY_CALL_SHARE:
        return " ".join(rng.choices(NOISY_TRANSCRIPT_FRAGMENTS, k=rng.randint(2, 3))), lang, True
    if r < NOISY_CALL_SHARE + PARTLY_NOISY_CALL_SHARE:
        return f"{rng.choice(NOISY_TRANSCRIPT_FRAGMENTS)} {clear}", lang, True
    return clear, lang, False


def scale_up(db_path=DB_PATH, num_contacts=NEW_CONTACTS, targets=None, seed=42,
             batch_tag=BATCH_TAG, anchor=None, verbose=True):
    targets = targets or SPEC_TARGETS
    rng = random.Random(seed)
    Faker.seed(seed)
    generators = {"en": Faker("en_US"), "es": Faker("es_MX")}
    anchor = (anchor or datetime.now()).replace(microsecond=0)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    try:
        prefix = f"contact_{batch_tag}_"
        already = cur.execute(
            "SELECT COUNT(*) FROM contacts WHERE stable_id LIKE ?", (prefix + "%",)
        ).fetchone()[0]
        if already:
            raise RuntimeError(f"Batch '{batch_tag}' already exists ({already} contacts). Refusing to add it twice.")

        before = {key: count_rows(cur, table) for key, table in TABLES.items()}
        contacts_before = count_rows(cur, "contacts")
        to_add = {key: targets[key] - before[key] for key in targets}
        for key, value in to_add.items():
            if value < 0:
                raise RuntimeError(f"Database already has more {key} ({before[key]}) than the target ({targets[key]}).")
        if to_add["messages"] < num_contacts:
            raise RuntimeError("Target messages are fewer than new contacts, so some contacts would have none.")

        # 1. Contacts
        contacts, contact_rows, phones_seen = [], [], []
        for i in range(num_contacts):
            lang = pick_language(rng)
            generator = generators["es" if lang == "es" else "en"]
            evolving = rng.random() < EVOLVING_SHARE
            category = "hot_lead" if evolving else rng.choices(
                list(CATEGORY_WEIGHTS), weights=list(CATEGORY_WEIGHTS.values())
            )[0]
            span = rng.uniform(1, 60)
            start = anchor - timedelta(days=rng.uniform(span + 1, HISTORY_DAYS))
            name = generator.name()
            phone = pick_phone(rng, generator, phones_seen)
            if phone:
                phones_seen.append(phone)
            stable_id = f"{prefix}{i:06d}"
            contacts.append({"stable_id": stable_id, "lang": lang, "category": category,
                             "evolving": evolving, "name": name, "start": start, "span": span})
            contact_rows.append((stable_id, phone, generator.email(), name, "es" if lang == "es" else "en"))
        cur.executemany(
            "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) VALUES (?, ?, ?, ?, ?)",
            contact_rows,
        )
        ids = dict(cur.execute(
            "SELECT stable_id, id FROM contacts WHERE stable_id LIKE ?", (prefix + "%",)
        ).fetchall())
        for c in contacts:
            c["id"] = ids[c["stable_id"]]

        # 2. Messages: exact total, heavy-tailed per contact, every contact gets at least one inbound
        activity = [rng.lognormvariate(0, 0.9) for _ in contacts]
        msg_counts = [1] * num_contacts
        for idx in rng.choices(range(num_contacts), weights=activity, k=to_add["messages"] - num_contacts):
            msg_counts[idx] += 1

        message_rows, msg_n = [], 0
        for c, n in zip(contacts, msg_counts):
            outbound = int(n * rng.uniform(0.2, 0.45)) if n >= 2 else 0
            directions = ["outbound"] * outbound + ["inbound"] * (n - outbound)
            rng.shuffle(directions)
            times = sorted(event_time(rng, c["start"], c["span"]) for _ in range(n))
            for pos, (direction, ts) in enumerate(zip(directions, times)):
                if direction == "outbound":
                    body, lang, noisy = rng.choice(OUTBOUND_TEMPLATES), "en", 0
                else:
                    body, lang = inbound_text(rng, c, pos / n)
                    noisy = 0
                    if rng.random() < NOISY_SMS_SHARE:
                        body, noisy = add_sms_noise(body, rng), 1
                message_rows.append(
                    (f"msg_{batch_tag}_{msg_n:07d}", c["id"], direction, body, lang, noisy, str(ts))
                )
                msg_n += 1
        cur.executemany(
            """INSERT INTO messages (stable_id, contact_id, direction, body, language, is_noisy, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            message_rows,
        )

        # 3. Calls
        call_counts = [0] * num_contacts
        for idx in rng.choices(range(num_contacts), weights=activity, k=to_add["calls"]):
            call_counts[idx] += 1
        call_rows, call_meta, call_n = [], [], 0
        for c, n in zip(contacts, call_counts):
            for _ in range(n):
                ts = event_time(rng, c["start"], c["span"])
                answered = rng.random() < ANSWERED_CALL_SHARE
                stable_id = f"call_{batch_tag}_{call_n:06d}"
                call_rows.append((
                    stable_id, c["id"], "inbound" if rng.random() < 0.6 else "outbound",
                    rng.randint(30, 900) if answered else rng.randint(0, 25),
                    "completed" if answered else "no_answer", str(ts),
                ))
                call_meta.append({"stable_id": stable_id, "contact": c, "answered": answered, "ts": ts})
                call_n += 1
        cur.executemany(
            """INSERT INTO calls (stable_id, contact_id, direction, duration_seconds, status, called_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            call_rows,
        )
        call_ids = dict(cur.execute(
            "SELECT stable_id, id FROM calls WHERE stable_id LIKE ?", (f"call_{batch_tag}_%",)
        ).fetchall())

        # 4. Transcripts and summaries only on some answered calls, matching the spec's coverage
        answered_calls = [m for m in call_meta if m["answered"]]
        needed = max(to_add["transcripts"], to_add["summaries"])
        if len(answered_calls) < needed:
            raise RuntimeError(f"Only {len(answered_calls)} answered calls, need {needed}.")
        for m in answered_calls:
            m["spoken"], m["lang"], m["noisy"] = spoken_call_text(rng, m["contact"])
        transcript_rows = [
            (call_ids[m["stable_id"]], m["spoken"], 1 if m["noisy"] else 0, m["lang"])
            for m in rng.sample(answered_calls, to_add["transcripts"])
        ]
        summary_rows = [
            (call_ids[m["stable_id"]], summarize_call(m["spoken"]))
            for m in rng.sample(answered_calls, to_add["summaries"])
        ]
        cur.executemany(
            "INSERT INTO transcripts (call_id, raw_text, is_noisy, language) VALUES (?, ?, ?, ?)", transcript_rows
        )
        cur.executemany("INSERT INTO call_summaries (call_id, summary_text) VALUES (?, ?)", summary_rows)

        # 5. Voicemails only on missed calls
        voicemail_rows, vm_n = [], 0
        for m in call_meta:
            if m["answered"] or rng.random() >= VOICEMAIL_ON_MISSED_SHARE:
                continue
            text = rng.choice(VOICEMAIL_TEMPLATES).format(name=m["contact"]["name"])
            noisy = rng.random() < 0.10
            if noisy:
                text = f"[static] {text}"
            voicemail_rows.append((
                f"vm_{batch_tag}_{vm_n:06d}", m["contact"]["id"], call_ids[m["stable_id"]], text,
                rng.randint(10, 60), 1 if noisy else 0, "es" if m["contact"]["lang"] == "es" else "en",
                str(m["ts"] + timedelta(seconds=30)),
            ))
            vm_n += 1
        cur.executemany(
            """INSERT INTO voicemails (stable_id, contact_id, call_id, transcript_text, duration_seconds,
               is_noisy, language, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            voicemail_rows,
        )

        # 6. Source-count check before saving: every table must have grown by exactly the planned amount
        added = {key: count_rows(cur, table) - before[key] for key, table in TABLES.items()}
        added_contacts = count_rows(cur, "contacts") - contacts_before
        mismatches = {k: (added[k], to_add[k]) for k in to_add if added[k] != to_add[k]}
        if added_contacts != num_contacts:
            mismatches["contacts"] = (added_contacts, num_contacts)
        if mismatches:
            raise RuntimeError(f"Source count mismatch (actual, planned): {mismatches}")

        cur.execute(
            """INSERT INTO ingestion_log (source, expected_count, actual_count, status, notes)
               VALUES (?, ?, ?, 'ok', ?)""",
            (f"sample_scale_{batch_tag}", to_add["messages"], added["messages"],
             f"seed={seed}; contacts={num_contacts}; "
             + "; ".join(f"{k}_added={v}" for k, v in added.items())
             + f"; voicemails_added={len(voicemail_rows)}"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise

    totals = {key: count_rows(cur, table) for key, table in TABLES.items()}
    totals["contacts"] = count_rows(cur, "contacts")
    totals["voicemails"] = count_rows(cur, "voicemails")
    conn.close()

    if verbose:
        print(f"Scale-up complete (batch {batch_tag}, seed {seed}).")
        print(f"{'':<14}{'added':>10}{'total':>10}{'spec':>10}")
        for key in ("messages", "calls", "transcripts", "summaries"):
            print(f"{key:<14}{added[key]:>10}{totals[key]:>10}{targets[key]:>10}")
        print(f"{'contacts':<14}{num_contacts:>10}{totals['contacts']:>10}")
        print(f"{'voicemails':<14}{len(voicemail_rows):>10}{totals['voicemails']:>10}")

    return {"added": added, "voicemails_added": len(voicemail_rows), "totals": totals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Add sample data up to the spec's production volume.")
    parser.add_argument("--contacts", type=int, default=NEW_CONTACTS)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    scale_up(num_contacts=args.contacts, seed=args.seed)