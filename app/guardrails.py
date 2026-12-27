"""Guardrails: PII redaction, request entity fingerprints, blocked topics and JSON output checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator

# Devanagari digits (०-९) are normalised first, so a Hindi-typed number is caught by the same regexes.
DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# Order matters: Aadhaar (12 digits) must run before the 10-digit mobile pattern.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"[^\s@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),  # local part may be Devanagari
    ("AADHAAR", re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\d)")),
)

# Hindi and English words that announce a number. A digit run near one of these is redacted
# even when it is not in a standard format, e.g. "मेरा फ़ोन नंबर 98 7654 3210" or "aadhaar: 1234 5678 9012 3".
CUE_WORDS = (
    "phone",
    "mobile",
    "number",
    "contact",
    "aadhaar",
    "aadhar",
    "फोन",
    "फ़ोन",
    "मोबाइल",
    "नंबर",
    "नम्बर",
    "आधार",
    "संपर्क",
)
_CUE_WINDOW_CHARS = 40
_DIGIT_RUN = re.compile(r"(?<!\d)\d(?:[ -]?\d){7,13}(?!\d)")

# Entities are extracted from the RAW text, before redaction, and only a hash is kept.
_ENTITY = re.compile(
    r"[a-z]{2,}[-_]?\d[\w-]*"  # IDs such as ord-124 or inv_9
    r"|\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}"  # dates such as 12/05/2026
    r"|\d+(?:[.,]\d+)?"  # numbers and amounts
)


@dataclass(frozen=True)
class Redaction:
    text: str
    found: tuple[str, ...]  # labels only, never the values


def redact_text(raw: str) -> Redaction:
    text = raw.translate(DEVANAGARI_DIGITS)
    found: list[str] = []
    for label, pattern in _PATTERNS:
        text = pattern.sub(_replacer(label, found), text)
    text = _redact_cued_numbers(text, found)
    return Redaction(text=text, found=tuple(sorted(set(found))))


def _replacer(label: str, found: list[str]):
    def _sub(_match: re.Match[str]) -> str:
        found.append(label)
        return f"[{label}_REDACTED]"

    return _sub


def _redact_cued_numbers(text: str, found: list[str]) -> str:
    lowered = text.lower()

    def _sub(match: re.Match[str]) -> str:
        window = lowered[max(0, match.start() - _CUE_WINDOW_CHARS) : match.start()]
        if any(cue in window for cue in CUE_WORDS):
            found.append("NUMBER")
            return "[NUMBER_REDACTED]"
        return match.group(0)

    return _DIGIT_RUN.sub(_sub, text)


def entity_fingerprint(raw: str) -> str:
    """Hash of the sorted numbers, IDs and dates in a prompt. Only the hash is ever stored."""
    normalized = raw.translate(DEVANAGARI_DIGITS).lower()
    entities = sorted({m.group(0) for m in _ENTITY.finditer(normalized)})
    return hashlib.sha256(json.dumps(entities).encode("utf-8")).hexdigest()


def find_blocked_topic(raw: str, topics: Sequence[str]) -> str | None:
    lowered = raw.lower()
    for topic in topics:
        needle = topic.strip().lower()
        if needle and re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", lowered):
            return topic
    return None


def _content_texts(message: dict[str, Any]) -> list[str]:
    texts = []
    if isinstance(message.get("content"), str):
        texts.append(message["content"])
    for call in message.get("tool_calls") or []:
        arguments = (call.get("function") or {}).get("arguments")
        if isinstance(arguments, str):
            texts.append(arguments)
    return texts


def message_text(messages: Sequence[dict[str, Any]]) -> str:
    return "\n".join(text for message in messages for text in _content_texts(message))


def redact_messages(
    messages: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """Return copies of the messages with PII removed, plus the PII labels that were found."""
    found: list[str] = []
    cleaned: list[dict[str, Any]] = []
    for message in messages:
        copy = dict(message)
        if isinstance(copy.get("content"), str):
            result = redact_text(copy["content"])
            copy["content"] = result.text
            found.extend(result.found)
        if copy.get("tool_calls"):
            calls = []
            for call in copy["tool_calls"]:
                call = dict(call)
                function = dict(call.get("function") or {})
                if isinstance(function.get("arguments"), str):
                    result = redact_text(function["arguments"])
                    function["arguments"] = result.text
                    found.extend(result.found)
                call["function"] = function
                calls.append(call)
            copy["tool_calls"] = calls
        cleaned.append(copy)
    return cleaned, tuple(sorted(set(found)))


def schema_error(content: str, schema: dict[str, Any]) -> str | None:
    """Return None when the model output is valid JSON for the schema, else a short reason."""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        value = json.loads(text)
    except ValueError as exc:
        return f"output is not valid JSON ({exc.msg})"
    error = next(iter(Draft202012Validator(schema).iter_errors(value)), None)
    return None if error is None else error.message


def repair_messages(messages: Sequence[dict[str, Any]], bad_output: str, error: str) -> list[dict[str, Any]]:
    """The single automatic repair turn: show the model its own reply and the validation error."""
    return [
        *messages,
        {"role": "assistant", "content": bad_output},
        {
            "role": "user",
            "content": f"Your reply failed validation: {error}. "
            "Reply again with only JSON that matches the schema.",
        },
    ]
