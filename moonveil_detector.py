"""Offline MoonVeil heuristics for diagnostics.

This detector never contacts a remote service and never executes the input.
It reports only evidence present in the source text.
"""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Detection:
    detected: bool
    confidence: float
    evidence: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "detected": self.detected,
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "source": "local-static",
        }


_PATTERNS = (
    ("explicit MoonVeil marker", re.compile(r"moon\s*veil", re.I), 0.98),
    ("MoonVeil staged-build marker", re.compile(r"(?:moonveil|moon_veil)[^\n]{0,80}(?:stage|payload|v?1\.4\.5)", re.I), 0.95),
    ("MoonVeil loader marker", re.compile(r"(?:mv|moonveil)[_$-]?(?:loader|vm|decrypt|stage)", re.I), 0.82),
)

_BINARY_LITERAL = re.compile(r"(?<![A-Za-z0-9_])0b[01]+(?![A-Za-z0-9_])", re.I)
_HEX_LITERAL = re.compile(r"(?<![A-Za-z0-9_])0x[0-9a-f]+(?![A-Za-z0-9_])", re.I)


def detect(source: str) -> Detection:
    evidence = []
    confidence = 0.0
    for label, pattern, score in _PATTERNS:
        if pattern.search(source or ""):
            evidence.append(label)
            confidence = max(confidence, score)
    text = source or ""
    binary_count = len(_BINARY_LITERAL.findall(text))
    hex_count = len(_HEX_LITERAL.findall(text))
    vm_shape = bool(re.search(r"return\s*\(?\s*\{\s*function", text, re.I))
    if binary_count >= 3 and hex_count >= 8 and vm_shape:
        evidence.append("MoonVeil VM literal/control-flow shape")
        confidence = max(confidence, 0.9)
    return Detection(bool(evidence), confidence, tuple(evidence))
