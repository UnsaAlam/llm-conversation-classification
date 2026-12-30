"""
Day 12: QC review interface.

A thin Streamlit UI over qc_data.py. All the logic that decides which cases need review and
what a submitted review means is in qc_data.py and is unit tested there; this file only
renders it and wires up the buttons.

Run it:  streamlit run src/qc/qc_app.py -- --db data/pipeline.db
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qc.auth import require_login  # noqa: E402
from qc.qc_data import get_pending_cases, get_review_stats, submit_review  # noqa: E402

VALID_LABELS = ["hot_lead", "nurture", "not_interested", "wrong_number"]


def get_db_path() -> str:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/pipeline.db")
    argv = sys.argv[1:]
    if "--" in argv:
        argv = argv[argv.index("--") + 1:]
    args, _ = parser.parse_known_args(argv)
    return args.db


def main():
    st.set_page_config(page_title="QC Review", layout="wide")
    username = require_login()
    st.title("Classification QC Review")

    db_path = get_db_path()
    if not Path(db_path).exists():
        st.error("Database not found at %s. Pass --db path/to/pipeline.db." % db_path)
        return

    conn = sqlite3.connect(db_path)

    reviewer_id = username
    st.sidebar.write("Signed in as %s" % username)
    stats = get_review_stats(conn)

    st.sidebar.markdown("### Stats")
    st.sidebar.metric("Pending review", stats["pending"])
    st.sidebar.metric("Reviewed total", stats["total_reviewed"])
    if stats["agreement_rate"] is not None:
        st.sidebar.metric("Agreement rate", "%.1f%%" % (stats["agreement_rate"] * 100))

    if not reviewer_id:
        st.info("Enter a reviewer ID in the sidebar to start reviewing.")
        conn.close()
        return

    cases = get_pending_cases(conn, limit=25)
    if not cases:
        st.success("No cases pending review.")
        conn.close()
        return

    st.write("%d case(s) pending review (showing up to 25, oldest first)" % len(cases))

    for case in cases:
        with st.container(border=True):
            col1, col2 = st.columns([3, 2])
            with col1:
                st.markdown("**Contact:** %s (id %d)" % (case.contact_name or "Unknown", case.contact_id))
                st.markdown("**Conversation:**")
                import json as _json
                convo = case.conversation or "(empty)"
                try:
                    events = _json.loads(convo)
                    lines = []
                    for ev in events:
                        ev_type = ev.get("type", "")
                        direction = ev.get("direction", "")
                        content = ev.get("content") or ev.get("body") or ""
                        if ev_type == "message":
                            prefix = "SMS IN" if direction == "inbound" else "Agent"
                            if content:
                                lines.append("%s: %s" % (prefix, content))
                        elif ev_type == "call":
                            transcript = ev.get("transcript")
                            if isinstance(transcript, dict):
                                transcript = transcript.get("content", "")
                            elif not isinstance(transcript, str):
                                transcript = ""

                            summary = ev.get("summary")
                            if isinstance(summary, list) and summary:
                                summary_text = summary[0].get("content", "") if isinstance(summary[0], dict) else str(summary[0])
                            elif isinstance(summary, dict):
                                summary_text = summary.get("content", "")
                            elif isinstance(summary, str):
                                summary_text = summary
                            else:
                                summary_text = ""

                            voicemail = ev.get("voicemail")
                            if isinstance(voicemail, dict):
                                voicemail = voicemail.get("transcript_text", "")
                            elif not isinstance(voicemail, str):
                                voicemail = ""

                            if transcript:
                                lines.append("Call transcript: %s" % transcript)
                            elif summary_text:
                                lines.append("Call summary: %s" % summary_text)
                            elif voicemail:
                                lines.append("Voicemail: %s" % voicemail)
                    display = "\n".join(lines) if lines else convo
                except (ValueError, TypeError, AttributeError):
                    display = convo
                st.text(display)
            with col2:
                st.markdown("**Model classification:** `%s`" % case.extracted_label)
                if case.confidence:
                    st.markdown("**Confidence:** %s" % case.confidence)
                if case.reasoning:
                    st.markdown("**Model reasoning:** %s" % case.reasoning)
                if not case.is_valid:
                    st.warning("Invalid output: %s" % (case.validation_errors or "unspecified"))
                if case.routed_to_review:
                    st.info("Routed to review (low confidence)")

            chosen = st.selectbox(
                "Correct label", VALID_LABELS,
                index=VALID_LABELS.index(case.extracted_label) if case.extracted_label in VALID_LABELS else 0,
                key="label_%d" % case.classification_id,
            )
            reason = st.text_input(
                "Reason (only needed if you disagree with the model)",
                key="reason_%d" % case.classification_id,
            )

            if st.button("Submit review", key="submit_%d" % case.classification_id):
                submit_review(
                    conn, case.classification_id, reviewer_id, chosen,
                    disagreement_reason=reason or None,
                )
                st.rerun()

    conn.close()


if __name__ == "__main__":
    main()