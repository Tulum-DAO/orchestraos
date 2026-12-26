"""inbox_claim: one worker per inbox, no reply from a stale view (contract rev 7, DEC-1798267908927102).

Every numbered test in the contract is here (1, 2, 3, 3b, 4-7, 7b, 7c, 8, 8b, 9, 9b, 10, 10b, 10c, 11-16).
Scratch DBs only: msg_store refuses the live bus under pytest and this suite never weakens that fence.
Fixtures use invented seat names (seat-f is the opted-in inbox; pm-x, pm-y, pm-z, pm-q, pm-w send to it).
"""
import hashlib
import json
import multiprocessing
import os
import queue
import sqlite3
import subprocess
import sys
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import msg_store as ms  # noqa: E402
import inbox_claim as ic  # noqa: E402

A = "seat-f"

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, conversation_id TEXT, task_id TEXT, parent_id TEXT,
    type TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
    subject TEXT, body TEXT, priority TEXT NOT NULL DEFAULT 'medium',
    source TEXT DEFAULT 'system', status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL DEFAULT 5,
    metadata TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
    attempted_at TEXT, delivered_at TEXT, acknowledged_at TEXT, archived_at TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, subject TEXT, participants TEXT, task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


# ---------------------------------------------------------------- fixtures / helpers

@pytest.fixture
def bus(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    db = data / "state" / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.close()
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setenv("MSG_DB_PATH", str(db))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("INBOX_CLAIM_TEST_PAUSE_MS", raising=False)
    monkeypatch.delenv("INBOX_CLAIM_BUSY_MS", raising=False)
    s = ms.MessageStore(db_path=str(db))
    s.migrate()

    class Bus:
        pass
    b = Bus()
    b.data, b.db, b.store = data, str(db), s
    return b


class Clock:
    def __init__(self):
        self.offset = timedelta(0)

    def now(self):
        return datetime.now(tz=timezone.utc) + self.offset

    def advance(self, seconds):
        self.offset += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(ic, "_utcnow", c.now)
    return c


def put(db, frm, to=A, status="pending", priority="medium", type="message", created_at=None,
        subject="a subject", body="a real body", conv=None):
    mid = f"msg_{uuid.uuid4().hex[:12]}"
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO messages (id, conversation_id, type, from_agent, to_agent, subject, body, priority,"
        " status, created_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (mid, conv or f"conv_{frm}", type, frm, to, subject, body, priority, status,
         created_at or ms._now(), "operator"))
    conn.commit()
    conn.close()
    return mid


def q1(db, sql, args=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchone()
    finally:
        conn.close()


def status(db, mid):
    return q1(db, "SELECT status FROM messages WHERE id=?", (mid,))[0]


def rowid(db, mid):
    return q1(db, "SELECT rowid FROM messages WHERE id=?", (mid,))[0]


def set_status(db, mid, st):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET status=? WHERE id=?", (st, mid))
    conn.commit()
    conn.close()


def count(db, where="1=1", args=()):
    return q1(db, f"SELECT count(*) FROM messages WHERE {where}", args)[0]


def lease(db, agent=A):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM inbox_leases WHERE agent=?", (agent,)).fetchone()
        return dict(r) if r else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def seen(db, agent=A):
    return json.loads(lease(db, agent)["seen_json"])


def ids(rows):
    return [r["id"] for r in rows]


def claim(b, worker="worker-a", **kw):
    return ic.claim(A, worker, db_path=b.db, **kw)


def send(b, tok, to, body="a reply body", subject="re: thing", frm=A, **kw):
    return ic.send(frm, to, tok, subject=subject, body=body, db_path=b.db, **kw)


def refused(fn, *a, **kw):
    with pytest.raises(ic.Refused) as e:
        fn(*a, **kw)
    assert e.value.exit_code == 3
    return e.value.payload


def cli(b, *args, extra_env=None):
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(ORCHESTRA_DIR=str(b.data), MSG_DB_PATH=b.db, MSG_STORE_NO_KICK="1")
    env.update(extra_env or {})
    r = subprocess.run([sys.executable, str(SCRIPTS / "inbox_claim.py"), *args],
                       capture_output=True, text=True, env=env, timeout=120)
    return r


def refusal_log(b):
    p = b.data / "logs" / "msg-claim-refusals.jsonl"
    return p.read_text().splitlines() if p.exists() else []


# ---------------------------------------------------------------- 1. race, real processes

def _race_worker(db, idx, rounds, barrier, q):
    try:
        for r in range(rounds):
            barrier.wait(timeout=60)
            res = ic.claim(A, f"worker-{idx}", db_path=db)
            barrier.wait(timeout=60)
            if res.get("busy"):
                q.put((r, idx, "busy", []))
            else:
                got = ids(res["batch"])
                if got:
                    ic.ack(res["token"], db_path=db)
                ic.release(A, res["token"], db_path=db)
                q.put((r, idx, "holder", got))
            barrier.wait(timeout=60)
    except Exception:  # noqa: BLE001
        q.put((-1, idx, "error", traceback.format_exc()))
        try:
            barrier.abort()
        except Exception:  # noqa: BLE001
            pass


def test_01_race_real_processes(bus, monkeypatch):
    # A pause between reading and writing the lease: inside one IMMEDIATE txn it only slows the
    # claim; a claim that reads and writes in separate transactions races inside it (sabotage f).
    monkeypatch.setenv("INBOX_CLAIM_TEST_PAUSE_MS", "200")
    rows = {}
    for frm in ("pm-x", "pm-y", "pm-z"):
        rows[frm] = [put(bus.db, frm), put(bus.db, frm)]
    ctx = multiprocessing.get_context("fork")
    n, rounds = 4, 3
    barrier = ctx.Barrier(n)
    q = ctx.Queue()
    procs = [ctx.Process(target=_race_worker, args=(bus.db, i, rounds, barrier, q)) for i in range(n)]
    for p in procs:
        p.start()
    results = []
    while len(results) < n * rounds:
        try:
            x = q.get(timeout=120)
        except queue.Empty:
            break
        results.append(x)
        if x[2] == "error":
            break
    for p in procs:
        p.join(timeout=10)
        if p.is_alive():
            p.terminate()
    errors = [r for r in results if r[2] == "error"]
    assert not errors, errors
    handed = []
    for r in range(rounds):
        this = [x for x in results if x[0] == r]
        holders = [x for x in this if x[2] == "holder"]
        assert len(holders) == 1, this
        assert len([x for x in this if x[2] == "busy"]) == n - 1
        handed.append(holders[0][3])
    flat = [m for batch in handed for m in batch]
    assert len(flat) == len(set(flat)) == 6
    assert sorted(flat) == sorted(m for v in rows.values() for m in v)
    for batch in handed:                       # one sender per batch, in the order it was written
        assert any(batch == v for v in rows.values()), batch


# ---------------------------------------------------------------- 2. resume

def test_02_resume_same_batch_and_replied_id(bus, clock):
    r0, r1 = put(bus.db, "pm-x"), put(bus.db, "pm-x")
    c1 = claim(bus)
    assert ids(c1["batch"]) == [r0, r1] and c1["resumed"] is False and c1["sender"] == "pm-x"
    c2 = claim(bus)
    assert c2["token"] == c1["token"]
    assert ids(c2["batch"]) == [r0, r1] and c2["resumed"] is True and c2["replied_id"] is None
    sent = send(bus, c2["token"], "pm-x")
    c3 = claim(bus)
    assert c3["resumed"] is True and ids(c3["batch"]) == [r0, r1]
    assert c3["replied_id"] == sent["id"]
    assert c3["grew"] is False


# ---------------------------------------------------------------- 3. expiry / takeover

def test_03_takeover_resumes_batch_with_replied(bus, clock):
    y = put(bus.db, "pm-y", priority="high")
    cy = claim(bus)
    assert ids(cy["batch"]) == [y]
    ic.ack(cy["token"], db_path=bus.db)
    r0, r1 = put(bus.db, "pm-x"), put(bus.db, "pm-x")
    ca = claim(bus)
    assert ids(ca["batch"]) == [r0, r1]
    assert set(seen(bus.db)) == {"pm-x", "pm-y"}
    sent = send(bus, ca["token"], "pm-x", body="the first worker's ruling")
    clock.advance(601)
    cb = claim(bus, worker="worker-b")
    assert cb["token"] != ca["token"]
    assert cb["resumed"] is True
    assert ids(cb["batch"]) == [r0, r1]
    assert cb["replied_id"] == sent["id"]
    assert [r["id"] for r in cb["replied_since"]] == [sent["id"]]
    assert cb["replied_since"][0]["body"] == "the first worker's ruling"
    # the new worker never inherits what the old one SAW: only the sender it was just handed
    assert set(seen(bus.db)) == {"pm-x"}
    assert lease(bus.db)["worker"] == "worker-b"


def test_03b_empty_inbox_lease_is_short(bus, clock):
    c = claim(bus, ttl=600)
    assert c["batch"] == [] and c["token"]
    exp = datetime.fromisoformat(c["expires_at"])
    assert exp - clock.now() <= timedelta(seconds=60)
    assert claim(bus, worker="worker-b")["busy"] is True
    clock.advance(61)
    c2 = claim(bus, worker="worker-b")
    assert not c2.get("busy") and c2["token"] != c["token"]


# ---------------------------------------------------------------- 4. never handed out

def test_04_acked_and_held_never_handed_out(bus, clock):
    acked = put(bus.db, "pm-x", status="acknowledged", priority="critical")
    held = put(bus.db, "pm-y", type="held_message", priority="critical")
    held_delivered = put(bus.db, "pm-q", type="held_message", status="delivered", priority="critical")
    z = put(bus.db, "pm-z")
    c = claim(bus)
    assert ids(c["batch"]) == [z]
    ic.ack(c["token"], db_path=bus.db)
    c2 = claim(bus)
    assert c2["batch"] == []
    for x in (acked, held, held_delivered):
        assert x not in ids(c["batch"]) + ids(c2["batch"])
    assert status(bus.db, held) == "pending"


# ---------------------------------------------------------------- 5. router-expired row in the batch

def test_05_expired_row_reported_in_previous(bus, clock):
    r0, r1 = put(bus.db, "pm-x"), put(bus.db, "pm-x")
    claim(bus)
    set_status(bus.db, r0, "expired")
    c = claim(bus)
    assert c["previous"] == [{"msg_id": r0, "status": "expired"}]
    assert ids(c["batch"]) == [r1] and c["resumed"] is True
    # every batch row gone -> previous reports them and a new batch is built
    z = put(bus.db, "pm-z")
    set_status(bus.db, r1, "expired")
    c2 = claim(bus)
    assert c2["previous"] == [{"msg_id": r1, "status": "expired"}]
    assert ids(c2["batch"]) == [z] and c2["resumed"] is False


# ---------------------------------------------------------------- 6. ack --claim

def test_06_ack_refusals_and_reporting(bus, clock):
    r0, r1, r2 = put(bus.db, "pm-x"), put(bus.db, "pm-x"), put(bus.db, "pm-x")
    other = put(bus.db, "pm-y")
    c = claim(bus, sender="pm-x")
    assert ids(c["batch"]) == [r0, r1, r2]
    p = refused(ic.ack, "not-the-token", agent=A, db_path=bus.db)
    assert "lease lost" in p["error"]
    p = refused(ic.ack, "not-the-token", db_path=bus.db)
    assert "lease lost" in p["error"]
    p = refused(ic.ack, c["token"], message_id=other, db_path=bus.db)
    assert other in json.dumps(p)
    assert [status(bus.db, x) for x in (r0, r1, r2, other)] == ["pending"] * 4
    # already acknowledged elsewhere -> reported with its real status, not re-flipped
    bus.store.acknowledge(r0)
    before = q1(bus.db, "SELECT acknowledged_at FROM messages WHERE id=?", (r0,))[0]
    set_status(bus.db, r1, "expired")
    out = ic.ack(c["token"], db_path=bus.db)
    assert out["acknowledged"] == [r2]
    assert {"msg_id": r0, "status": "acknowledged"} in out["not_acknowledged"]
    assert {"msg_id": r1, "status": "expired"} in out["not_acknowledged"]
    assert status(bus.db, r1) == "expired"           # an expired row is never flipped to acknowledged
    assert q1(bus.db, "SELECT acknowledged_at FROM messages WHERE id=?", (r0,))[0] == before
    assert status(bus.db, r2) == "acknowledged"
    lz = lease(bus.db)
    assert lz["batch_json"] is None and lz["replied_id"] is None
    assert "pm-x" in json.loads(lz["seen_json"])


def test_06_ack_cli_exit_3(bus, clock):
    put(bus.db, "pm-x")
    c = claim(bus)
    r = cli(bus, "ack", "--claim", "wrong-token", "--agent", A)
    assert r.returncode == 3, r.stderr
    assert "lease lost" in json.loads(r.stdout)["error"]
    assert "Traceback" not in r.stderr
    assert c["token"] not in r.stdout + r.stderr


# ---------------------------------------------------------------- 7. batch + guard, spelled out

def test_07_batch_guard_grow_send_ack(bus, clock):
    r0, r1 = put(bus.db, "pm-x"), put(bus.db, "pm-x")
    c = claim(bus)
    assert ids(c["batch"]) == [r0, r1]
    assert seen(bus.db)["pm-x"] == rowid(bus.db, r1)
    r2 = put(bus.db, "pm-x")
    n_before = count(bus.db)
    body = "ruling text that must survive a refusal 7f3a"
    p = refused(send, bus, c["token"], "pm-x", body=body, subject="re: the item")
    assert "thread moved" in p["reason"] and r2 in p["blocking"]
    assert p["body"] == body and p["subject"] == "re: the item"
    assert count(bus.db) == n_before
    assert lease(bus.db)["replied_id"] is None
    log = refusal_log(bus)
    assert len(log) == 1
    line = json.loads(log[0])
    assert body not in log[0]
    assert line["body_sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert line["body_len"] == len(body)
    assert line["blocking"] == [r2] and line["to"] == "pm-x" and line["from"] == A
    assert c["token"] not in log[0]
    c2 = claim(bus)
    assert ids(c2["batch"]) == [r0, r1, r2] and c2["grew"] is True and c2["resumed"] is True
    sent = send(bus, c2["token"], "pm-x", body=body)
    assert q1(bus.db, "SELECT body FROM messages WHERE id=?", (sent["id"],))[0] == body
    assert lease(bus.db)["replied_id"] == sent["id"]
    out = ic.ack(c2["token"], db_path=bus.db)
    assert out["acknowledged"] == [r0, r1, r2]
    assert [status(bus.db, x) for x in (r0, r1, r2)] == ["acknowledged"] * 3


def test_07_send_refusal_cli_exit_3(bus, clock):
    put(bus.db, "pm-x")
    c = claim(bus)
    put(bus.db, "pm-x")
    r = cli(bus, "send", "--from", A, "--to", "pm-x", "--claim", c["token"], "--body", "cli body 91",
            "--subject", "s")
    assert r.returncode == 3, r.stderr
    out = json.loads(r.stdout)
    assert out["sent"] is False and out["body"] == "cli body 91" and "thread moved" in out["reason"]
    assert "Traceback" not in r.stderr


# ---------------------------------------------------------------- 7b. reviewer E

def test_07b_other_sender_batch_does_not_clear_stale_view(bus, clock):
    r1 = put(bus.db, "pm-x")
    c = claim(bus)
    assert ids(c["batch"]) == [r1]
    r2 = put(bus.db, "pm-x")
    y = put(bus.db, "pm-y", priority="high")
    ic.ack(c["token"], message_id=r1, db_path=bus.db)
    cy = claim(bus)
    assert cy["sender"] == "pm-y" and ids(cy["batch"]) == [y]
    assert {"from_agent": "pm-x", "count": 1} in cy["pending_from_others"]
    p = refused(send, bus, cy["token"], "pm-x", body="the refused text")
    assert r2 in p["blocking"]
    ic.ack(cy["token"], db_path=bus.db)
    cx = claim(bus, sender="pm-x")
    assert ids(cx["batch"]) == [r2]
    send(bus, cx["token"], "pm-x", body="the refused text")


# ---------------------------------------------------------------- 7c. recipient never handed out

def test_07c_unseen_recipient(bus, clock):
    old_w = put(bus.db, "pm-w", status="acknowledged")
    z = put(bus.db, "pm-z")
    x = put(bus.db, "pm-x", priority="high")
    c = claim(bus)
    assert ids(c["batch"]) == [x]
    p = refused(send, bus, c["token"], "pm-z")
    assert "claim --sender pm-z first" in p["reason"] and p["blocking"] == [z]
    # an older ACKNOWLEDGED row below floor_rowid does not block
    assert rowid(bus.db, old_w) <= lease(bus.db)["floor_rowid"]
    send(bus, c["token"], "pm-w")


# ---------------------------------------------------------------- 8. guard counts every live status

@pytest.mark.parametrize("how", ["processing", "delivered", "plain_ack"])
def test_08_guard_counts_processing_delivered_acked(bus, clock, how):
    put(bus.db, "pm-x")
    c = claim(bus)
    r2 = put(bus.db, "pm-x")
    if how == "processing":
        assert bus.store.claim(r2)
    elif how == "delivered":
        bus.store.deliver(r2)
    else:
        assert bus.store.acknowledge(r2)
    p = refused(send, bus, c["token"], "pm-x")
    assert p["blocking"] == [r2]


# ---------------------------------------------------------------- 8b. (H) rows acked outside the lease

def test_08b_plain_acked_row_shown_read_only(bus, clock):
    r1 = put(bus.db, "pm-x")
    c = claim(bus)
    r2 = put(bus.db, "pm-x")
    assert bus.store.acknowledge(r2)              # the main chat acks it outside the lease
    refused(send, bus, c["token"], "pm-x")
    c2 = claim(bus)
    assert ids(c2["batch"]) == [r1] and ids(c2["read_only"]) == [r2]
    assert seen(bus.db)["pm-x"] == rowid(bus.db, r2)
    send(bus, c2["token"], "pm-x")


def test_08b_delivered_row_handed_out(bus, clock):
    r1 = put(bus.db, "pm-x")
    c = claim(bus)
    r2 = put(bus.db, "pm-x", status="delivered")
    refused(send, bus, c["token"], "pm-x")
    c2 = claim(bus)
    assert ids(c2["batch"]) == [r1, r2] and c2["grew"] is True and c2["read_only"] == []
    send(bus, c2["token"], "pm-x")


def test_08b_unseen_sender_acked_elsewhere(bus, clock):
    c = claim(bus)
    assert c["batch"] == []
    q = put(bus.db, "pm-q")
    assert bus.store.acknowledge(q)
    p = refused(send, bus, c["token"], "pm-q")
    assert "claim --sender pm-q first" in p["reason"]
    c2 = claim(bus, sender="pm-q")
    assert c2["batch"] == [] and ids(c2["read_only"]) == [q]
    assert seen(bus.db)["pm-q"] == rowid(bus.db, q)
    send(bus, c2["token"], "pm-q")


# ---------------------------------------------------------------- 9. back-dated row

def test_09_backdated_row_still_blocks(bus, clock):
    t = datetime.now(tz=timezone.utc)
    put(bus.db, "pm-x", created_at=(t - timedelta(minutes=5)).isoformat())
    c = claim(bus)
    late = put(bus.db, "pm-x", created_at=(t - timedelta(minutes=10)).isoformat())
    p = refused(send, bus, c["token"], "pm-x")
    assert p["blocking"] == [late]
    # same for an unseen sender: a row committed after the claim but stamped before it
    w = put(bus.db, "pm-w", status="acknowledged", created_at=(t - timedelta(minutes=10)).isoformat())
    p = refused(send, bus, c["token"], "pm-w")
    assert p["blocking"] == [w]


# ---------------------------------------------------------------- 9b. resume moves only the batch sender's mark

def test_09b_resume_moves_only_batch_sender(bus, clock):
    put(bus.db, "pm-x")
    c = claim(bus)
    y = put(bus.db, "pm-y")
    put(bus.db, "pm-x")
    c2 = claim(bus)
    assert c2["resumed"] is True and c2["grew"] is True
    assert "pm-y" not in seen(bus.db)
    p = refused(send, bus, c["token"], "pm-y")
    assert p["blocking"] == [y]


# ---------------------------------------------------------------- 10. priority inversion

def test_10_priority_inversion_one_batch(bus, clock):
    a = put(bus.db, "pm-x", priority="medium")
    b = put(bus.db, "pm-x", priority="high")
    c = claim(bus)
    assert ids(c["batch"]) == [a, b]


# ---------------------------------------------------------------- 10b. cap

def test_10b_cap_and_seen_mark_at_last_shown(bus, clock):
    rows = [put(bus.db, "pm-x") for _ in range(22)]
    ack_mid = put(bus.db, "pm-x", status="acknowledged")
    c = claim(bus)
    assert ids(c["batch"]) == rows[:20] and c["more"] == 2
    assert c["read_only"] == []
    assert seen(bus.db)["pm-x"] == rowid(bus.db, rows[19])
    p = refused(send, bus, c["token"], "pm-x")
    assert p["blocking"] == rows[20:] + [ack_mid]
    c2 = claim(bus)
    assert ids(c2["batch"]) == rows and c2["grew"] is True and c2["more"] == 0
    assert ids(c2["read_only"]) == [ack_mid]
    send(bus, c2["token"], "pm-x")


# ---------------------------------------------------------------- 10c. fresh DB

def test_10c_send_on_fresh_db_claim_first(bus):
    r = cli(bus, "send", "--from", A, "--to", "pm-x", "--claim", "no-such-token", "--body", "fresh body")
    assert r.returncode == 3, r.stderr
    out = json.loads(r.stdout)
    assert "claim first" in out["reason"] and out["body"] == "fresh body"
    assert "Traceback" not in r.stderr
    assert count(bus.db) == 0
    p = refused(send, bus, "no-such-token", "pm-x")
    assert "claim first" in p["reason"]


# ---------------------------------------------------------------- 11. lease lost

def test_11_old_token_after_takeover(bus, clock):
    put(bus.db, "pm-x")
    ca = claim(bus)
    clock.advance(601)
    cb = claim(bus, worker="worker-b")
    assert cb["token"] != ca["token"]
    for fn, args, kw in ((send, (bus, ca["token"], "pm-x"), {}),
                         (ic.ack, (ca["token"],), {"agent": A, "db_path": bus.db}),
                         (ic.ack, (ca["token"],), {"db_path": bus.db}),
                         (ic.renew, (A, ca["token"]), {"db_path": bus.db})):
        p = refused(fn, *args, **kw)
        assert "lease lost" in (p.get("reason") or p.get("error"))
    assert lease(bus.db)["token"] == cb["token"]
    # an expired token whose lease nobody took yet is lost as well
    clock.advance(601)
    p = refused(ic.renew, A, cb["token"], db_path=bus.db)
    assert "lease lost" in p["error"]
    r = cli(bus, "renew", "--agent", A, "--claim", ca["token"])
    assert r.returncode == 3 and "Traceback" not in r.stderr


# ---------------------------------------------------------------- 12. renew

def test_12_renew_extends_and_keeps_state(bus, clock):
    put(bus.db, "pm-x")
    c = claim(bus, ttl=600)
    before = lease(bus.db)
    clock.advance(500)
    ic.renew(A, c["token"], ttl=600, db_path=bus.db)
    clock.advance(200)                       # past the original expiry
    assert claim(bus, worker="worker-b")["busy"] is True
    after = lease(bus.db)
    for k in ("token", "floor_rowid", "seen_json", "batch_json", "replied_id"):
        assert after[k] == before[k]
    assert datetime.fromisoformat(after["expires_at"]) > datetime.fromisoformat(before["expires_at"])


# ---------------------------------------------------------------- 13. lock timeout

def test_13_lock_timeout_is_busy_json(bus):
    put(bus.db, "pm-x")
    holder = sqlite3.connect(bus.db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        out = ic.claim(A, "worker-a", db_path=bus.db, busy_ms=100)
        assert out == {"busy": True, "reason": "bus locked"}
        r = cli(bus, "claim", "--agent", A, "--worker", "worker-a",
                extra_env={"INBOX_CLAIM_BUSY_MS": "100"})
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"busy": True, "reason": "bus locked"}
        assert "Traceback" not in r.stderr
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert lease(bus.db) is None


# ---------------------------------------------------------------- 14. release

def test_14_release_wrong_token_keeps_lease(bus, clock):
    c = claim(bus)
    p = refused(ic.release, A, "wrong-token", db_path=bus.db)
    assert "error" in p
    assert lease(bus.db)["token"] == c["token"]
    assert claim(bus, worker="worker-b")["busy"] is True
    r = cli(bus, "release", "--agent", A, "--claim", "wrong-token")
    assert r.returncode == 3
    ic.release(A, c["token"], db_path=bus.db)
    assert not claim(bus, worker="worker-b").get("busy")


# ---------------------------------------------------------------- 15. reply

def test_15_reply_exits_2(bus):
    r = cli(bus, "reply", "--id", "msg_x", "--body", "b")
    assert r.returncode == 2
    assert "use send --claim with --parent-id" in r.stdout + r.stderr
    assert count(bus.db) == 0


# ---------------------------------------------------------------- 16. non-opted agents

def _traced(store, monkeypatch):
    stmts = []
    orig = store._conn

    def traced():
        conn = orig()
        conn.set_trace_callback(stmts.append)
        return conn
    monkeypatch.setattr(store, "_conn", traced)
    return stmts


def test_16_non_opted_agents_unchanged(bus, clock, monkeypatch):
    put(bus.db, "pm-x")
    c = claim(bus)
    assert c["token"]
    s = ms.MessageStore(db_path=bus.db)
    stmts = _traced(s, monkeypatch)
    mid = s.send("pm-x", "pm-y", "message", subject="hi", body="plain mail between other seats")
    assert not any("IMMEDIATE" in x.upper() for x in stmts), stmts
    assert not any("inbox_leases" in x for x in stmts), stmts
    assert [m["id"] for m in s.inbox("pm-y")] == [mid]
    g = s.get(mid)
    assert g["status"] == "pending" and g["body"] == "plain mail between other seats"
    assert s.acknowledge(mid) and status(bus.db, mid) == "acknowledged"
    # seat-f's own plain send (no guard) is not refused either: opt-in only
    s.send(A, "pm-x", "message", subject="s", body="unguarded send still works")
    assert not any("inbox_leases" in x for x in stmts)


def test_16_hook_runs_guard_inside_immediate_txn(bus, monkeypatch):
    s = ms.MessageStore(db_path=bus.db)
    stmts = _traced(s, monkeypatch)
    seen_in_txn = []

    def guard(conn, to_agent):
        seen_in_txn.append((conn.in_transaction, to_agent))
    mid = s.send("pm-x", "pm-y", "message", subject="s", body="guarded body", pre_insert_guard=guard)
    assert seen_in_txn == [(True, "pm-y")]
    assert any(x.strip().upper() == "BEGIN IMMEDIATE" for x in stmts)
    assert status(bus.db, mid) == "pending"

    class Nope(Exception):
        pass

    def deny(conn, to_agent):
        conn.execute("CREATE TABLE IF NOT EXISTS scratch_probe (x)")
        raise Nope("refused")
    n = count(bus.db)
    with pytest.raises(Nope):
        s.send("pm-x", "pm-y", "message", subject="s2", body="never written", pre_insert_guard=deny)
    assert count(bus.db) == n
    assert q1(bus.db, "SELECT count(*) FROM sqlite_master WHERE name='scratch_probe'")[0] == 0


# ---------------------------------------------------------------- review fixes on abee7cc5 (BUILD-NOTES item 8)

def test_02b_note_to_other_seat_keeps_reply_owed(bus, clock):
    # no open batch: a send writes no replied_id
    c0 = claim(bus)
    send(bus, c0["token"], "pm-q", body="a note with nothing open")
    assert lease(bus.db)["replied_id"] is None
    r0 = put(bus.db, "pm-x")
    ca = claim(bus)
    assert ids(ca["batch"]) == [r0]
    send(bus, ca["token"], "pm-q", body="a note to another seat")
    assert lease(bus.db)["replied_id"] is None
    clock.advance(601)
    cb = claim(bus, worker="worker-b")
    assert cb["resumed"] is True and ids(cb["batch"]) == [r0]
    assert cb["replied_id"] is None                  # pm-x is still owed its reply
    sent = send(bus, cb["token"], "pm-x")
    assert lease(bus.db)["replied_id"] == sent["id"]


def test_05b_sender_ignored_when_batch_open(bus, clock):
    put(bus.db, "pm-x")
    put(bus.db, "pm-y")
    c = claim(bus)
    assert c["sender"] == "pm-x" and c["sender_ignored"] is False
    c2 = claim(bus, sender="pm-y")
    assert c2["resumed"] is True and c2["sender"] == "pm-x" and c2["sender_ignored"] is True
    c2b = claim(bus, sender="pm-x")                  # naming the open batch's own sender ignores nothing
    assert c2b["resumed"] is True and c2b["sender"] == "pm-x" and c2b["sender_ignored"] is False
    assert claim(bus)["sender_ignored"] is False


@pytest.mark.parametrize("kind", ["processing", "held_pending", "held_delivered", "with_batch"])
def test_07d_unseen_sender_unacked_below_floor_shown(bus, clock, kind):
    if kind == "processing":
        z = put(bus.db, "pm-z", status="processing")
    elif kind == "held_pending":
        z = put(bus.db, "pm-z", type="held_message")
    elif kind == "held_delivered":
        z = put(bus.db, "pm-z", type="held_message", status="delivered")
    else:
        z = put(bus.db, "pm-z", status="processing")
        act = put(bus.db, "pm-z")
    c = claim(bus) if kind != "with_batch" else claim(bus, sender="pm-x")
    assert c["batch"] == []
    assert rowid(bus.db, z) <= lease(bus.db)["floor_rowid"]
    p = refused(send, bus, c["token"], "pm-z")
    assert z in p["blocking"]
    c2 = claim(bus, sender="pm-z")
    assert ids(c2["batch"]) == ([] if kind != "with_batch" else [act])
    assert ids(c2["read_only"]) == [z]
    send(bus, c2["token"], "pm-z")


def test_07e_unseen_guard_ignores_retracted_and_expired(bus, clock):
    c = claim(bus)
    put(bus.db, "pm-r", status="retracted")
    put(bus.db, "pm-r", status="expired")
    send(bus, c["token"], "pm-r")


def test_08c_takeover_shows_row_acked_inside_old_batch(bus, clock):
    r1 = put(bus.db, "pm-x")
    claim(bus)
    mid = put(bus.db, "pm-x")
    assert bus.store.acknowledge(mid)                # acked by the main chat, outside the lease
    r3 = put(bus.db, "pm-x")
    ca2 = claim(bus)
    assert ids(ca2["batch"]) == [r1, r3] and ids(ca2["read_only"]) == [mid]
    clock.advance(601)
    cb = claim(bus, worker="worker-b")               # never saw `mid`
    assert ids(cb["batch"]) == [r1, r3]
    assert ids(cb["read_only"]) == [mid]
    assert seen(bus.db)["pm-x"] >= rowid(bus.db, mid)
    send(bus, cb["token"], "pm-x")


def test_07f_guard_checks_the_resolved_recipient(bus, clock, monkeypatch):
    # msg_store is the only resolver: a display name becomes the seat id before the INSERT, and the guard
    # must judge that id, not the caller's string.
    monkeypatch.setattr(ms, "_seat_resolution", lambda t: (
        {"kind": "deliver", "seat": {"id": "pm-x", "via": "name"}} if t == "Pee Em" else None))
    r1 = put(bus.db, "pm-x")
    c = claim(bus)
    r2 = put(bus.db, "pm-x")
    n = count(bus.db)
    by_id = refused(send, bus, c["token"], "pm-x")
    by_name = refused(send, bus, c["token"], "Pee Em")
    assert by_name["blocking"] == by_id["blocking"] == [r2]
    assert count(bus.db) == n
    c2 = claim(bus)
    assert ids(c2["batch"]) == [r1, r2]
    sent = send(bus, c2["token"], "Pee Em")
    assert q1(bus.db, "SELECT to_agent FROM messages WHERE id=?", (sent["id"],))[0] == "pm-x"
    assert lease(bus.db)["replied_id"] == sent["id"]


def test_08d_partial_ack_then_takeover_keeps_batch_base(bus, clock):
    # The takeover base is where the batch BEGAN, not its oldest still-open row: ack --message-id shrinks
    # the batch, and a row shown inside the old span must still be shown to the next worker.
    r1 = put(bus.db, "pm-x")
    ca = claim(bus)
    early = send(bus, ca["token"], "pm-x", body="worker-a's early reply")
    mid = put(bus.db, "pm-x")
    assert bus.store.acknowledge(mid)                # acked by the main chat, outside the lease
    r3 = put(bus.db, "pm-x")
    ca2 = claim(bus)
    assert ids(ca2["batch"]) == [r1, r3] and ids(ca2["read_only"]) == [mid]
    ic.ack(ca2["token"], message_id=r1, db_path=bus.db)   # partial ack, then worker-a crashes
    clock.advance(601)
    cb = claim(bus, worker="worker-b")
    assert cb["resumed"] is True and ids(cb["batch"]) == [r3]
    assert ids(cb["read_only"]) == [r1, mid]         # r1 (acked by worker-a) shown as context, and mid
    assert cb["replied_id"] == early["id"]
    assert early["id"] in [r["id"] for r in cb["replied_since"]]
    send(bus, cb["token"], "pm-x")
