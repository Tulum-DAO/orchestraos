"""Secret redaction for the quotes store (plan step 2, round 2). A quote's text is immutable once stored, so every
text is redacted BEFORE its id is computed and before insert.

This reuses the repo's own redactor, scripts/redact_secrets.py (provider token shapes, PEM blocks, JWTs, auth
headers, credential-named fields), by import, and adds the one shape the ruling names that it lacks: a
stripe-style key with a `pk_` prefix or without a live/test part. Each secret becomes `[REDACTED:<kind>]`.
"""
import re
import sys
from pathlib import Path

try:
    from scripts import redact_secrets as _rs
except ImportError:                                      # run from outside the checkout root
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts import redact_secrets as _rs

EXTRA_RULES = (
    _rs.Rule("stripe-like", re.compile(r"(?<![A-Za-z0-9_])(?:pk|sk|rk)_(?:(?:live|test)_)?[A-Za-z0-9]{24,}"
                                       r"(?![A-Za-z0-9_-])")),
)
RULES = _rs.PATTERNS + EXTRA_RULES

_REDACTOR = _rs.Redactor(placeholder=lambda kind: f"[REDACTED:{kind}]", rules=RULES)


def redact(text):
    """(redacted text, number of secrets cut)."""
    if not text:
        return text, 0
    spans = _REDACTOR.spans(text)
    if not spans:
        return text, 0
    return _REDACTOR.redact(text), len(spans)
