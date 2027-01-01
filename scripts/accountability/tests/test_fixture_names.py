"""Fixtures in the persons tests use only invented names from fictional_names.txt (the repo is public)."""
import ast
import glob
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
# capitalised words in fixtures that are not people
NOT_NAMES = {"Acme", "America", "Call", "Claude", "Dec", "Draft", "Jan", "Pay", "Sat", "The", "You"}


def _names():
    return {l.strip() for l in open(os.path.join(HERE, "fictional_names.txt")) if l.strip() and not l.startswith("#")}


def _words(path):
    for n in ast.walk(ast.parse(open(path).read())):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 200:
            yield from re.findall(r"\b[A-Z][a-z]+\b", n.value)


def test_persons_fixtures_use_only_fictional_names():
    allowed = _names() | NOT_NAMES
    stray = {(os.path.basename(f), w) for f in glob.glob(os.path.join(HERE, "test_persons*.py"))
             for w in _words(f) if w not in allowed}
    assert not stray, f"add invented names to fictional_names.txt, never real ones: {sorted(stray)}"


def test_the_check_catches_a_planted_name(tmp_path):
    f = tmp_path / "test_persons_planted.py"
    f.write_text('ROW = "Call Zorblatt back"\n')
    assert "Zorblatt" in set(_words(str(f))) - _names() - NOT_NAMES
