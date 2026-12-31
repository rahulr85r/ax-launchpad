# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Redaction of secrets and common sensitive patterns from text evidence and judge input."""

from __future__ import annotations

import re
import threading

_lock = threading.Lock()
_secrets: set[str] = set()
_digit_secrets: dict[str, re.Pattern[str]] = {}
_extra: list[re.Pattern[str]] = []

# Card-like digit runs (13-19 digits, optional separators) are checked with Luhn; SSNs by shape.
_CARD_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")


def _variants(value: str) -> set[str]:
    """The ways a secret shows up in URLs, HTML and JSON (e.g. a password typed into a GET form)."""
    from html import escape
    from json import dumps
    from urllib.parse import quote, quote_plus

    out = {value, quote(value, safe=""), quote_plus(value), escape(value), dumps(value)[1:-1]}
    out |= {v.lower() for v in list(out) if "%" in v}  # %2f vs %2F
    return {v for v in out if len(v) >= 4}


def register_secret(value: str) -> None:
    if value and len(value) >= 4:
        with _lock:
            _secrets.update(_variants(value))
            digits = re.sub(r"[\s\-.]", "", value)
            if digits.isdigit() and len(digits) >= 6:
                # also catch re-formatted copies: 000123454821 -> "0001 2345 4821", "0001-2345-4821"
                _digit_secrets[value] = re.compile(r"(?<!\d)" + r"[\s\-.]{0,3}".join(digits) + r"(?!\d)")


def add_patterns(patterns: list[str]) -> None:
    with _lock:
        for p in patterns:
            _extra.append(re.compile(p))


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact(text: str | None) -> str:
    if not text:
        return text or ""
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
        digit_pats = list(_digit_secrets.values())
        extra = list(_extra)
    for s in secrets:
        text = text.replace(s, "[REDACTED-SECRET]")
    for pat in digit_pats:
        text = pat.sub("[REDACTED-SECRET]", text)

    def _card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[REDACTED-CARD]" if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)

    text = _CARD_RE.sub(_card, text)
    text = _SSN_RE.sub("[REDACTED-SSN]", text)
    for pat in extra:
        text = pat.sub("[REDACTED]", text)
    return text


def clear_registered_secrets() -> None:
    with _lock:
        _secrets.clear()
        _digit_secrets.clear()
