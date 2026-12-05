"""The secure form's store: a value lands in a 0600 file by reference and nowhere else.

Every test runs against a scratch data dir and a scratch approvals db, and the SENTINEL value is grepped for in
everything the flow writes: the approvals db (every column of every row), the audit log, stdout/stderr.
"""
import hashlib
import io
import json
import os
import sqlite3
import stat
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import secret_store as ss  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

SENTINEL = "SENTINEL-7f3a9c-do-not-log"
SEAT = "seat-a"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    db = tmp_path / "tasks.db"
    monkeypatch.setenv("APPROVAL_DB_PATH", str(db))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")          # the retire columns, as on the live install
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))   # nothing can push
    store = ApprovalStore(db_path=str(db))
    store.migrate()
    return {"store": store, "db": db, "root": tmp_path / "data" / "state" / "secrets", "tmp": tmp_path}


def _no_sentinel_anywhere(env, extra=""):
    hits = []
    con = sqlite3.connect(env["db"])
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in con.execute(f"SELECT * FROM {t}"):
            if any(SENTINEL in str(v) for v in row):
                hits.append(t)
    for p in env["root"].rglob("audit.jsonl"):
        if SENTINEL in p.read_text():
            hits.append(str(p))
    if SENTINEL in extra:
        hits.append("output")
    assert hits == [], f"sentinel leaked into {hits}"


def _card(env, **kw):
    args = dict(seat=SEAT, name="GHL_PASSWORD", kind="password", label="Sign in to GoHighLevel", purpose="login",
                store=env["store"])
    args.update(kw)
    return ss.request(**args)


def test_a_request_is_a_secret_form_card_with_its_spec(env):
    rid = _card(env)
    row = env["store"].get(rid)
    assert row["kind"] == "secret_form" and row["status"] == "pending"
    assert row["op_key"].startswith(f"secret:{SEAT}:GHL_PASSWORD:")
    spec = ss.spec_of(row)
    assert spec["name"] == "GHL_PASSWORD" and spec["fields"] == ["value"] and spec["seat"] == SEAT
    assert _card(env) == rid, "asking again while one is pending gives the same card"


@pytest.mark.parametrize("kw", [dict(name="lower"), dict(kind="pin"), dict(fields=["Bad"]),
                                dict(fields=["a", "a"]), dict(label=" "), dict(seat="../x")])
def test_a_bad_request_is_refused(env, kw):
    with pytest.raises(ss.SecretError):
        _card(env, **kw)


def test_submit_stores_0600_in_a_0700_dir_audits_and_answers_without_the_value(env):
    rid = _card(env)
    out = ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    f = env["root"] / SEAT / "GHL_PASSWORD"
    assert f.read_text() == SENTINEL
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE((env["root"] / SEAT).stat().st_mode) == 0o700
    assert stat.S_IMODE(env["root"].stat().st_mode) == 0o700
    row = env["store"].get(rid)
    assert row["status"] == "answered" and row["answer"] == "secret_stored"
    assert row["answer_text"].startswith("stored as GHL_PASSWORD (fp ")
    audit = [json.loads(l) for l in (env["root"] / "audit.jsonl").read_text().splitlines()]
    assert audit[-1]["event"] == "stored" and audit[-1]["card_id"] == rid and audit[-1]["bytes"] == [len(SENTINEL)]
    assert audit[-1]["fp"] == out["fp"]
    assert out["fp"] != hashlib.sha256(SENTINEL.encode()).hexdigest()[:12], "a keyed HMAC, not a plain hash"
    assert stat.S_IMODE((env["root"] / "audit.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((env["root"] / ".fp_key").stat().st_mode) == 0o600
    _no_sentinel_anywhere(env, json.dumps(out))


def test_a_multi_field_form_writes_one_file_per_field(env):
    rid = _card(env, name="GHL_LOGIN", fields=["email", "password"])
    ss.submit(rid, {"email": "a@example.com", "password": SENTINEL}, store=env["store"], resume=False)
    assert (env["root"] / SEAT / "GHL_LOGIN_EMAIL").read_text() == "a@example.com"
    assert (env["root"] / SEAT / "GHL_LOGIN_PASSWORD").read_text() == SENTINEL
    assert ss.read(SEAT, "GHL_LOGIN", field="password") == SENTINEL


def test_an_overwrite_moves_the_old_value_to_prev(env):
    ss.submit(_card(env), {"value": "old-value"}, store=env["store"], resume=False)
    ss.submit(_card(env), {"value": SENTINEL}, store=env["store"], resume=False)
    assert (env["root"] / SEAT / "GHL_PASSWORD").read_text() == SENTINEL
    assert (env["root"] / SEAT / "GHL_PASSWORD.prev").read_text() == "old-value"


def test_a_symlink_at_the_target_is_refused_and_not_followed(env):
    rid = _card(env)
    elsewhere = env["tmp"] / "elsewhere"
    elsewhere.write_text("untouched")
    d = ss.seat_dir(SEAT)
    (d / "GHL_PASSWORD").symlink_to(elsewhere)
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 500
    assert elsewhere.read_text() == "untouched"
    assert env["store"].get(rid)["status"] == "pending"


def test_refusals_carry_no_value(env):
    rid = _card(env)
    for fields, status in [({"value": SENTINEL, "extra": SENTINEL}, 400), ({}, 400), ({"value": 5}, 400),
                           ({"value": ""}, 400), ({"value": "x" * (ss.MAX_VALUE_BYTES + 1)}, 400)]:
        with pytest.raises(ss.SecretError) as e:
            ss.submit(rid, fields, store=env["store"], resume=False)
        assert e.value.status == status and SENTINEL not in (e.value.code + e.value.detail)
    with pytest.raises(ss.SecretError) as e:
        ss.submit("apr_nope", {"value": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 404
    ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"value": "again"}, store=env["store"], resume=False)
    assert e.value.status == 409
    assert (env["root"] / SEAT / "GHL_PASSWORD").read_text() == SENTINEL, "a refused resubmit changes nothing"


def test_an_expired_form_is_refused(env):
    rid = _card(env, now=datetime.now(timezone.utc) - timedelta(hours=25))
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 410
    assert not (env["root"] / SEAT / "GHL_PASSWORD").exists()


def test_a_plain_card_is_not_a_form(env):
    rid = env["store"].create(from_agent=SEAT, question="ok?", worker_kind="pane")
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 404


def test_only_the_form_can_answer_the_card(env):
    """An Approve tap, a pick, words or any other writer cannot close a secure form with no value."""
    import watch_gateway as G
    rid = _card(env)
    for verb, extra in [("approve", {}), ("deny", {"text": "no"}), ("option", {"option_n": "1"}),
                        ("option", {"answer_text": "words"}), ("done", {}), ("respond", {"text": "x"})]:
        r = G.apply_answer(env["store"], rid, verb, fire=False, **extra)
        assert r["ok"] is False and r["status"] == 400, (verb, r)
    assert env["store"].record_answer(rid, "approve", None) is False
    assert env["store"].get(rid)["status"] == "pending"


def test_the_native_feed_leaves_secure_forms_out(env, monkeypatch):
    import watch_gateway as G
    rid = _card(env)
    other = env["store"].create(from_agent=SEAT, question="ok?", worker_kind="pane")
    monkeypatch.setattr(G, "ApprovalStore", lambda: env["store"])
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    ids = [r["id"] for r in G._pending_rows(None)]
    assert other in ids and rid not in ids


def test_a_dismissed_card_rolls_the_files_back(env, monkeypatch):
    rid = _card(env)
    ss.submit(_card(env, name="KEEP_ME"), {"value": "kept"}, store=env["store"], resume=False)
    env["store"].discard(rid, surface="web", reason="test")
    real = env["store"].get

    def pending_view(r):                  # the card read pending, then the dismiss landed before the answer
        row = real(r)
        return dict(row, status="pending") if r == rid else row
    monkeypatch.setattr(env["store"], "get", pending_view)
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 409
    assert not (env["root"] / SEAT / "GHL_PASSWORD").exists()
    assert (env["root"] / SEAT / "KEEP_ME").read_text() == "kept"


def test_an_otp_is_read_once_and_dies_after_ten_minutes(env):
    ss.submit(_card(env, name="LOGIN_CODE", kind="otp"), {"value": "123456"}, store=env["store"], resume=False)
    assert ss.read(SEAT, "LOGIN_CODE") == "123456"
    assert not (env["root"] / SEAT / "LOGIN_CODE").exists()
    with pytest.raises(ss.SecretError):
        ss.read(SEAT, "LOGIN_CODE")
    ss.submit(_card(env, name="LOGIN_CODE2", kind="otp"), {"value": "654321"}, store=env["store"], resume=False)
    with pytest.raises(ss.SecretError) as e:
        ss.read(SEAT, "LOGIN_CODE2", now=time.time() + ss.OTP_TTL_S + 5)
    assert e.value.status == 410 and not (env["root"] / SEAT / "LOGIN_CODE2").exists()


def test_a_password_stays_after_a_read(env):
    ss.submit(_card(env), {"value": SENTINEL}, store=env["store"], resume=False)
    assert ss.read(SEAT, "GHL_PASSWORD") == SENTINEL
    assert ss.read(SEAT, "GHL_PASSWORD") == SENTINEL
    assert SENTINEL not in (env["root"] / "audit.jsonl").read_text()


def test_sweep_retires_expired_forms_and_deletes_stale_codes(env):
    old = _card(env, name="OLD_FORM", now=datetime.now(timezone.utc) - timedelta(hours=25))
    live = _card(env, name="LIVE_FORM")
    ss.submit(_card(env, name="STALE_CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    p = env["root"] / SEAT / "STALE_CODE"
    t = time.time() - ss.OTP_TTL_S - 5
    os.utime(p, (t, t))
    out = ss.sweep(store=env["store"])
    assert out["retired"] == [old] and env["store"].get(live)["status"] == "pending"
    assert out["deleted"] == [f"{SEAT}/STALE_CODE"] and not p.exists()


def test_the_cli_takes_the_value_on_stdin_and_never_prints_it(env, monkeypatch, capsys):
    rid = _card(env)
    for raw in ['{"fields": {"value": ' + SENTINEL + '}}', SENTINEL, '{"fields": {"value": "' + SENTINEL + '", "x": 1}}']:
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert ss.main(["submit", "--card", rid]) == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"fields": {"value": SENTINEL}})))
    assert ss.main(["submit", "--card", rid]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out.strip().splitlines()[-1])["name"] == "GHL_PASSWORD"
    _no_sentinel_anywhere(env, out.out + out.err)


def test_the_fingerprint_key_is_per_install(env, monkeypatch):
    a = ss.fingerprint(SENTINEL.encode())
    assert a == ss.fingerprint(SENTINEL.encode()), "stable on one install"
    monkeypatch.setenv("ORCHESTRA_DIR", str(env["tmp"] / "other-install"))
    assert ss.fingerprint(SENTINEL.encode()) != a, "another install's key gives another fingerprint"


def test_secret_read_refuses_a_terminal_and_another_seat(env, monkeypatch, capsys):
    import secret_read
    import approval
    ss.submit(_card(env), {"value": SENTINEL}, store=env["store"], resume=False)
    monkeypatch.setattr(approval, "_caller_identities", lambda: None)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert secret_read.main(["GHL_PASSWORD", "--seat", SEAT]) == 3
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"another-seat"})
    assert secret_read.main(["GHL_PASSWORD", "--seat", SEAT]) == 4
    monkeypatch.setattr(approval, "_caller_identities", lambda: {SEAT})
    assert secret_read.main(["GHL_PASSWORD", "--seat", SEAT]) == 0
    out = capsys.readouterr()
    assert out.out == SENTINEL and SENTINEL not in out.err


def test_secret_request_files_the_card_as_the_caller(env, monkeypatch, capsys):
    import secret_request
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"someone-else"})
    assert secret_request.main(["--from", SEAT, "--name", "API_TOKEN", "--kind", "token", "--label", "x"]) == 4
    monkeypatch.setattr(approval, "_caller_identities", lambda: {SEAT})
    monkeypatch.setattr("approval_notify.notify", lambda rid, store=None: None)
    assert secret_request.main(["--from", SEAT, "--name", "API_TOKEN", "--kind", "token", "--label", "x"]) == 0
    rid = capsys.readouterr().out.strip().splitlines()[-1]
    assert env["store"].get(rid)["kind"] == "secret_form"


def test_an_expired_or_reshaped_form_is_withdrawn_and_asked_again(env):
    old = _card(env, now=datetime.now(timezone.utc) - timedelta(hours=25))
    new = _card(env)
    assert new != old and env["store"].get(old)["status"] == "retired"
    otp = _card(env, kind="otp")
    assert otp != new and env["store"].get(new)["status"] == "retired", "another kind is a new form"
    assert _card(env, kind="otp") == otp


def test_dedup_does_not_treat_underscore_as_a_wildcard(env):
    b = _card(env, name="ABXC")
    a = _card(env, name="AB_C")             # the pattern for AB_C would match ABXC's op_key if _ were a wildcard
    assert a != b and env["store"].get(b)["status"] == "pending"


@pytest.mark.parametrize("level", ["root", "seat"])
def test_a_symlinked_secrets_dir_is_refused_not_followed(env, level):
    rid = _card(env)
    outside = env["tmp"] / "synced"
    outside.mkdir()
    if level == "root":
        env["root"].parent.mkdir(parents=True, exist_ok=True)
        env["root"].symlink_to(outside)
    else:
        ss.seat_dir("other-seat")
        (env["root"] / SEAT).symlink_to(outside)
    with pytest.raises(ss.SecretError):
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert list(outside.iterdir()) == []
    assert env["store"].get(rid)["status"] == "pending"


def test_a_tampered_spec_cannot_aim_the_value_elsewhere(env):
    for spec in [dict(name="../../X", seat=SEAT, fields=["value"]), dict(name="OK_NAME", seat="other-seat", fields=["value"]),
                 dict(name="OK_NAME", seat=SEAT, fields=["../x"])]:
        rid = env["store"].create(from_agent=SEAT, question="q", worker_kind="pane", kind="secret_form",
                                  menu={"secret": dict(spec, kind="password",
                                                       expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())})
        with pytest.raises(ss.SecretError) as e:
            ss.submit(rid, {f: SENTINEL for f in spec["fields"]}, store=env["store"], resume=False)
        assert e.value.status in (400, 404)
    assert not any(SENTINEL in p.read_text() for p in env["tmp"].rglob("*") if p.is_file() and p.suffix != ".db"
                   and "secrets" in str(p) and p.name != "audit.jsonl")


def test_a_failed_store_restores_the_value_and_the_older_prev(env, monkeypatch):
    ss.submit(_card(env, name="LOGIN", fields=["email", "password"]), {"email": "v1", "password": "p1"},  # pragma: allowlist secret
              store=env["store"], resume=False)
    ss.submit(_card(env, name="LOGIN", fields=["email", "password"]), {"email": "v2", "password": "p2"},  # pragma: allowlist secret
              store=env["store"], resume=False)
    d = env["root"] / SEAT
    before = {p.name: p.read_text() for p in d.iterdir()}
    rid = _card(env, name="LOGIN", fields=["email", "password"])
    monkeypatch.setattr(env["store"], "record_answer", lambda *a, **k: False)   # the card was dismissed meanwhile
    with pytest.raises(ss.SecretError) as e:
        ss.submit(rid, {"email": SENTINEL, "password": SENTINEL}, store=env["store"], resume=False)
    assert e.value.status == 409
    assert {p.name: p.read_text() for p in d.iterdir()} == before


def test_a_failed_write_leaves_no_temp_file(env, monkeypatch):
    rid = _card(env)
    real = os.replace

    def boom(a, b):
        if ".tmp-" in str(a):
            raise OSError("disk full")
        return real(a, b)
    monkeypatch.setattr(ss.os, "replace", boom)
    with pytest.raises(OSError):
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert [p.name for p in (env["root"] / SEAT).iterdir()] == []


def test_a_new_one_time_code_keeps_no_copy_of_the_old(env):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "222222"}, store=env["store"], resume=False)
    assert sorted(p.name for p in (env["root"] / SEAT).iterdir()) == ["CODE"]


def test_a_new_form_carries_its_own_spec_not_the_withdrawn_one(env):
    _card(env)
    rid = _card(env, kind="otp", name="GHL_PASSWORD")
    assert ss.spec_of(env["store"].get(rid))["kind"] == "otp"


def test_an_audit_failure_stores_nothing_and_leaves_the_card_pending(env, monkeypatch):
    rid = _card(env, name="LOGIN_CODE", kind="otp")
    real = ss.audit

    def no_disk(event):
        if event.get("event") == "stored":
            raise OSError("disk full")
        return real(event)
    monkeypatch.setattr(ss, "audit", no_disk)
    with pytest.raises(OSError):
        ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert env["store"].get(rid)["status"] == "pending"
    assert [p.name for p in (env["root"] / SEAT).iterdir()] == []


def test_a_rolled_back_store_does_not_change_a_codes_kind(env, monkeypatch):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    rid = _card(env, name="CODE", kind="password")
    with monkeypatch.context() as m:
        m.setattr(env["store"], "record_answer", lambda *a, **k: False)   # the card was dismissed meanwhile
        with pytest.raises(ss.SecretError):
            ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
    assert ss.read(SEAT, "CODE") == "111111"
    assert not (env["root"] / SEAT / "CODE").exists(), "still a one-time code: deleted on its first read"


def test_a_resubmit_after_a_failed_answer_is_still_a_one_time_code(env, monkeypatch):
    rid = _card(env, name="CODE", kind="otp")
    real = env["store"].record_answer
    calls = []

    def locked_once(*a, **k):                 # the first try hits a locked db; the operator submits again
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(env["store"], "record_answer", locked_once)
    with pytest.raises(sqlite3.OperationalError):
        ss.submit(rid, {"value": "111111"}, store=env["store"], resume=False)
    ss.submit(rid, {"value": "222222"}, store=env["store"], resume=False)
    assert ss.read(SEAT, "CODE") == "222222"
    assert not (env["root"] / SEAT / "CODE").exists(), "the second store's line counts: deleted on its first read"


def test_a_code_replaced_by_another_kind_keeps_no_copy(env):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    ss.submit(_card(env, name="CODE", kind="password"), {"value": "pw"}, store=env["store"], resume=False)
    assert sorted(p.name for p in (env["root"] / SEAT).iterdir()) == ["CODE"]


@pytest.mark.parametrize("level", ["root", "seat"])
def test_sweep_does_not_follow_a_symlinked_dir(env, level):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    real = env["root"] if level == "root" else env["root"] / SEAT
    elsewhere = env["tmp"] / "elsewhere"
    real.rename(elsewhere)
    real.symlink_to(elsewhere)
    code = elsewhere / "CODE" if level == "seat" else elsewhere / SEAT / "CODE"
    t = time.time() - ss.OTP_TTL_S - 5
    os.utime(code, (t, t))
    out = ss.sweep(store=env["store"])
    assert out["deleted"] == [] and code.exists()


def test_sweep_keeps_a_password_that_replaced_a_code(env):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    ss.submit(_card(env, name="CODE", kind="password"), {"value": SENTINEL}, store=env["store"], resume=False)
    p = env["root"] / SEAT / "CODE"
    t = time.time() - ss.OTP_TTL_S - 5
    os.utime(p, (t, t))
    assert ss.sweep(store=env["store"])["deleted"] == []
    assert ss.read(SEAT, "CODE") == SENTINEL and ss.read(SEAT, "CODE") == SENTINEL


def test_a_password_sharing_a_codes_file_name_is_not_a_code(env):
    ss.submit(_card(env, name="GHL", kind="otp", fields=["code"]), {"code": "111111"}, store=env["store"],
              resume=False)                                     # writes GHL_CODE
    ss.submit(_card(env, name="GHL_CODE", kind="password"), {"value": SENTINEL}, store=env["store"], resume=False)
    p = env["root"] / SEAT / "GHL_CODE"
    t = time.time() - ss.OTP_TTL_S - 5
    os.utime(p, (t, t))
    assert ss.sweep(store=env["store"])["deleted"] == []
    assert ss.read(SEAT, "GHL_CODE") == SENTINEL and p.exists()


def test_a_code_sharing_a_passwords_file_name_is_read_once(env):
    ss.submit(_card(env, name="GHL_CODE", kind="password"), {"value": "pw"}, store=env["store"], resume=False)  # pragma: allowlist secret
    ss.submit(_card(env, name="GHL", kind="otp", fields=["code"]), {"code": "111111"}, store=env["store"],
              resume=False)                                     # the same file, now a one-time code
    assert ss.read(SEAT, "GHL_CODE") == "111111"
    assert not (env["root"] / SEAT / "GHL_CODE").exists()


def test_sweep_and_read_take_the_store_lock(env, monkeypatch):
    ss.submit(_card(env, name="CODE", kind="otp"), {"value": "111111"}, store=env["store"], resume=False)
    held = []
    real = ss._lock

    def tracking():
        held.append("lock")
        return real()
    monkeypatch.setattr(ss, "_lock", tracking)
    real_kinds = ss._file_kinds
    monkeypatch.setattr(ss, "_file_kinds", lambda: (held.append("kinds"), real_kinds())[1])
    ss.sweep(store=env["store"])
    assert held[:2] == ["lock", "kinds"], "sweep reads the kinds and deletes under the lock"
    held.clear()
    ss.read(SEAT, "CODE")
    assert held[:2] == ["lock", "kinds"], "read takes the kind under the lock"


_CHILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import secret_store as ss
from approval_schema import ApprovalStore
mode, rid, ready = sys.argv[2], sys.argv[3], sys.argv[4]
if mode == "waiting_for_lock":                 # killed before anything is written: nothing changes
    real_lock = ss._lock
    def lock(*a, **k):
        open(ready, "w").close(); time.sleep(20)
        return real_lock(*a, **k)
    ss._lock = lock
elif mode == "during_write":                   # killed between two field files: the store finishes
    real_w = ss._write_private
    def slow_w(path, data):
        real_w(path, data)
        if path.name == "GHL_PASSWORD":
            open(ready, "w").close(); time.sleep(2)
    ss._write_private = slow_w
elif mode == "after_stored_line":              # killed mid-store, after its audit line: the store finishes
    real = ss.audit
    def slow(e):
        out = real(e)
        if e.get("event") == "stored":
            open(ready, "w").close(); time.sleep(2)
        return out
    ss.audit = slow
elif mode == "during_answer":                  # killed while the answer is being written: it finishes
    real = ApprovalStore.record_answer
    def slow(self, *a, **k):
        open(ready, "w").close(); time.sleep(2)
        return real(self, *a, **k)
    ApprovalStore.record_answer = slow
else:                                          # killed while a refused answer rolls back: the rollback finishes
    def refused(self, *a, **k):
        open(ready, "w").close(); time.sleep(2)
        return False
    ApprovalStore.record_answer = refused
sys.stdin = __import__("io").StringIO(json.dumps({"fields": {"value": "new-value"}}))
sys.exit(ss.main(["submit", "--card", rid]))
'''


@pytest.mark.parametrize("mode", ["waiting_for_lock", "during_write", "after_stored_line", "during_answer", "refused_answer"])
def test_a_terminated_submit_either_finishes_or_changes_nothing(env, mode):
    import signal
    import subprocess
    ss.submit(_card(env), {"value": "older-value"}, store=env["store"], resume=False)
    ss.submit(_card(env), {"value": "current-value"}, store=env["store"], resume=False)   # older -> .prev
    d = env["root"] / SEAT
    before = {p.name: p.read_text() for p in d.iterdir()}
    rid = _card(env)
    ready = env["tmp"] / "ready"
    child = subprocess.Popen([sys.executable, "-c", _CHILD, os.path.dirname(__file__), mode, rid, str(ready)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=os.environ.copy())
    deadline = time.time() + 30
    while not ready.exists() and time.time() < deadline and child.poll() is None:
        time.sleep(0.05)
    assert ready.exists(), child.communicate(timeout=5)
    child.send_signal(signal.SIGTERM)
    out, _err = child.communicate(timeout=30)
    after = {p.name: p.read_text() for p in d.iterdir()}
    if mode in ("waiting_for_lock", "refused_answer"):
        assert after == before, "nothing written, or all of it undone, older value included"
        assert env["store"].get(rid)["status"] == "pending"
        assert child.returncode == 143
    else:
        assert after["GHL_PASSWORD"] == "new-value" and after["GHL_PASSWORD.prev"] == "current-value"  # pragma: allowlist secret
        assert env["store"].get(rid)["status"] == "answered" and json.loads(out)["status"] == 200
    assert not [n for n in after if ".aside-" in n or ".tmp-" in n]


def test_the_cli_answers_before_the_resume_runs(env, monkeypatch, capsys):
    """The API answers the form on the verdict line: a slow resume (a busy db, a pane inject) must come after it."""
    import approval_resume
    rid = _card(env)
    seen = []

    def resume(row, store):
        seen.append(capsys.readouterr().out)
    monkeypatch.setattr(approval_resume, "fire_resume", resume)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"fields": {"value": SENTINEL}})))
    monkeypatch.setattr(ss, "_store", lambda: env["store"])
    try:
        assert ss.main(["submit", "--card", rid]) == 0
    finally:
        signal_default()
    assert len(seen) == 1 and json.loads(seen[0].strip().splitlines()[-1])["status"] == 200, \
        "the verdict line is out before the resume starts"


_SLOW_RESUME = r'''
import io, json, sys, time
sys.path.insert(0, sys.argv[1])
import approval_resume
import secret_store as ss
approval_resume.fire_resume = lambda row, store: time.sleep(8)
sys.stdin = io.StringIO(json.dumps({"fields": {"value": "v"}}))
sys.exit(ss.main(["submit", "--card", sys.argv[2]]))
'''


def test_the_verdict_reaches_a_pipe_before_a_slow_resume(env):
    """stdout to the API is a pipe (block-buffered): the verdict must be flushed, not left for process exit."""
    import select
    import subprocess
    rid = _card(env)
    child = subprocess.Popen([sys.executable, "-c", _SLOW_RESUME, os.path.dirname(__file__), rid],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=os.environ.copy())
    try:
        ready, _, _ = select.select([child.stdout], [], [], 5)
        assert ready, "no verdict within 5 s: it waited for the resume"
        assert json.loads(child.stdout.readline())["status"] == 200
        assert child.poll() is None, "the resume is still running after the verdict"
    finally:
        child.kill()
        child.wait()


def test_a_submit_waits_for_the_store_lock_only_so_long(env, monkeypatch):
    import fcntl
    rid = _card(env)
    ss.seat_dir(SEAT)
    fd = os.open(env["root"] / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)                    # another store holds it
    monkeypatch.setattr(ss, "SUBMIT_LOCK_WAIT_S", 0.3)
    import threading
    got = []

    def run():
        try:
            ss.submit(rid, {"value": SENTINEL}, store=env["store"], resume=False)
            got.append(None)
        except ss.SecretError as err:
            got.append(err)
    t = threading.Thread(target=run, daemon=True)
    try:
        t.start()
        t.join(5)
        assert got, "the submit still waits for the lock after 5 s"
    finally:
        os.close(fd)                                  # release it (an unbounded wait then goes on and stores)
        t.join(30)
    assert got[0] is not None and (got[0].status, got[0].code) == (500, "busy")
    assert env["store"].get(rid)["status"] == "pending"
    assert [p.name for p in (env["root"] / SEAT).iterdir()] == []


def signal_default():
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    ss._TERM["armed"] = False


def test_the_card_question_is_the_label_and_the_push_says_secure_form(env):
    """The card already draws "Secure form" from its kind: the stored question is the label alone. The push (no
    card chrome around it) says what it is, and carries no quick-action button: only the form can answer it."""
    import approval_notify
    rid = _card(env)
    row = env["store"].get(rid)
    assert row["question"] == "Sign in to GoHighLevel"
    payload = approval_notify.build_payload(row, "token")
    assert payload["message"] == "Secure form: Sign in to GoHighLevel"
    assert "actions" not in payload, "a tap on an action would post an answer the gateway refuses"


def test_every_push_path_says_secure_form(env):
    """ntfy, the direct APNs banner and both Telegram texts have no card around them: each says what it is."""
    import apns_sender
    import approval_notify
    row = env["store"].get(_card(env))
    want = "Secure form: Sign in to GoHighLevel"
    assert approval_notify.push_text(row) == want
    assert apns_sender.card_from_approval(row)["body"] == want
    assert want in approval_notify._tg_text_for_approval(row)
    full = approval_notify._tg_full_card_text(row)
    digest = approval_notify._tg_digest_text([("approval", row)])
    for text in (full, digest):
        assert want in text
        assert "secure form on the OrchestraOS dashboard" in text and "never send" in text.lower()
        assert "Enter it in the secure form" not in text, "no option to pick: a reply with it is refused"
    for text in (full, digest):
        assert "reply to this message" not in text, "a reply here would put the secret in a chat"
    plain = dict(row, kind="approval", question="Deploy now?")
    assert approval_notify.push_text(plain) == "Deploy now?" == apns_sender.card_from_approval(plain)["body"]
    plain_digest = approval_notify._tg_digest_text([("approval", plain)])
    assert "not a secure form" not in plain_digest and "reply to this message" in plain_digest
    mixed = approval_notify._tg_digest_text([("approval", plain), ("approval", row)])
    assert "reply to this message" in mixed, "the plain card can still be answered by reply"
    assert "A secure form is answered only in its form on the OrchestraOS dashboard" in mixed
