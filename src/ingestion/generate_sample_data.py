import sqlite3
import random
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from faker import Faker

faker_en = Faker("en_US")
faker_es = Faker("es_MX")

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"

NUM_CONTACTS = 3000
CATEGORIES = ["hot_lead", "nurture", "not_interested", "wrong_number"]

HOT_LEAD_MSGS = [
    "Yes I'm very interested, when can I see the property?",
    "Can we schedule a tour this weekend?",
    "What's the asking price, I want to move fast on this.",
    "I'm ready to make an offer, call me today.",
]
NURTURE_MSGS = [
    "Still thinking about it, maybe in a few months.",
    "Can you send more listings like this one?",
    "Not ready yet but keep me posted.",
    "I'm comparing a few options right now.",
]
NOT_INTERESTED_MSGS = [
    "Please stop contacting me, not interested.",
    "We already bought a house, thanks anyway.",
    "Remove me from your list.",
    "No longer looking, please don't follow up.",
]
WRONG_NUMBER_MSGS = [
    "Who is this? You have the wrong number.",
    "I never inquired about any property.",
    "Sorry, this isn't the right number for that.",
]

ES_HOT_LEAD = ["Si, estoy muy interesado, cuando puedo ver la propiedad?", "Quiero hacer una oferta pronto."]
ES_NURTURE = ["Todavia lo estoy pensando, tal vez despues.", "Enviame mas opciones por favor."]

NOISY_TRANSCRIPT_FRAGMENTS = [
    "uh yeah so like I was uh calling about the [inaudible] property on uh",
    "[crosstalk] no I don't think that's uh right the price was [inaudible]",
    "hello uh hello can you [static] hear me I wanted to ask about",
]

VOICEMAIL_TEMPLATES = [
    "Hi this is {name}, calling about the property listing, please call me back.",
    "Hey it's {name} again, just following up on my earlier message.",
    "This is {name}, I missed your call, try me back whenever.",
]


def get_msgs_for_category(cat, lang):
    if lang == "es":
        pool = ES_HOT_LEAD if cat == "hot_lead" else ES_NURTURE
        return random.choice(pool)
    pool = {
        "hot_lead": HOT_LEAD_MSGS,
        "nurture": NURTURE_MSGS,
        "not_interested": NOT_INTERESTED_MSGS,
        "wrong_number": WRONG_NUMBER_MSGS,
    }[cat]
    return random.choice(pool)


def random_timestamp(days_back=90):
    return datetime.now() - timedelta(
        days=random.randint(0, days_back),
        hours=random.randint(0, 23),
        minutes=random.randint(0, 59),
    )


def generate():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    existing = cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    if existing > 0:
        conn.close()
        raise RuntimeError(
            f"Database already has {existing} contacts. This original generator only runs on an "
            f"empty database. Use the scale-up script to add data."
        )

    for i in range(NUM_CONTACTS):
        lang = "es" if random.random() < 0.15 else "en"
        generator = faker_es if lang == "es" else faker_en
        category = random.choice(CATEGORIES)

        contact_stable_id = f"contact_{uuid.uuid4().hex[:12]}"
        phone = generator.phone_number()
        name = generator.name()

        cur.execute(
            """INSERT INTO contacts (stable_id, phone_number, email, full_name, language)
               VALUES (?, ?, ?, ?, ?)""",
            (contact_stable_id, phone, generator.email(), name, lang),
        )
        contact_id = cur.lastrowid

        # 1 to 4 inbound SMS messages per contact
        num_msgs = random.randint(1, 4)
        for _ in range(num_msgs):
            body = get_msgs_for_category(category, lang)
            is_noisy = 1 if random.random() < 0.05 else 0
            cur.execute(
                """INSERT INTO messages (stable_id, contact_id, direction, body, language, is_noisy, received_at)
                   VALUES (?, ?, 'inbound', ?, ?, ?, ?)""",
                (f"msg_{uuid.uuid4().hex[:12]}", contact_id, body, lang, is_noisy, random_timestamp()),
            )

        # 60% chance of an associated call
        if random.random() < 0.6:
            call_stable_id = f"call_{uuid.uuid4().hex[:12]}"
            duration = random.randint(30, 600)
            cur.execute(
                """INSERT INTO calls (stable_id, contact_id, direction, duration_seconds, status, called_at)
                   VALUES (?, ?, 'inbound', ?, 'completed', ?)""",
                (call_stable_id, contact_id, duration, random_timestamp()),
            )
            call_id = cur.lastrowid

            is_noisy_transcript = 1 if random.random() < 0.2 else 0
            if is_noisy_transcript:
                raw_text = " ".join(random.choices(NOISY_TRANSCRIPT_FRAGMENTS, k=random.randint(2, 4)))
            else:
                raw_text = get_msgs_for_category(category, lang) + " " + get_msgs_for_category(category, lang)

            cur.execute(
                """INSERT INTO transcripts (call_id, raw_text, is_noisy, language)
                   VALUES (?, ?, ?, ?)""",
                (call_id, raw_text, is_noisy_transcript, lang),
            )

            cur.execute(
                """INSERT INTO call_summaries (call_id, summary_text)
                   VALUES (?, ?)""",
                (call_id, f"Caller discussed a property inquiry. Sentiment consistent with {category.replace('_', ' ')}."),
            )

            # 25% chance this call resulted in a voicemail instead of being answered
            if random.random() < 0.25:
                vm_text = random.choice(VOICEMAIL_TEMPLATES).format(name=name)
                is_noisy_vm = 1 if random.random() < 0.15 else 0
                cur.execute(
                    """INSERT INTO voicemails (stable_id, contact_id, call_id, transcript_text, duration_seconds, is_noisy, language, received_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"vm_{uuid.uuid4().hex[:12]}",
                        contact_id,
                        call_id,
                        vm_text,
                        random.randint(10, 60),
                        is_noisy_vm,
                        lang,
                        random_timestamp(),
                    ),
                )

        # log expected category as a code comment via contacts table extension isn't in schema,
        # so store it temporarily in rulings directly for a subset (curated later)
        if i < 400:
            cur.execute(
                """INSERT INTO rulings (contact_id, thread_id, expected_classification, notes)
                   VALUES (?, ?, ?, ?)""",
                (contact_id, f"thread_{contact_stable_id}", category, "Auto-seeded from sample generation, review before use as ground truth."),
            )

        if (i + 1) % 500 == 0:
            print(f"Generated {i + 1}/{NUM_CONTACTS} contacts...")

    conn.commit()

    # Ingestion log entry
    counts = cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    cur.execute(
        """INSERT INTO ingestion_log (source, expected_count, actual_count, status, notes)
           VALUES ('sample_generator', ?, ?, 'ok', 'Initial sample dataset generation')""",
        (NUM_CONTACTS, counts),
    )
    conn.commit()
    conn.close()
    print(f"Done. {counts} contacts generated.")


if __name__ == "__main__":
    generate()