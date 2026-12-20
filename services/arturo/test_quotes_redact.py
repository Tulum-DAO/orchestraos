"""Plan step 2, round 2: every quote's text is redacted BEFORE it is stored (text is immutable afterwards).

Fake tokens are assembled at run time (as in scripts/test_redact_secrets.py), so no token-shaped literal sits in
this file for a secret scanner to flag."""
import pytest

from services.arturo import quotes_redact as qr


def _tok(*parts):
    return "".join(parts)


A36 = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret (fake test fixture)

# (kind the placeholder names, text with exactly one secret, the secret)
CASES = [
    ("stripe-like", "pk " + _tok("pk", "_live_", A36), _tok("pk", "_live_", A36)),
    ("stripe", "sk " + _tok("sk", "_test_", A36), _tok("sk", "_test_", A36)),
    ("stripe-like", "rk " + _tok("rk", "_", A36), _tok("rk", "_", A36)),
    ("github", "push " + _tok("gh", "p_", A36), _tok("gh", "p_", A36)),
    ("github", "oauth " + _tok("gh", "o_", A36), _tok("gh", "o_", A36)),
    ("github-pat", "pat " + _tok("github", "_pat_", "11ABCDEFG0", A36), _tok("github", "_pat_", "11ABCDEFG0", A36)),
    ("slack", "bot " + _tok("xo", "xb-", "1234567890-", "abcdefABCDEF12"), _tok("xo", "xb-", "1234567890-", "abcdefABCDEF12")),  # pragma: allowlist secret (fake test fixture)
    ("slack", "app " + _tok("xo", "xa-", "1234567890-", "abcdefABCDEF12"), _tok("xo", "xa-", "1234567890-", "abcdefABCDEF12")),  # pragma: allowlist secret (fake test fixture)
    ("slack", "user " + _tok("xo", "xp-", "1234567890-", "abcdefABCDEF12"), _tok("xo", "xp-", "1234567890-", "abcdefABCDEF12")),  # pragma: allowlist secret (fake test fixture)
    ("aws-key-id", "id " + _tok("AK", "IA", "IOSFODNN7EXAMPLE"), _tok("AK", "IA", "IOSFODNN7EXAMPLE")),
    ("pem", "key:\n" + _tok("-----BEGIN ", "PRIVATE KEY-----\nMIIEow", A36, "\n-----END ", "PRIVATE KEY-----"),
     _tok("-----BEGIN ", "PRIVATE KEY-----\nMIIEow", A36, "\n-----END ", "PRIVATE KEY-----")),
    ("jwt", "jwt " + _tok("ey", "JhbGciOiJIUzI1NiJ9", ".", "ey", "JzdWIiOiIxMjM0NTY3ODkwIn0", ".", "dozjgNryP4J3jVmNHl0w"),
     _tok("ey", "JhbGciOiJIUzI1NiJ9", ".", "ey", "JzdWIiOiIxMjM0NTY3ODkwIn0", ".", "dozjgNryP4J3jVmNHl0w")),
    ("credential-field", "use api_key=" + _tok("Zq9", A36), _tok("Zq9", A36)),
    ("credential-field", "the token: " + _tok("Zq9", A36), _tok("Zq9", A36)),
    ("credential-field", "secret = " + _tok("Zq9", A36), _tok("Zq9", A36)),
    ("credential-field", "password: " + _tok("hunter", "2hunter2x"), _tok("hunter", "2hunter2x")),
]


@pytest.mark.parametrize("kind,text,secret", CASES, ids=[f"{i}-{c[0]}" for i, c in enumerate(CASES)])
def test_each_shape_is_redacted_and_named(kind, text, secret):
    out, n = qr.redact(text)
    assert secret not in out and n == 1
    assert f"[REDACTED:{kind}]" in out


def test_ordinary_text_survives():
    for text in ("ship the release at 5pm", "max_tokens=4096 and a sha 0baec96c", "the bearer of bad news",
                 "sk_ is a prefix we use", "password reset flow is broken"):
        assert qr.redact(text) == (text, 0)


def test_counts_every_span():
    text = "a " + _tok("gh", "p_", A36) + " and b " + _tok("AK", "IA", "IOSFODNN7EXAMPLE")
    out, n = qr.redact(text)
    assert n == 2 and out == "a [REDACTED:github] and b [REDACTED:aws-key-id]"


def test_redaction_is_stable_on_its_own_output():
    out, _ = qr.redact("api_key=" + _tok("Zq9", A36))
    assert qr.redact(out) == (out, 0)
