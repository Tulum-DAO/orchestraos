"""A re-diarized re-ingest of the same call names the counterpart the register row still lacks.

The first pass stored the neutral placeholder, or a name the new pass corrects. Attaching keeps
one row and takes that name. person_key follows person. Another source must not replace a real
name (that case lives on the register tests). Synthetic data only.
"""
import sqlite3

import pytest

from accountability import ledger as acct
from postcall import effects, ledger, pipeline

from . import _calls

QUOTE = "I'll send you the pricing deck by Friday."
MOVED = "I will send you the pricing deck by Friday."


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")


@pytest.fixture
def world(tmp_path):
    w = effects.Recorder()
    w.register_path = str(tmp_path / "register" / "obligations.db")
    return w


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


def _process(led, world, items, monkeypatch, **kw):
    _calls.verified(monkeypatch)
    call, ex = _calls.call(items, **kw)
    return pipeline.process(call, ledger=led, extractor=ex, effects=world)


def _rows(world):
    return acct.open_obligations(path=world.register_path)


def _person_key(path, oid):
    with sqlite3.connect(path) as c:
        return c.execute("SELECT person_key FROM obligations WHERE id=?", (oid,)).fetchone()[0]


def test_a_placeholder_row_becomes_the_real_name_after_reingest(led, world, monkeypatch):
    first = [_calls.item(QUOTE, counterpart="unidentified", text="Send the pricing deck")]
    assert _process(led, world, first, monkeypatch).status == "recorded"
    (row,) = _rows(world)
    assert row["person"] == "someone you mentioned"

    moved = [dict(first[0], quote=MOVED, counterpart="Dana Reyes")]
    _process(led, world, moved, monkeypatch, content_hash="h2")
    rows = _rows(world)
    assert [r["person"] for r in rows] == ["Dana Reyes"]
    assert _person_key(world.register_path, rows[0]["id"]) == acct.person_key("Dana Reyes")
    assert row["id"] == rows[0]["id"]


def test_a_same_call_reingest_with_a_corrected_name_updates_the_row(led, world, monkeypatch):
    first = [_calls.item(QUOTE, counterpart="Dana", text="Send the pricing deck")]
    assert _process(led, world, first, monkeypatch).status == "recorded"
    (row,) = _rows(world)
    assert row["person"] == "Dana"

    moved = [dict(first[0], quote=MOVED, counterpart="Dana Reyes")]
    _process(led, world, moved, monkeypatch, content_hash="h2")
    rows = _rows(world)
    assert [r["person"] for r in rows] == ["Dana Reyes"]
    assert _person_key(world.register_path, rows[0]["id"]) == acct.person_key("Dana Reyes")
    assert row["id"] == rows[0]["id"]
