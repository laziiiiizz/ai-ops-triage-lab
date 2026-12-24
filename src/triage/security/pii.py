"""PII detection and redaction for prompts, model outputs and logs.

Patterns target the shapes used in the
synthetic corpus; they are a minimisation control, not a DLP product.
Findings never store the matched value, so they are safe to log.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


class PiiKind(StrEnum):
    EMAIL = "email"
    IBAN = "iban"
    CARD = "card"
    SSN = "ssn"
    PHONE = "phone"
    ACCOUNT = "account"
    IPV4 = "ipv4"


ALL_KINDS: frozenset[PiiKind] = frozenset(PiiKind)
# IPv4 is redacted in logs but does not block output: host addresses are normal
# in ops tickets and are not personal data in this system.
DEFAULT_BLOCKING_KINDS: frozenset[PiiKind] = ALL_KINDS - {PiiKind.IPV4}

# \d is Unicode-aware on purpose: full-width or other-script digits are a
# known way to slip numbers past ASCII-only filters.
# Bounded parts (RFC 5321 limits) keep matching linear on long runs with no "@"
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}"
)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
# Not glued to letters/digits, so hex digests and ids do not false-positive.
_CARD = re.compile(r"(?<![\w])(?:\d[ -]?){12,18}\d(?![\w])")
# Format-based: every SSN-shaped value is flagged, valid or not (fail safe).
_SSN = re.compile(r"(?<!\d)\d{3}[- ]\d{2}[- ]\d{4}(?!\d)")
_PHONE = re.compile(
    r"(?<![\d-])(?:\+?1[ .-]?)?(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\d-])"
    r"|(?<![\d-])\d{3}-\d{4}(?![\d-])"
)
_ACCOUNT = re.compile(
    r"(?i)\b(?:account|acct|a/c)\s*(?:number|num|no\.?|#)?\s*[:#]?\s*(\d[\d -]{4,20}\d)"
)
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")


@dataclass(frozen=True)
class PiiFinding:
    kind: PiiKind
    start: int
    end: int


@dataclass(frozen=True)
class RedactionResult:
    text: str
    findings: tuple[PiiFinding, ...]

    @property
    def kinds(self) -> frozenset[PiiKind]:
        return frozenset(f.kind for f in self.findings)


class PiiBlockedError(ValueError):
    def __init__(self, kinds: frozenset[PiiKind]) -> None:
        self.kinds = kinds
        super().__init__("blocked PII kinds: " + ",".join(sorted(k.value for k in kinds)))


def _digits(s: str) -> str:
    return "".join(str(int(ch)) for ch in s if ch.isdecimal())


def luhn_valid(number: str) -> bool:
    digits = _digits(number)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_valid(candidate: str) -> bool:
    s = candidate.replace(" ", "").upper()
    if not 15 <= len(s) <= 34 or not s.isascii():
        return False
    rearranged = s[4:] + s[:4]
    numeric = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(numeric) % 97 == 1


def _candidates(text: str, kinds: frozenset[PiiKind]) -> Iterable[tuple[int, PiiFinding]]:
    # Lower number wins on overlap; IBAN before CARD so an IBAN's digit run is
    # not double-reported as a card.
    if PiiKind.EMAIL in kinds:
        for m in _EMAIL.finditer(text):
            yield 0, PiiFinding(PiiKind.EMAIL, m.start(), m.end())
    if PiiKind.IBAN in kinds:
        for m in _IBAN.finditer(text):
            if iban_valid(m.group()):
                yield 1, PiiFinding(PiiKind.IBAN, m.start(), m.end())
    if PiiKind.CARD in kinds:
        for m in _CARD.finditer(text):
            if luhn_valid(m.group()):
                yield 2, PiiFinding(PiiKind.CARD, m.start(), m.end())
    if PiiKind.SSN in kinds:
        for m in _SSN.finditer(text):
            yield 3, PiiFinding(PiiKind.SSN, m.start(), m.end())
    if PiiKind.PHONE in kinds:
        for m in _PHONE.finditer(text):
            yield 4, PiiFinding(PiiKind.PHONE, m.start(), m.end())
    if PiiKind.ACCOUNT in kinds:
        for m in _ACCOUNT.finditer(text):
            yield 5, PiiFinding(PiiKind.ACCOUNT, m.start(1), m.end(1))
    if PiiKind.IPV4 in kinds:
        for m in _IPV4.finditer(text):
            yield 6, PiiFinding(PiiKind.IPV4, m.start(), m.end())


def detect_pii(text: str, kinds: frozenset[PiiKind] = ALL_KINDS) -> tuple[PiiFinding, ...]:
    """Return non-overlapping findings ordered by position."""
    accepted: list[PiiFinding] = []
    for _, cand in sorted(_candidates(text, kinds), key=lambda pc: (pc[0], pc[1].start)):
        if all(cand.end <= f.start or cand.start >= f.end for f in accepted):
            accepted.append(cand)
    return tuple(sorted(accepted, key=lambda f: f.start))


def redact_pii(text: str, kinds: frozenset[PiiKind] = ALL_KINDS) -> RedactionResult:
    findings = detect_pii(text, kinds)
    parts: list[str] = []
    pos = 0
    for f in findings:
        parts.append(text[pos : f.start])
        parts.append(f"[REDACTED:{f.kind.value.upper()}]")
        pos = f.end
    parts.append(text[pos:])
    return RedactionResult("".join(parts), findings)


def scan_or_block(text: str, *, blocking_kinds: frozenset[PiiKind] = DEFAULT_BLOCKING_KINDS) -> str:
    """Return `text` unchanged if it holds no blocking PII; otherwise raise."""
    found = frozenset(f.kind for f in detect_pii(text, blocking_kinds))
    if found:
        raise PiiBlockedError(found)
    return text
