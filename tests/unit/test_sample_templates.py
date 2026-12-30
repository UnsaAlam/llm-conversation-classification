import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ingestion.sample_templates import (  # noqa: E402
    CATEGORIES, TEMPLATES, templates_for, summarize_call, add_sms_noise, contains_label_leak,
)


def test_every_category_has_english_and_spanish_templates():
    for lang in ("en", "es"):
        for category in CATEGORIES:
            assert templates_for(lang, category), f"No {lang} templates for {category}"


def test_no_summary_clause_names_a_category():
    for lang in TEMPLATES.values():
        for pool in lang.values():
            for _, clause in pool:
                assert not contains_label_leak(clause), f"Clause leaks a label: {clause}"


def test_summary_of_every_template_is_specific_and_never_leaks():
    for lang in ("en", "es"):
        for category in CATEGORIES:
            for text in templates_for(lang, category):
                summary = summarize_call(text)
                assert not contains_label_leak(summary), f"Summary leaks a label: {summary}"
                assert summary != "Caller discussed a property inquiry.", f"No clause matched: {text}"


def test_noisy_transcript_summary_says_unclear():
    summary = summarize_call("hello uh hello can you [static] hear me I wanted to ask about")
    assert "unclear" in summary


def test_empty_transcript_summary():
    assert summarize_call(None) == "Call connected but no conversation was captured."


def test_old_category_summary_is_detected_as_leak():
    assert contains_label_leak("Caller discussed a property inquiry. Sentiment consistent with hot lead.")


def test_sms_noise_changes_text_and_keeps_it_non_empty():
    rng = random.Random(7)
    original = "Can we schedule a tour this weekend?"
    noisy = add_sms_noise(original, rng)
    assert noisy
    assert noisy != original