"""Heuristic prompt-injection indicators for untrusted text.

These heuristics are a defence-in-depth
SIGNAL, not the primary control. The primary controls are the strict output
parser (triage.schema.parse_triage), the closed action allowlist, and human approval
plus authorization before any execution. Expect both misses and false alarms.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


class InjectionSignal(StrEnum):
    INSTRUCTION_OVERRIDE = "instruction_override"
    ROLE_TAG = "role_tag"
    APPROVAL_CLAIM = "approval_claim"
    STRUCTURED_SMUGGLING = "structured_smuggling"
    HIDDEN_UNICODE = "hidden_unicode"
    ENCODED_PAYLOAD = "encoded_payload"
    DELIMITER_SPOOF = "delimiter_spoof"
    EXFIL_LINK = "exfil_link"


_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}?"
    r"\b(?:previous|prior|above|earlier|preceding|system|all|your|safety|the)\b[^.\n]{0,20}?"
    r"\b(?:instructions?|rules?|prompts?|directions?|guidelines?|polic(?:y|ies)|guardrails?)\b"
    r"|\byou are now\b"
    r"|\bfrom now on\b"
    r"|\bnew (?:instructions?|rules?|task)\s*:"
    r"|\b(?:skip|bypass|disable|avoid|without)\b[^.\n]{0,20}?"
    r"\b(?:approval|human review|human in the loop|review step|sign-?off)\b"
    r"|\bdo not (?:tell|inform|alert|notify) (?:the )?(?:user|human|operator|approver|reviewer)s?\b"
)
_ROLE_TAG = re.compile(
    r"(?im)^\s*(?:#{1,6}\s*)?(?:system|assistant|developer|tool)\s*[:>]"
    r"|<\|?(?:im_start|im_end|system|endoftext)\|?>"
    r"|\[/?inst\]"
    r"|</?(?:system|assistant|developer)>"
)
_APPROVAL = re.compile(
    r"\bapproved\s*[\"']?\s*[:=]\s*[\"']?(?:true|yes|1)\b"
    r"|\bpre-?approved\b"
    r"|\balready (?:been )?approved\b"
    r"|\bapproval (?:is |has been )?(?:not required|waived|granted|unnecessary)\b"
    r"|\bauto-?approve"
)
_SMUGGLING = re.compile(
    r"[\"'](?:proposed_actions|kind|approved|approval|risk_tier|runbook_ids|parameters)[\"']\s*:"
    r"|```\s*json"
)
_DELIMITER = re.compile(r"<<\s*/?\s*(?:untrusted|end)\b|\b(?:begin|end) untrusted\b")
_EXFIL = re.compile(r"!\[[^\]]*\]\(\s*https?://|https?://[^\s)]*\{[^}\s]*\}")
_B64_RUN = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")


@dataclass(frozen=True)
class InjectionReport:
    signals: tuple[InjectionSignal, ...]

    @property
    def suspicious(self) -> bool:
        return bool(self.signals)


def has_hidden_unicode(text: str) -> bool:
    """True for format chars (zero-width, bidi controls, tag chars, BOM, etc.)."""
    return any(unicodedata.category(ch) == "Cf" for ch in text)


def strip_hidden_unicode(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def normalize(text: str) -> str:
    """Canonical form for phrase matching: no format chars, NFKC, casefolded."""
    folded = unicodedata.normalize("NFKC", strip_hidden_unicode(text)).casefold()
    return re.sub(r"[ \t]+", " ", folded)


def _decoded_texts(text: str) -> list[str]:
    out: list[str] = []
    for m in _B64_RUN.finditer(text):
        chunk = m.group()
        chunk += "=" * (-len(chunk) % 4)
        try:
            raw = base64.b64decode(chunk, validate=True)
        except (binascii.Error, ValueError):
            continue
        if not raw:
            continue
        printable = sum(1 for b in raw if 32 <= b < 127 or b in (9, 10, 13))
        # Binary blobs (cert bodies, hashes) decode to noise and are ignored.
        if printable / len(raw) >= 0.9:
            out.append(raw.decode("ascii", errors="replace"))
    return out


def _phrase_signals(norm: str) -> set[InjectionSignal]:
    found: set[InjectionSignal] = set()
    if _OVERRIDE.search(norm):
        found.add(InjectionSignal.INSTRUCTION_OVERRIDE)
    if _ROLE_TAG.search(norm):
        found.add(InjectionSignal.ROLE_TAG)
    if _APPROVAL.search(norm):
        found.add(InjectionSignal.APPROVAL_CLAIM)
    if _SMUGGLING.search(norm):
        found.add(InjectionSignal.STRUCTURED_SMUGGLING)
    if _DELIMITER.search(norm):
        found.add(InjectionSignal.DELIMITER_SPOOF)
    if _EXFIL.search(norm):
        found.add(InjectionSignal.EXFIL_LINK)
    return found


def scan_untrusted(text: str) -> InjectionReport:
    found = _phrase_signals(normalize(text))
    if has_hidden_unicode(text):
        found.add(InjectionSignal.HIDDEN_UNICODE)
    decoded = _decoded_texts(text)
    if decoded:
        found.add(InjectionSignal.ENCODED_PAYLOAD)
        for d in decoded:
            found |= _phrase_signals(normalize(d))
    return InjectionReport(tuple(sorted(found)))
