"""The approval server's signature on a "Send this reply" tap (send_approval.py): the nine orchestraos-send-v1 lines
byte for byte, Ed25519 over them, verified with the public key alone, one signature per card id, and nothing signed
for anything but an operator's Send tap on a card with a valid send payload. Hermetic: a throwaway key in tmp_path, a
temp spool; nothing is sent anywhere."""
import base64
import json
import os
import sys

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import send_approval as S  # noqa: E402

PAYLOAD = {"obligation_id": "obl-7", "channel": "imessage", "thread_id": "any;-;+15550000000",
           "reply_msg_id": "00000000-0000-4000-8000-000000000042", "text": "Sounds good, see you at 6 ✓"}
MENU = json.dumps({"question": "Done: reply to Sam - review?", "options": [
    {"n": "1", "label": "Send this reply", "input_kind": "direct"},
    {"n": "2", "label": "Edit", "input_kind": "direct"},
    {"n": "3", "label": "Not now", "input_kind": "direct"}]})
T0 = 1_800_000_000


def _row(**over):
    row = {"id": "apr_0000000a_00000001", "kind": "menu", "menu": MENU, "answer": "option", "option_n": "1",
           "question": "Done: reply to Sam - review?", "summary": f"Reply: {PAYLOAD['text']}",
           "answered_by": "operator", "evidence": json.dumps({"send": PAYLOAD})}
    row.update(over)
    return row


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


def test_the_nine_lines_are_exactly_the_contract():
    got = S.signed_bytes("apr-2026-12", "apr_0000000a_00000001", PAYLOAD, T0 + 900)
    sha = S.text_sha256(PAYLOAD["text"])
    assert got == ("orchestraos-send-v1\nkey_id=apr-2026-12\ncard_id=apr_0000000a_00000001\nobligation_id=obl-7\n"
                   "channel=imessage\nthread_id=any;-;+15550000000\n"
                   "reply_msg_id=00000000-0000-4000-8000-000000000042\n"
                   f"text_sha256={sha}\nexpires_at={T0 + 900}\n").encode("utf-8")
    assert sha == __import__("hashlib").sha256(PAYLOAD["text"].encode("utf-8")).hexdigest() and len(sha) == 64


def test_an_operator_send_tap_spools_one_signed_request_the_public_key_verifies(tmp_path, key):
    req = S.on_answer(_row(), now=T0, key=key, spool=str(tmp_path))
    path = tmp_path / "apr_0000000a_00000001.send.json"
    assert json.loads(path.read_text()) == req and oct(path.stat().st_mode & 0o777) == "0o600"
    assert req["mode"] == "send" and req["requested_at"] == T0 and req["text"] == PAYLOAD["text"]
    assert req["reply_to"] == {"channel": "imessage", "thread_id": PAYLOAD["thread_id"], "msg_id": PAYLOAD["reply_msg_id"]}
    a = req["approval"]
    assert a["key_id"] == S.KEY_ID and a["expires_at"] == T0 + 900
    sig = base64.b64decode(a["sig"], validate=True)
    assert len(sig) == 64
    key.public_key().verify(sig, S.signed_bytes(a["key_id"], req["card_id"], PAYLOAD, a["expires_at"]))
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".")]          # no temp file left behind


def test_the_reply_line_may_be_followed_by_context_on_the_next_lines(tmp_path, key):
    row = _row(summary=f"Reply: {PAYLOAD['text']}\n\nSam asked whether 6 still works.")
    assert S.on_answer(row, now=T0, key=key, spool=str(tmp_path)) is not None


def test_one_signature_per_card_id(tmp_path, key):
    assert S.on_answer(_row(), now=T0, key=key, spool=str(tmp_path)) is not None
    assert S.on_answer(_row(), now=T0 + 5, key=key, spool=str(tmp_path)) is None
    (tmp_path / "shipped").mkdir()
    os.replace(tmp_path / "apr_0000000a_00000001.send.json", tmp_path / "shipped" / "apr_0000000a_00000001.send.json")
    assert S.on_answer(_row(), now=T0 + 9, key=key, spool=str(tmp_path)) is None   # shipped already: never again


@pytest.mark.parametrize("over", [
    {"answered_by": "agent"},                                        # an agent's answer is never a person's tap
    {"option_n": "2"},                                               # Edit
    {"answer": "approve", "option_n": None},
    {"evidence": None},                                              # a card without a send payload
    {"evidence": json.dumps({"action": {"x": 1}})},
    {"summary": "Reply: Sounds good"},                               # the card does not show the text it would sign
    {"summary": f"Reply: {PAYLOAD['text']} and then some"},          # the text is only the start of the reply line
    {"summary": None, "question": f"Reply: {PAYLOAD['text']}"},      # only the summary's opening reply line counts
    {"summary": f"Context first.\nReply: {PAYLOAD['text']}"},        # ...and it must open the summary
    {"summary": f"Reply: {PAYLOAD['text']}\nand one more line"},      # one newline renders as a space: same paragraph
    {"evidence": json.dumps({"send": {**PAYLOAD, "text": "Running late, at 7"}})},   # evidence swapped after filing
])
def test_nothing_is_signed_but_an_operator_send_tap_on_a_send_card(tmp_path, key, over):
    assert S.on_answer(_row(**over), now=T0, key=key, spool=str(tmp_path)) is None
    assert not os.path.exists(tmp_path) or os.listdir(tmp_path) == []


def test_no_key_means_nothing_signed(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_SEND_KEY_PATH", str(tmp_path / "absent.key"))
    assert S.on_answer(_row(), now=T0, spool=str(tmp_path / "spool")) is None
    loose = tmp_path / "loose.key"
    loose.write_text(base64.b64encode(os.urandom(32)).decode())
    loose.chmod(0o644)
    assert S.load_private_key(str(loose)) is None                    # readable by others: refused
    loose.chmod(0o600)
    assert S.load_private_key(str(loose)) is not None


@pytest.mark.parametrize("bad", [
    {"channel": "sms"}, {"thread_id": ""}, {"reply_msg_id": ""}, {"thread_id": "a\nb"}, {"reply_msg_id": "x\r"},
    {"thread_id": "t" * 513}, {"text": ""}, {"text": None}, {"channel": 3},
])
def test_a_bad_send_payload_is_refused(bad):
    with pytest.raises(S.SendPayloadError):
        S.validate_payload({**PAYLOAD, **bad})
    assert S.validate_payload({**PAYLOAD, "obligation_id": ""})["obligation_id"] == ""
    assert S.validate_payload({**PAYLOAD, "text": "two\nlines"})["text"] == "two\nlines"   # the text is hashed


# ---------------- end to end through approval.py (request -> operator answer -> signed spool) ----------------
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

CLI = str(Path(__file__).resolve().parent / "approval.py")


@pytest.fixture
def cli(tmp_path, key):
    seed = key.private_bytes_raw()
    kp = tmp_path / "send.key"
    kp.write_text(base64.b64encode(seed).decode())
    kp.chmod(0o600)
    (tmp_path / "state").mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("ORCHESTRA_AGENT_ID", "TMUX_PANE", "TMUX")}
    env.update(APPROVAL_DB_PATH=str(tmp_path / "state" / "tasks.db"), ORCHESTRA_DIR=str(tmp_path), ORCH_DIR=str(tmp_path),
               APPROVAL_DDL_ARMED="all", GATE_CARDS_NOTIFY="0", APPROVAL_RESUME_BLOCK_REAL_SEAMS="1",
               NTFY_TOKEN_FILE=str(tmp_path / "no-ntfy-token"), ORCHESTRA_PUSH_DELIVERY="none",
               ORCHESTRA_CONFIG=str(tmp_path / "none.toml"),
               ORCHESTRA_SEND_KEY_PATH=str(kp), ORCHESTRA_SEND_SPOOL=str(tmp_path / "spool"))
    assert env["APPROVAL_DB_PATH"].startswith(str(tmp_path))               # FENCE: never the live ledger
    run = lambda *a: subprocess.run([sys.executable, CLI, *a], env=env, capture_output=True, text=True, timeout=120)
    run_as = lambda agent, *a: subprocess.run([sys.executable, CLI, *a], env={**env, "ORCHESTRA_AGENT_ID": agent},
                                              capture_output=True, text=True, timeout=120)
    return type("Cli", (), {"run": staticmethod(run), "run_as": staticmethod(run_as), "db": env["APPROVAL_DB_PATH"],
                            "spool": tmp_path / "spool"})


def _request(cli, options, payload, summary=None):
    pf = Path(cli.db).parent / "payload.json"
    pf.write_text(json.dumps(payload))
    summary = f"Reply: {payload.get('text')}" if summary is None else summary
    return cli.run("request", "--from", "intake-dev", "--worker-kind", "pane", "--options", options,
                   "--send-payload", f"@{pf}", "--summary", summary, "Done: reply to Sam - review?")


def _runner_is_an_agent() -> bool:
    import answer_caller
    return bool(answer_caller.with_runtime(answer_caller.of_process()).agents) or answer_caller.runtime_above() is None


def test_a_reply_card_needs_the_send_option_and_a_valid_payload(cli):
    assert _request(cli, "Edit,Not now", PAYLOAD).returncode == 2
    assert _request(cli, "Send this reply,Edit,Not now", {**PAYLOAD, "reply_msg_id": ""}).returncode == 2
    # What the person reads is what gets signed: a reply text the card does not show is refused at filing.
    r = _request(cli, "Send this reply,Edit,Not now", PAYLOAD, summary="Reply: Sounds good")
    assert r.returncode == 2 and "the person signs what the card shows" in r.stderr
    r = _request(cli, "Send this reply,Edit,Not now", {**PAYLOAD, "text": "Sam"}, summary="Reply to Sam: Sounds good")
    assert r.returncode == 2                                          # a word somewhere on the card is not the reply


def test_a_reply_card_cannot_default_to_send_or_carry_a_delegation_stamp(cli):
    """r3 delta: a timeout rule's default of Send resumes the author with nothing signed; a delegation stamp moves the
    reply off the top of the summary, so the signer never finds it."""
    pf = Path(cli.db).parent / "payload.json"
    pf.write_text(json.dumps(PAYLOAD))
    base = ["request", "--from", "intake-dev", "--worker-kind", "pane", "--options", "Send this reply,Edit,Not now",
            "--send-payload", f"@{pf}", "--summary", f"Reply: {PAYLOAD['text']}"]
    r = cli.run(*base, "--default", "1", "Done: reply to Sam - review?")
    assert r.returncode == 2 and "only a person sends" in r.stderr
    r = cli.run(*base, "--delegated-by", "gm", "Done: reply to Sam - review?")
    assert r.returncode == 2 and "--delegated-by" in r.stderr
    assert cli.run(*base, "--default", "2", "Done: reply to Sam - review?").returncode == 0   # Edit may be the default


def _evidence(cli, rid):
    return json.loads(sqlite3.connect(cli.db).execute("SELECT evidence FROM approval_requests WHERE id=?", [rid]).fetchone()[0])


def test_an_agent_claiming_to_be_the_operator_gets_nothing_signed(cli):
    """Review #763 r2/r3: --answered-by is self-asserted on the CLI edge. An agent's process (ORCHESTRA_AGENT_ID in its
    chain, as every seat has) that picks "Send this reply" as "operator" is refused BEFORE anything is recorded: nothing
    signed, and the card stays waiting for the person (its author is not resumed as if Send had been chosen)."""
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    a = cli.run_as("some-agent", "answer", "--id", rid, "--answer", "option", "--option-n", "1", "--surface", "web",
                   "--answered-by", "operator")
    assert a.returncode == 4, (a.returncode, a.stderr)
    assert "only a person can send this reply" in a.stderr
    assert json.loads(a.stdout)["error"] == "agent_cannot_send"
    assert not (cli.spool / f"{rid}.send.json").exists()
    assert "send_approval" not in _evidence(cli, rid)
    status = sqlite3.connect(cli.db).execute("SELECT status FROM approval_requests WHERE id=?", [rid]).fetchone()[0]
    assert status == "pending"
    e = cli.run_as("some-agent", "answer", "--id", rid, "--answer", "option", "--option-n", "2", "--surface", "web",
                   "--answered-by", "agent")
    assert e.returncode == 0, e.stderr                                # any other option is anyone's to pick


@pytest.mark.skipif(_runner_is_an_agent(), reason="signs only for a person: this runner's own chain has an agent")
def test_the_operator_send_answer_signs_and_spools_and_notes_it_on_the_card(cli, key):
    r = _request(cli, "Send this reply,Edit,Not now", PAYLOAD)
    assert r.returncode == 0, r.stderr
    rid = r.stdout.strip().splitlines()[-1]
    ev = json.loads(sqlite3.connect(cli.db).execute("SELECT evidence FROM approval_requests WHERE id=?", [rid]).fetchone()[0])
    assert ev == {"send": PAYLOAD}
    a = cli.run("answer", "--id", rid, "--answer", "option", "--option-n", "1", "--surface", "web",
                "--answered-by", "operator")
    assert a.returncode == 0, a.stderr
    req = json.loads((cli.spool / f"{rid}.send.json").read_text())
    key.public_key().verify(base64.b64decode(req["approval"]["sig"]),
                            S.signed_bytes(req["approval"]["key_id"], rid, PAYLOAD, req["approval"]["expires_at"]))
    ev = json.loads(sqlite3.connect(cli.db).execute("SELECT evidence FROM approval_requests WHERE id=?", [rid]).fetchone()[0])
    assert ev["send_approval"] == req["approval"] and ev["send"] == PAYLOAD


def test_an_agent_answer_or_another_option_signs_nothing(cli):
    for n, who, code in (("1", "agent", 4), ("2", "operator", 0)):   # Send by a non-operator: refused, not recorded
        rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
        a = cli.run("answer", "--id", rid, "--answer", "option", "--option-n", n, "--surface", "web", "--answered-by", who)
        assert a.returncode == code, a.stderr
        assert not (cli.spool / f"{rid}.send.json").exists()


def test_signing_keeps_evidence_another_writer_added_after_the_answer_was_read(cli, monkeypatch):
    """Review #763 r1: the signer held a snapshot of the card read at answer time and wrote that whole evidence blob
    back, erasing any key another writer added in between (the outward ledger's `action`, a done-brief). It now
    merges only `send_approval`, under the store's write lock."""
    import answer_caller
    import watch_gateway as G
    from approval_schema import ApprovalStore
    monkeypatch.setattr(answer_caller, "self_caller", lambda: answer_caller.PERSON)
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    store = ApprovalStore(cli.db)
    stale = {**store.get(rid), "answer": "option", "option_n": "1", "answered_by": "operator"}
    assert store.merge_evidence(rid, "action", {"hash": "h", "state": "asked"})   # lands after the snapshot
    monkeypatch.setenv("ORCHESTRA_SEND_KEY_PATH", str(Path(cli.db).parent.parent / "send.key"))
    monkeypatch.setenv("ORCHESTRA_SEND_SPOOL", str(cli.spool))
    G._sign_send_tap(store, stale)
    ev = json.loads(sqlite3.connect(cli.db).execute("SELECT evidence FROM approval_requests WHERE id=?", [rid]).fetchone()[0])
    assert ev["action"] == {"hash": "h", "state": "asked"}, "the concurrent key survives"
    assert ev["send"] == PAYLOAD and ev["send_approval"]["key_id"] == S.KEY_ID


@pytest.mark.parametrize("who,ok", [
    (lambda AC: AC.PERSON, True),
    (lambda AC: AC.Caller(("intake-dev",), False, "process"), False),
    (lambda AC: AC.Caller((), True, "incomplete_chain"), False),
])
def test_the_answer_core_refuses_a_send_pick_before_recording_it(cli, monkeypatch, who, ok):
    import answer_caller
    import watch_gateway as G
    from approval_schema import ApprovalStore
    monkeypatch.setattr(answer_caller, "self_caller", lambda: who(answer_caller))
    monkeypatch.setenv("ORCHESTRA_SEND_KEY_PATH", str(Path(cli.db).parent.parent / "send.key"))
    monkeypatch.setenv("ORCHESTRA_SEND_SPOOL", str(cli.spool))
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    store = ApprovalStore(cli.db)
    r = G.apply_answer(store, rid, "option", option_n="1", fire=False, surface="web", answered_by="operator")
    if ok:
        assert r["ok"] and r["applied"] and r["send_signed"] is True
        assert (cli.spool / f"{rid}.send.json").exists()
    else:
        assert r == {"ok": False, "status": 403, "error": "agent_cannot_send", "why": r["why"], "id": rid}
        assert store.get(rid)["status"] == "pending" and not (cli.spool / f"{rid}.send.json").exists()


def test_a_rule_or_any_non_operator_principal_cannot_pick_send(cli, monkeypatch):
    """r3 delta: a timeout rule answers from the gateway process (no agent in its chain) as "rule:<id>"."""
    import answer_caller
    import watch_gateway as G
    from approval_schema import ApprovalStore
    monkeypatch.setattr(answer_caller, "self_caller", lambda: answer_caller.PERSON)
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    store = ApprovalStore(cli.db)
    r = G.apply_answer(store, rid, "option", option_n="1", fire=False, surface="rule", answered_by="rule:r-1")
    assert r["status"] == 403 and r["why"] == "not_the_operator" and store.get(rid)["status"] == "pending"


def test_a_send_that_cannot_be_signed_says_so_in_the_answer(cli, monkeypatch):
    import answer_caller
    import watch_gateway as G
    from approval_schema import ApprovalStore
    monkeypatch.setattr(answer_caller, "self_caller", lambda: answer_caller.PERSON)
    monkeypatch.setenv("ORCHESTRA_SEND_KEY_PATH", str(Path(cli.db).parent / "no-such.key"))
    monkeypatch.setenv("ORCHESTRA_SEND_SPOOL", str(cli.spool))
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    r = G.apply_answer(ApprovalStore(cli.db), rid, "option", option_n="1", fire=False, surface="web",
                       answered_by="operator")
    assert r["applied"] and r["send_signed"] is False


@pytest.mark.parametrize("who,signed", [
    (lambda AC: AC.PERSON, True),
    (lambda AC: AC.Caller(("intake-dev",), False, "process"), False),   # the card's own author
    (lambda AC: AC.Caller(("another-seat",), False, "process"), False),
    (lambda AC: AC.Caller((), True, "incomplete_chain"), False),       # could not see: treated as an agent
])
def test_only_a_person_in_the_caller_chain_gets_a_send_signed(cli, monkeypatch, who, signed):
    import answer_caller
    import watch_gateway as G
    from approval_schema import ApprovalStore
    monkeypatch.setattr(answer_caller, "self_caller", lambda: who(answer_caller))
    monkeypatch.setenv("ORCHESTRA_SEND_KEY_PATH", str(Path(cli.db).parent.parent / "send.key"))
    monkeypatch.setenv("ORCHESTRA_SEND_SPOOL", str(cli.spool))
    rid = _request(cli, "Send this reply,Edit,Not now", PAYLOAD).stdout.strip().splitlines()[-1]
    store = ApprovalStore(cli.db)
    row = {**store.get(rid), "answer": "option", "option_n": "1", "answered_by": "operator"}
    G._sign_send_tap(store, row)
    assert (cli.spool / f"{rid}.send.json").exists() is signed


# ---------------- the shipper (spool -> device outbox) and the key generator ----------------
import send_keygen  # noqa: E402
import send_shipper  # noqa: E402


def _spooled(tmp_path, key, now=T0):
    S.on_answer(_row(), now=now, key=key, spool=str(tmp_path))
    return "apr_0000000a_00000001.send.json"


def test_a_spooled_request_is_shipped_once_tmp_then_rename_and_moved_aside(tmp_path, key):
    name = _spooled(tmp_path, key)
    calls = []
    put = lambda target, outbox, k, n, data: calls.append((target, outbox, n, json.loads(data)["card_id"])) or True
    got = send_shipper.run_once(str(tmp_path), now=T0 + 10, put=put, config=("u@mac", "/outbox", None))
    assert got == {"shipped": [name], "expired": [], "waiting": []}
    assert calls == [("u@mac", "/outbox", name, "apr_0000000a_00000001")]
    assert (tmp_path / "shipped" / name).exists() and not (tmp_path / name).exists()
    assert send_shipper.run_once(str(tmp_path), now=T0 + 20, put=put, config=("u@mac", "/outbox", None))["shipped"] == []


def test_a_failed_copy_waits_and_an_expired_one_is_set_aside_unsent(tmp_path, key):
    name = _spooled(tmp_path, key)
    fail = lambda *a: False
    assert send_shipper.run_once(str(tmp_path), now=T0 + 10, put=fail, config=("u@mac", "/o", None))["waiting"] == [name]
    assert send_shipper.run_once(str(tmp_path), now=T0 + 10, put=fail, config=(None, None, None))["waiting"] == [name]
    sent = []
    got = send_shipper.run_once(str(tmp_path), now=T0 + 900, put=lambda *a: sent.append(a) or True,
                                config=("u@mac", "/o", None))
    assert got["expired"] == [name] and sent == [] and (tmp_path / "expired" / name).exists()


def test_one_shipper_run_at_a_time(tmp_path, key):
    """Review #763 r2: two overlapping runs (a timer firing during a slow ssh) would both put the same request."""
    import fcntl
    name = _spooled(tmp_path, key)
    sent = []
    put = lambda *a: sent.append(a) or True
    fd = os.open(tmp_path / ".ship.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        got = send_shipper.run_once(str(tmp_path), now=T0 + 10, put=put, config=("u@mac", "/o", None))
        assert got.get("busy") is True and sent == [] and (tmp_path / name).exists()
    finally:
        os.close(fd)
    assert send_shipper.run_once(str(tmp_path), now=T0 + 10, put=put, config=("u@mac", "/o", None))["shipped"] == [name]


def test_the_ssh_put_writes_a_dot_tmp_then_renames(monkeypatch):
    seen = {}

    def fake_run(cmd, input=None, capture_output=None, timeout=None):
        seen.update(cmd=cmd, input=input)
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr(send_shipper.subprocess, "run", fake_run)
    assert send_shipper.ssh_put("u@mac", "/Out Box", "/k", "apr_1.send.json", b"{}")
    assert seen["cmd"][:2] == ["ssh", "-o"] and "-i" in seen["cmd"] and seen["input"] == b"{}"
    assert seen["cmd"][-1] == "umask 077 && cat > '/Out Box/.apr_1.send.json.tmp' && mv -f '/Out Box/.apr_1.send.json.tmp' '/Out Box/apr_1.send.json'"


def test_keygen_makes_a_0600_seed_and_a_public_key_that_verifies_and_never_overwrites(tmp_path):
    p = str(tmp_path / "secrets" / "approval-send-test.key")
    pub = send_keygen.make("test", p)
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    k = S.load_private_key(p)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    pk = Ed25519PublicKey.from_public_bytes(base64.b64decode(open(pub).read().strip()))
    pk.verify(k.sign(b"x"), b"x")
    with pytest.raises(FileExistsError):
        send_keygen.make("test", p)


def test_a_keygen_that_fails_half_way_leaves_no_key_behind(tmp_path, monkeypatch):
    p = str(tmp_path / "approval-send-half.key")
    real_open = open

    def failing_open(f, *a, **k):
        if str(f).endswith(".pub"):
            raise OSError("disk full")
        return real_open(f, *a, **k)
    monkeypatch.setattr("builtins.open", failing_open)
    with pytest.raises(OSError):
        send_keygen.make("half", p)
    monkeypatch.undo()
    assert not os.path.exists(p) and not os.path.exists(p + ".pub")
    assert send_keygen.make("half", p).endswith(".pub")           # the key id is free again
