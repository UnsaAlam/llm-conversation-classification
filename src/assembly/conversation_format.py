"""
Single definition of how an assembled thread is rendered as classifier input.

- Inbound SMS keeps the exact '[SMS]' label used by prompt p1, so existing inputs do not change.
- Outbound SMS (sent by us) is labeled separately, so the classifier never mistakes our
  follow-ups for the customer speaking.
- Call summaries are model-generated paraphrase, not source data. They are stored in the
  thread but deliberately NOT rendered here. Using them as classifier context would be a
  classification change and must go through the regression suite first.
"""


def flatten_conversation(events):
    lines = []
    for e in events:
        if e["type"] == "message":
            if e.get("direction", "inbound") == "outbound":
                lines.append(f"[SMS SENT BY AGENT] {e['content']}")
            else:
                lines.append(f"[SMS] {e['content']}")
        elif e["type"] == "call":
            if e.get("transcript"):
                lines.append(f"[CALL TRANSCRIPT] {e['transcript']['content']}")
            if e.get("voicemail"):
                lines.append(f"[VOICEMAIL] {e['voicemail']['content']}")
            if not e.get("transcript") and not e.get("voicemail"):
                lines.append("[CALL] (no transcript or voicemail available)")
    return "\n".join(lines)