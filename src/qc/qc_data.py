"""
Day 12: QC review data access.

Separated from the Streamlit UI (qc_app.py) so the actual logic — which cases need review,
and what happens when a reviewer submits a decision — is unit-testable without a browser.

A case needs review when either:
  - the classification failed validation (is_valid = 0), or
  - it was explicitly routed to review (routed_to_review = 1, e.g. low confidence)

Submitting a review writes exactly one row to human_reviews. It does not change the
classification itself — the model's output and the human's decision are both kept, so the
disagreement rate used by drift detection has something to measure.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class ReviewCase:
    classification_id: int
    contact_id: int
    contact_name: Optional[str]
    thread_id: int
    conversation: Optional[str]
    extracted_label: str
    confidence: Optional[str]
    reasoning: Optional[str]
    is_valid: bool
    validation_errors: Optional[str]
    routed_to_review: bool
    classified_at: str


def get_pending_cases(conn: sqlite3.Connection, limit: int = 50) -> List[ReviewCase]:
    rows = conn.execute(
        "SELECT cl.id, cl.contact_id, c.full_name, cl.thread_id, t.assembled_conversation, "
        "cl.extracted_label, cl.confidence, cl.reasoning, cl.is_valid, cl.validation_errors, "
        "cl.routed_to_review, cl.classified_at "
        "FROM classifications cl "
        "JOIN contacts c ON c.id = cl.contact_id "
        "JOIN threads t ON t.id = cl.thread_id "
        "WHERE (cl.is_valid = 0 OR cl.routed_to_review = 1) "
        "AND cl.id NOT IN (SELECT classification_id FROM human_reviews) "
        "ORDER BY cl.classified_at ASC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        ReviewCase(
            classification_id=r[0], contact_id=r[1], contact_name=r[2], thread_id=r[3],
            conversation=r[4], extracted_label=r[5], confidence=r[6], reasoning=r[7],
            is_valid=bool(r[8]), validation_errors=r[9], routed_to_review=bool(r[10]),
            classified_at=r[11],
        )
        for r in rows
    ]


def get_pending_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM classifications cl "
        "WHERE (cl.is_valid = 0 OR cl.routed_to_review = 1) "
        "AND cl.id NOT IN (SELECT classification_id FROM human_reviews)"
    ).fetchone()[0]


def submit_review(
    conn: sqlite3.Connection,
    classification_id: int,
    reviewer_id: str,
    human_decision: str,
    disagreement_reason: Optional[str] = None,
) -> int:
    row = conn.execute(
        "SELECT extracted_label FROM classifications WHERE id = ?", (classification_id,)
    ).fetchone()
    if row is None:
        raise ValueError("Classification %d does not exist" % classification_id)

    existing = conn.execute(
        "SELECT id FROM human_reviews WHERE classification_id = ?", (classification_id,)
    ).fetchone()
    if existing is not None:
        raise ValueError("Classification %d has already been reviewed" % classification_id)

    model_label = row[0]
    agreed = 1 if human_decision == model_label else 0

    cur = conn.execute(
        "INSERT INTO human_reviews (classification_id, reviewer_id, human_decision, "
        "agreed_with_model, disagreement_reason) VALUES (?, ?, ?, ?, ?)",
        (classification_id, reviewer_id, human_decision, agreed, disagreement_reason),
    )
    conn.commit()
    return cur.lastrowid


def get_review_stats(conn: sqlite3.Connection) -> dict:
    total_reviewed = conn.execute("SELECT COUNT(*) FROM human_reviews").fetchone()[0]
    agreed = conn.execute(
        "SELECT COUNT(*) FROM human_reviews WHERE agreed_with_model = 1"
    ).fetchone()[0]
    by_reviewer = conn.execute(
        "SELECT reviewer_id, COUNT(*) FROM human_reviews GROUP BY reviewer_id"
    ).fetchall()

    return {
        "total_reviewed": total_reviewed,
        "agreed": agreed,
        "agreement_rate": (agreed / total_reviewed) if total_reviewed else None,
        "pending": get_pending_count(conn),
        "by_reviewer": dict(by_reviewer),
    }