import sqlite3
import json
import os
import re
import time
from pathlib import Path
from google import genai
from google.genai.errors import ServerError, ClientError
from httpx import ReadTimeout, ConnectTimeout
from dotenv import load_dotenv
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from assembly.conversation_format import flatten_conversation  # noqa: E402

load_dotenv()

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
VALID_LABELS = {"hot_lead", "nurture", "not_interested", "wrong_number"}

MODEL_NAME = "gemini-3.5-flash-lite"
PROMPT_VERSION = "p3"
RULE_VERSION = "v3"

from google.genai import types

client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY"),
    http_options=types.HttpOptions(timeout=30_000),  # 30 seconds, in milliseconds
)

MIN_SECONDS_BETWEEN_CALLS = 5
_last_call_time = [0.0]

import yaml

_RULES_CACHE = {}


def load_active_rules():
    """Load the YAML for RULE_VERSION straight from the database, not from a file on disk,
    so the prompt always matches whatever version is actually registered and traceable."""
    if RULE_VERSION in _RULES_CACHE:
        return _RULES_CACHE[RULE_VERSION]

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT rules_yaml FROM rule_versions WHERE version = ?", (RULE_VERSION,)
    ).fetchone()
    conn.close()

    if row is None:
        raise RuntimeError(
            f"Rule version '{RULE_VERSION}' is not registered in rule_versions. "
            f"Create it with create_rule_version.py before using it here."
        )

    parsed = yaml.safe_load(row[0])
    _RULES_CACHE[RULE_VERSION] = parsed
    return parsed


def build_prompt_template():
    rules = load_active_rules()
    category_lines = "\n".join(
        f"- {name}: {info['description']}" for name, info in rules["categories"].items()
    )
    guidance_parts = []
    for key in ("short_message_guidance", "voicemail_guidance"):
        text = rules.get(key, "").strip()
        if text:
            guidance_parts.append(text)
    guidance_block = ""
    if guidance_parts:
        guidance_block = "\nAdditional guidance:\n" + "\n\n".join(guidance_parts) + "\n"

    valid_labels = ", ".join(rules["categories"].keys())

    return (
        "You are classifying a real estate lead conversation into exactly one category.\n\n"
        "Categories:\n"
        f"{category_lines}\n"
        f"{guidance_block}\n"
        "Conversation (chronological order):\n"
        "{conversation_text}\n\n"
        "Respond with ONLY valid JSON, no markdown, no explanation outside the JSON, in this exact format:\n"
        f'{{{{"label": "<one of {valid_labels}>", "confidence": "<high, medium, or low>", "reasoning": "<one sentence>"}}}}\n'
    )


PROMPT_TEMPLATE = build_prompt_template()


def extract_json(text):
    if not text:
        return None
    text = re.sub(r"^```json\s*|\s*```$", "", text.strip())
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def wait_for_rate_limit():
    """Enforce a minimum gap between every API call, success or failure, since retries also burn quota."""
    elapsed = time.time() - _last_call_time[0]
    if elapsed < MIN_SECONDS_BETWEEN_CALLS:
        time.sleep(MIN_SECONDS_BETWEEN_CALLS - elapsed)
    _last_call_time[0] = time.time()


def classify_thread(conversation_text, max_retries=2):
    prompt = PROMPT_TEMPLATE.format(conversation_text=conversation_text)

    last_error = None
    for attempt in range(1, max_retries + 1):
        wait_for_rate_limit()
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
            )
            raw_output = response.text or ""

            if not raw_output.strip():
                return {
                    "raw_output": "EMPTY_MODEL_RESPONSE",
                    "extracted_label": None,
                    "confidence": None,
                    "reasoning": None,
                    "is_valid": 0,
                    "validation_errors": "Model returned an empty response",
                }

            parsed = extract_json(raw_output)
            if parsed is None:
                return {
                    "raw_output": raw_output,
                    "extracted_label": None,
                    "confidence": None,
                    "reasoning": None,
                    "is_valid": 0,
                    "validation_errors": "Could not parse JSON from model output",
                }

            label = parsed.get("label")
            confidence = parsed.get("confidence")
            reasoning = parsed.get("reasoning")

            errors = []
            if label not in VALID_LABELS:
                errors.append(f"Invalid label: {label}")
            if confidence not in {"high", "medium", "low"}:
                errors.append(f"Invalid confidence: {confidence}")
            if not reasoning:
                errors.append("Missing reasoning")

            needs_review = confidence == "low"

            return {
                "raw_output": raw_output,
                "extracted_label": label,
                "confidence": confidence,
                "reasoning": reasoning,
                "is_valid": 0 if errors else 1,
                "validation_errors": "; ".join(errors) if errors else None,
                "needs_review": needs_review,
            }

        except (ServerError, ReadTimeout, ConnectTimeout) as e:
            last_error = e
            wait = 10 * attempt
            print(f"  Transient server error or timeout (attempt {attempt}/{max_retries}), waiting {wait}s...")
            time.sleep(wait)
            _last_call_time[0] = time.time()

        except ClientError as e:
            last_error = e
            if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                wait = 30
                print(f"  Rate limit hit (attempt {attempt}/{max_retries}), waiting {wait}s...")
                time.sleep(wait)
                _last_call_time[0] = time.time()
            else:
                return {
                    "raw_output": None,
                    "extracted_label": None,
                    "confidence": None,
                    "reasoning": None,
                    "is_valid": 0,
                    "validation_errors": f"API failed after {max_retries} attempts: {last_error}",
                    "api_exhausted": True,
                }

    return {
        "raw_output": None,
        "extracted_label": None,
        "confidence": None,
        "reasoning": None,
        "is_valid": 0,
        "validation_errors": f"API failed after {max_retries} attempts: {last_error}",
    }


def run_classification(limit=None):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    row = cur.execute("SELECT id FROM rule_versions WHERE version = ?", (RULE_VERSION,)).fetchone()
    if row is None:
        raise RuntimeError(f"Rule version '{RULE_VERSION}' not found. Load it before classifying.")
    rule_version_id = row[0]

    query = """SELECT id, contact_id, assembled_conversation FROM threads
               WHERE (message_count > 0 OR has_transcript = 1)
               AND id NOT IN (SELECT thread_id FROM classifications)"""
    if limit:
        query += f" LIMIT {int(limit)}"
    threads = cur.execute(query).fetchall()

    classified = 0
    valid_count = 0
    invalid_count = 0

    for thread_id, contact_id, conversation_json in threads:
        events = json.loads(conversation_json)
        conversation_text = flatten_conversation(events)

        if not conversation_text.strip():
            continue

        result = classify_thread(conversation_text)

        cur.execute(
            """INSERT OR REPLACE INTO classifications
               (thread_id, contact_id, rule_version_id, model_name, prompt_version, raw_model_output,
                extracted_label, confidence, reasoning, is_valid, validation_errors, routed_to_review)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                thread_id,
                contact_id,
                rule_version_id,
                MODEL_NAME,
                PROMPT_VERSION,
                result["raw_output"] or "NO_RESPONSE_API_FAILURE",
                result["extracted_label"] or "UNKNOWN",
                result["confidence"],
                result["reasoning"],
                result["is_valid"],
                result["validation_errors"],
                1 if (not result["is_valid"] or result.get("needs_review")) else 0,
            ),
        )

        classified += 1
        if result["is_valid"]:
            valid_count += 1
        else:
            invalid_count += 1

        if classified % 5 == 0:
            conn.commit()
            print(f"Classified {classified} threads...")

    conn.commit()
    conn.close()
    print(f"Done. {classified} threads classified. {valid_count} valid, {invalid_count} invalid (routed to review).")


if __name__ == "__main__":
    run_classification(limit=400)