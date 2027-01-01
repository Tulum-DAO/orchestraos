"""`approval.py patch --summary` on a secure form rewrites its purpose in place.

A form's purpose is held twice: in menu.secret.purpose (the form sheet) and at the head of the summary (the card).
Before this, patch refused every kind but human_task, so a stale "Decide by" line on a live form could not be
corrected without re-posting it (a new id). Now --summary on a pending secret_form changes both copies together;
the name, fields, kind, link and expiry never change. Only the author, its current generation or gm. The link guard
runs as on request and a patch never adds or changes a link. The write is a compare-and-set on the menu.

Hermetic: tmp tasks.db (APPROVAL_DB_PATH), tmp ORCHESTRA_DIR and HOME, ntfy fenced, TMUX unset, a tmp registry
beside the db for the generation circle.
"""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import secret_store as ss  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

SEAT = "intake-dev"
LINK = "https://accounts.example.com/o/oauth2/auth?client_id=example-client&redirect_uri=urn%3Aietf%3Awg&scope=x"
REG_DDL = """
CREATE TABLE lineages (root TEXT PRIMARY KEY);
CREATE TABLE generations (id INTEGER PRIMARY KEY AUTOINCREMENT, root TEXT NOT NULL, generation INTEGER NOT NULL,
  retired_at TEXT, UNIQUE(root, generation));
CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER NOT NULL, tmux_session TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'online');
"""


def _registry(d):
    c = sqlite3.connect(os.path.join(d, "orchestra-registry.db"))
    c.executescript(REG_DDL)
    for root, gens, cur in ((SEAT, (16, 17), 17), ("gm", (11, 12), 12), ("other-seat", (1,), 1)):
        for n in gens:
            gid = c.execute("INSERT INTO generations(root, generation, retired_at) VALUES (?,?,?)",
                            (root, n, None if n == cur else "x")).lastrowid
            if n == cur:
                c.execute("INSERT INTO canonical VALUES (?,?,?, 'online')", (root, gid, root))
    c.commit()
    c.close()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    db = tmp_path / "tasks.db"
    monkeypatch.setenv("APPROVAL_DB_PATH", str(db))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    _registry(str(tmp_path))
    store = ApprovalStore(db_path=str(db))
    store.migrate()
    return {"store": store, "db": str(db)}


STALE = "Decide by: Fri 9:59 PM ET · If no answer: alerts stay off · Cost of waiting: mail goes unflagged. Paste the code."
FIXED = "Decide by: Sat 1:14 AM ET · If no answer: alerts stay off · Cost of waiting: mail goes unflagged. Paste the code."


def _form(env, purpose=STALE, link=True):
    return ss.request(SEAT, "GOOGLE_CODE", "code", "Connect your email: paste the Google code", purpose,
                      store=env["store"], link={"url": LINK, "label": "Open Google sign-in"} if link else None)


def _spec(env, rid):
    return ss.spec_of(env["store"].get(rid))


def _patch(env, rid, caller, *extra):
    return subprocess.run([sys.executable, os.path.join(HERE, "approval.py"), "patch", "--id", rid,
                           "--from", caller, *extra], capture_output=True, text=True, env=dict(os.environ),
                          timeout=60)


def test_patch_summary_rewrites_both_copies_of_the_purpose_and_nothing_else(env):
    rid = _form(env)
    before = _spec(env, rid)
    row0 = env["store"].get(rid)
    r = _patch(env, rid, SEAT, "--summary", FIXED)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == rid
    row = env["store"].get(rid)
    spec = _spec(env, rid)
    assert spec["purpose"] == FIXED
    assert row["summary"].startswith(FIXED + "\n\nStored as GOOGLE_CODE. ")
    assert row["summary"].split("\n\n", 1)[1] == row0["summary"].split("\n\n", 1)[1]   # the fixed lines stay
    assert {k: v for k, v in spec.items() if k != "purpose"} == {k: v for k, v in before.items() if k != "purpose"}
    for col in ("status", "question", "from_agent", "op_key", "kind", "feature", "notified_at"):
        assert row.get(col) == row0.get(col), col
    assert STALE not in row["summary"] and STALE not in json.dumps(json.loads(row["menu"]), ensure_ascii=False)


@pytest.mark.parametrize("caller", [SEAT, f"{SEAT}-g17", "gm", "gm-g12"])
def test_the_patch_circle_may_amend(env, caller):
    rid = _form(env)
    ss.amend_purpose(rid, caller, FIXED, store=env["store"])
    assert _spec(env, rid)["purpose"] == FIXED


@pytest.mark.parametrize("caller", ["other-seat", f"{SEAT}-g16", "gm-g11", "shaw"])
def test_anyone_else_is_refused_and_nothing_changes(env, caller):
    rid = _form(env)
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, caller, FIXED, store=env["store"])
    assert e.value.status == 403
    assert _spec(env, rid)["purpose"] == STALE


def test_the_cli_refuses_other_fields_on_a_form(env):
    rid = _form(env)
    r = _patch(env, rid, SEAT, "--summary", FIXED, "--feature", "x")
    assert r.returncode == 4 and "only its purpose" in r.stderr and "feature" in r.stderr
    r = _patch(env, rid, SEAT, "--feature", "x")
    assert r.returncode == 4 and "only its purpose" in r.stderr
    assert _spec(env, rid)["purpose"] == STALE and env["store"].get(rid)["feature"] == "secure form"


def test_a_form_no_longer_pending_never_changes(env):
    rid = _form(env)
    env["store"].retire(rid, SEAT, "test")
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, FIXED, store=env["store"])
    assert e.value.code == "not_pending"
    assert _spec(env, rid)["purpose"] == STALE


def test_a_plain_card_is_not_a_form(env):
    rid = env["store"].create(from_agent=SEAT, question="q", worker_kind="pane", options=["yes", "no"])
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, FIXED, store=env["store"])
    assert e.value.code == "not_a_form"


def test_the_link_guard_runs_and_a_patch_never_adds_or_changes_a_link(env):
    rid = _form(env)
    ss.amend_purpose(rid, SEAT, f"Open {LINK} and paste the code.", store=env["store"])   # the form's own link
    assert _spec(env, rid)["purpose"] == "Open (link below) and paste the code."
    assert _spec(env, rid)["link"]["url"] == LINK
    other = LINK.replace("example-client", "another-client")
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, f"Open {other}", store=env["store"])                # a second link
    assert e.value.code == "bad_link"
    bare = _form(env, link=False)
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(bare, SEAT, f"Open {LINK}", store=env["store"])                # a new link
    assert e.value.code == "bad_link" and "link" not in _spec(env, bare)


def test_a_form_changed_between_the_read_and_the_write_is_left_alone(env, monkeypatch):
    rid = _form(env)
    real_get = env["store"].get

    def get_then_answer(card_id):
        row = real_get(card_id)
        c = sqlite3.connect(env["db"])
        c.execute("UPDATE approval_requests SET status='approved' WHERE id=?", [card_id])
        c.commit()
        c.close()
        return row
    monkeypatch.setattr(env["store"], "get", get_then_answer)
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, FIXED, store=env["store"])
    assert e.value.code == "changed"
    monkeypatch.undo()
    assert _spec(env, rid)["purpose"] == STALE


def test_a_form_reshaped_between_the_read_and_the_write_is_left_alone(env, monkeypatch):
    """Still pending, but its menu changed under us (another writer): the compare-and-set on the menu refuses."""
    rid = _form(env)
    real_get = env["store"].get

    def get_then_reshape(card_id):
        row = real_get(card_id)
        menu = json.loads(row["menu"])
        menu["secret"]["purpose"] = "someone else's words"
        c = sqlite3.connect(env["db"])
        c.execute("UPDATE approval_requests SET menu=? WHERE id=?", [json.dumps(menu), card_id])
        c.commit()
        c.close()
        return row
    monkeypatch.setattr(env["store"], "get", get_then_reshape)
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, FIXED, store=env["store"])
    assert e.value.code == "changed"
    monkeypatch.undo()
    assert _spec(env, rid)["purpose"] == "someone else's words"


def test_the_amended_summary_is_what_request_writes_for_that_purpose(env):
    """Byte for byte, against a form asked with the new purpose at the same moment (and with no purpose)."""
    from datetime import datetime, timezone
    t = datetime.now(timezone.utc).replace(microsecond=0)
    for new in (FIXED, ""):
        a = ss.request(SEAT, "CODE_A", "code", "Paste the code", STALE, store=env["store"], now=t)
        ss.amend_purpose(a, SEAT, new, store=env["store"])
        b = ss.request(SEAT, "CODE_B", "code", "Paste the code", new, store=env["store"], now=t)
        got, want = env["store"].get(a), env["store"].get(b)
        assert got["summary"].replace("CODE_A", "CODE_B") == want["summary"]
        assert _spec(env, a)["purpose"] == _spec(env, b)["purpose"] == new
        env["store"].retire(a, SEAT, "test")
        env["store"].retire(b, SEAT, "test")


def test_the_cli_refuses_a_seat_outside_the_circle(env):
    rid = _form(env)
    r = _patch(env, rid, "other-seat", "--summary", FIXED)
    assert r.returncode == 4 and "not_author" in r.stderr
    assert _spec(env, rid)["purpose"] == STALE


def test_a_form_past_its_expiry_is_not_amended(env):
    from datetime import datetime, timedelta, timezone
    rid = ss.request(SEAT, "OLD_CODE", "code", "Paste the code", STALE, store=env["store"],
                     now=datetime.now(timezone.utc) - timedelta(hours=25))
    with pytest.raises(ss.SecretError) as e:
        ss.amend_purpose(rid, SEAT, FIXED, store=env["store"])
    assert e.value.code == "expired"
    assert _spec(env, rid)["purpose"] == STALE


def test_a_human_task_patch_is_unchanged(env):
    rid = env["store"].create(from_agent=SEAT, question="Call Dana back", worker_kind="pane",
                              options=["done", "cant", "snooze"], kind="human_task", block_task="Call Dana back")
    r = _patch(env, rid, SEAT, "--summary", "moved to Friday")
    assert r.returncode == 0, r.stderr
    assert env["store"].get(rid)["summary"] == "moved to Friday"
