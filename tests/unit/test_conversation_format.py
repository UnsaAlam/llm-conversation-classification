import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from assembly.conversation_format import flatten_conversation  # noqa: E402


def test_old_events_without_direction_render_exactly_as_before():
    events = [{"type": "message", "content": "Can we tour this weekend?"}]
    assert flatten_conversation(events) == "[SMS] Can we tour this weekend?"


def test_inbound_message_renders_as_sms():
    events = [{"type": "message", "direction": "inbound", "content": "Hello"}]
    assert flatten_conversation(events) == "[SMS] Hello"


def test_outbound_message_is_labeled_as_agent():
    events = [{"type": "message", "direction": "outbound", "content": "Following up on the listing"}]
    assert flatten_conversation(events) == "[SMS SENT BY AGENT] Following up on the listing"


def test_call_summary_is_never_rendered():
    events = [{
        "type": "call",
        "transcript": {"content": "I want to make an offer"},
        "voicemail": None,
        "summary": {"content": "Sentiment consistent with hot lead", "source": "model_generated"},
    }]
    rendered = flatten_conversation(events)
    assert "I want to make an offer" in rendered
    assert "Sentiment consistent" not in rendered