"""
Syncs a classification result to the Monday.com CRM board.

This is the missing link between Day 10 (the Monday.com client) and Day 11 (the follow-up
engine): every time a contact is classified, this module maps the classification to a Lead
Status and Pipeline Stage, and writes it to the CRM through the write-gated upsert_lead().

Classification -> CRM mapping:
  hot_lead        -> Lead Status "Hot Lead",        Pipeline Stage "Active"
  nurture         -> Lead Status "Nurture",         Pipeline Stage "Qualifying"
  not_interested  -> Lead Status "Not Interested",  Pipeline Stage "Closed"
  wrong_number    -> Lead Status "Wrong Number",    Pipeline Stage "Closed"
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Optional

logger = logging.getLogger("crm_sync")

CLASSIFICATION_TO_CRM = {
    "hot_lead": ("Hot Lead", "Active"),
    "nurture": ("Nurture", "Qualifying"),
    "not_interested": ("Not Interested", "Closed"),
    "wrong_number": ("Wrong Number", "Closed"),
}


def sync_classification_to_crm(
    monday_client,
    conn: sqlite3.Connection,
    contact_id: int,
    contact_stable_id: str,
    contact_name: str,
    phone_number: Optional[str],
    classification: str,
    classified_date: Optional[str] = None,
):
    """
    Writes the classification result to Monday.com.

    Returns the WriteResult from upsert_lead(), or None if the classification does not
    map to a known CRM status (in which case nothing is written and this is logged).
    """
    mapping = CLASSIFICATION_TO_CRM.get(classification)
    if mapping is None:
        logger.warning(
            "No CRM mapping for classification '%s' on contact %d — skipping CRM sync",
            classification, contact_id)
        return None

    lead_status, pipeline_stage = mapping

    result = monday_client.upsert_lead(
        contact_stable_id=contact_stable_id,
        item_name=contact_name,
        classification=classification,
        lead_status=lead_status,
        pipeline_stage=pipeline_stage,
        phone_number=phone_number,
        classified_date=classified_date,
        db_conn=conn,
    )

    if result.skipped:
        logger.info("CRM already up to date for contact %d (%s)", contact_id, contact_stable_id)
    else:
        logger.info(
            "CRM synced for contact %d (%s): %s / %s",
            contact_id, contact_stable_id, lead_status, pipeline_stage)

    return result