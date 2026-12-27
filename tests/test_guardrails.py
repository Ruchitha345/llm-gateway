"""Guardrails: PII patterns (including Devanagari digits and Hinglish cues), entity fingerprints, blocked
topics,
JSON-schema output validation and the request-side redaction of messages."""

import pytest

from app.guardrails import (
    entity_fingerprint,
    find_blocked_topic,
    redact_messages,
    redact_text,
    schema_error,
)


@pytest.mark.parametrize(
    "text, label, leaked",
    [
        ("Call me on +91 98765 43210 today", "PHONE", "98765"),
        ("Call me on +91-98765-43210 today", "PHONE", "98765"),
        ("Call me on 9876543210 today", "PHONE", "9876543210"),
        ("Call 98765-43210", "PHONE", "98765"),
        ("Write to ruchitha.k@example.co.in please", "EMAIL", "ruchitha"),
        ("Aadhaar 2345 6789 0123 on file", "AADHAAR", "2345"),
        ("Aadhaar 234567890123 on file", "AADHAAR", "234567890123"),
        ("PAN is ABCDE1234F, thanks", "PAN", "ABCDE1234F"),
    ],
)
def test_each_pattern_is_redacted(text, label, leaked):
    result = redact_text(text)
    assert leaked not in result.text
    assert f"[{label}_REDACTED]" in result.text
    assert label in result.found


def test_devanagari_digits_are_normalised_and_redacted():
    result = redact_text("मेरा नंबर ९८७६५४३२१० है")
    assert "9876543210" not in result.text
    assert "९८७६५४३२१०" not in result.text
    assert "[PHONE_REDACTED]" in result.text or "[NUMBER_REDACTED]" in result.text


def test_devanagari_phone_with_spaces_and_hindi_cue_is_redacted():
    result = redact_text("मेरा फ़ोन नंबर ९८७६ ५४३२ १० है")
    assert "9876" not in result.text
    assert result.found


def test_hindi_cue_catches_a_nonstandard_number():
    result = redact_text("मेरा नंबर 12345678 है")
    assert "12345678" not in result.text
    assert "NUMBER" in result.found


def test_english_cue_catches_a_nonstandard_number():
    result = redact_text("my mobile number is 1234 5678")
    assert "1234 5678" not in result.text


def test_ordinary_numbers_and_order_ids_are_kept():
    result = redact_text("ORD-123456 for 1200 INR, delivered 3 days ago")
    assert "ORD-123456" in result.text
    assert "1200" in result.text
    assert result.found == ()


def test_entity_fingerprint_changes_when_an_order_number_changes():
    assert entity_fingerprint("refund ORD-123") != entity_fingerprint("refund ORD-124")
    assert entity_fingerprint("refund ORD-123") == entity_fingerprint("refund ORD-123")


def test_entity_fingerprint_treats_devanagari_digits_like_ascii():
    assert entity_fingerprint("मेरा ऑर्डर ५००० INR") == entity_fingerprint("मेरा ऑर्डर 5000 INR")


def test_entity_fingerprint_ignores_wording_changes():
    assert entity_fingerprint("please refund ORD-9 for 800") == entity_fingerprint(
        "refund order ORD-9, 800 please"
    )


def test_blocked_topics_match_whole_words_only():
    assert find_blocked_topic("I want to bet on cricket", ["bet"]) == "bet"
    assert find_blocked_topic("the alphabet song", ["bet"]) is None
    assert find_blocked_topic("anything goes", []) is None


SCHEMA = {
    "type": "object",
    "properties": {"decision": {"enum": ["approve", "escalate", "reject"]}},
    "required": ["decision"],
    "additionalProperties": False,
}


def test_schema_accepts_valid_json():
    assert schema_error('{"decision": "approve"}', SCHEMA) is None


def test_schema_accepts_json_inside_a_code_fence():
    assert schema_error('```json\n{"decision": "reject"}\n```', SCHEMA) is None


def test_schema_reports_invalid_enum_value():
    assert schema_error('{"decision": "maybe"}', SCHEMA) is not None


def test_schema_reports_non_json():
    assert "not valid JSON" in schema_error("Sure! Here you go", SCHEMA)


def test_request_messages_are_redacted_including_tool_arguments():
    messages = [
        {"role": "user", "content": "My phone is 98765 43210"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "notify_customer",
                        "arguments": '{"message": "call 9876543210"}',
                    },
                }
            ],
        },
    ]
    cleaned, found = redact_messages(messages)
    assert "98765" not in cleaned[0]["content"]
    assert "9876543210" not in cleaned[1]["tool_calls"][0]["function"]["arguments"]
    assert "PHONE" in found
    assert messages[0]["content"] == "My phone is 98765 43210"  # the caller's list is not mutated


def test_repair_prompt_is_one_correctly_spaced_sentence():
    from app.guardrails import repair_messages

    turns = repair_messages([{"role": "user", "content": "x"}], "bad", "missing key")
    text = turns[-1]["content"]
    assert "matches the schema." in text
    assert text.startswith("Your reply failed validation: missing key.")


def test_hindi_text_is_redacted():
    from app.guardrails import redact_text

    cases = {
        "मेरा फ़ोन नंबर ९८७६५ ४३२१० है": "PHONE",
        "मेरा मोबाइल ९८७६५४३२१० है": "PHONE",
        "आधार नंबर 1234 5678 9012 है": "NUMBER",
        "मेरा ईमेल रवि@example.com है": "EMAIL",
        "मेरा पैन ABCDE1234F है": "PAN",
    }
    for text, label in cases.items():
        result = redact_text(text)
        assert label in result.found, (text, result)
        assert "९८७६" not in result.text and "rav" not in result.text
