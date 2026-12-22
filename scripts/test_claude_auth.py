"""Sign in to Claude from the phone: the sign-in core (claude_auth). A fake `claude` on PATH stands in for the CLI and
writes a fake credentials file into a temp CLAUDE_CONFIG_DIR; no test runs the real login or touches ~/.claude."""
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import claude_auth as CA  # noqa: E402

GOOD_URL = ("https://claude.com/cai/oauth/authorize?code=true&client_id=x&response_type=code"
            "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&state=abc")
CODE = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-ab#XyZ0123456789abcdefghijkl"

# Prints the link the way CLI 2.1.284 does (OSC-8 + colour), waits at the prompt, then acts on FAKE_MODE.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
cfg = os.environ["CLAUDE_CONFIG_DIR"]; mode = os.environ.get("FAKE_MODE", "ok")
if sys.argv[1:2] == ["-p"]:
    if os.environ.get("FAKE_VERIFY") == "fail" or os.environ.get("ANTHROPIC_API_KEY") \
            or os.path.exists(os.path.join(os.getcwd(), ".claude")):
        sys.exit(1)                     # an API key or a project's settings would answer without the login
    print("OK"); sys.exit(0)
url = os.environ.get("FAKE_URL", "")
if mode == "nourl":
    print("Opening browser to sign in", flush=True); time.sleep(60); sys.exit(0)
sys.stdout.write("Opening browser to sign in…\r\nIf the browser didn't open, visit: \x1b]8;;" + url + "\x07\x1b[94m"
                 + url + "\x1b[39m\x1b]8;;\x07\r\nPaste code here if prompted > ")
sys.stdout.flush()
code = sys.stdin.readline().strip()
open(os.path.join(cfg, "typed-code"), "w").write(code)
if mode == "reject":
    print("Login failed: Request failed with status code 400", flush=True); time.sleep(60); sys.exit(0)
if mode == "nosave":
    print("Login successful", flush=True); sys.exit(0)
if mode == "rewrite":                   # another seat refreshes its access token: same login, same expiry
    d = json.load(open(os.path.join(cfg, ".credentials.json")))
    d["claudeAiOauth"]["accessToken"] = "refreshed-elsewhere"
    json.dump(d, open(os.path.join(cfg, ".credentials.json"), "w")); time.sleep(60); sys.exit(0)
if mode == "stale":
    exp = int((time.time() - 3600) * 1000)
else:
    exp = int((time.time() + 30 * 86400) * 1000)
json.dump({"claudeAiOauth": {"accessToken": "fake", "refreshToken": "fake", "expiresAt": exp,
                             "refreshTokenExpiresAt": exp}}, open(os.path.join(cfg, ".credentials.json"), "w"))
print("Login successful", flush=True)
if mode == "linger":
    time.sleep(60)
sys.exit(0)
'''


@pytest.fixture
def lab(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"; cfg.mkdir()
    bindir = tmp_path / "bin"; bindir.mkdir()
    (bindir / "claude").write_text(FAKE); (bindir / "claude").chmod(0o755)
    old = int((time.time() + 3600) * 1000)                  # the current login: one hour left
    (cfg / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": old,
                                                                          "expiresAt": old}}))
    env = {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "CLAUDE_CONFIG_DIR": str(cfg), "FAKE_URL": GOOD_URL,
           "HOME": str(tmp_path)}
    assert shutil.which("claude", path=env["PATH"]) == str(bindir / "claude")
    monkeypatch.setattr(CA, "CODE_WAIT_S", 8)
    return cfg, env


def signin(env, **kw):
    s = CA.SignIn(env=env, **kw)
    return s


def test_start_hands_out_the_link_and_waits_for_the_code(lab):
    cfg, env = lab
    s = signin(env)
    st, body = s.start()
    try:
        assert st == 200 and body["url"] == GOOD_URL and body["episode"].startswith("ep_") and body["expires_at"]
        assert s.status()["state"] == "awaiting_code" and s.status()["episode"] == body["episode"]
        st2, body2 = s.start()
        assert st2 == 200 and body2["episode"] == body["episode"], "one sign-in at a time: a second Start is the same"
    finally:
        s.close()


def test_a_good_code_signs_in_by_effect(lab):
    cfg, env = lab
    s = signin(env)
    ep = s.start()[1]["episode"]
    st, body = s.code(ep, "  " + CODE + "\n")
    assert (st, body) == (200, {"result": "signed_in"})
    assert (cfg / "typed-code").read_text() == CODE, "trimmed, typed into the process"
    assert s.status()["state"] == "signed_in"
    st, body = s.code(ep, CODE)
    assert st == 409 and body == {"result": "not_sent", "reason": "no sign-in waiting"}, "a second send never retries"


def test_a_login_that_lingers_after_saving_still_signs_in(lab):
    cfg, env = lab
    env["FAKE_MODE"] = "linger"
    s = signin(env)
    ep = s.start()[1]["episode"]
    assert s.code(ep, CODE) == (200, {"result": "signed_in"})


def test_a_rejected_code_is_422_in_plain_words_and_ends_the_sign_in(lab):
    cfg, env = lab
    env["FAKE_MODE"] = "reject"
    s = signin(env)
    ep = s.start()[1]["episode"]
    st, body = s.code(ep, CODE)
    assert st == 422 and body["result"] == "failed"
    assert body["reason"] == "That code was already used or expired. Tap Start again for a fresh one."
    assert s.code(ep, CODE)[0] == 409, "the process is gone: a resend is not_sent"
    assert s.status()["state"] == "failed"


def test_a_bad_shape_is_refused_before_it_reaches_the_process(lab):
    cfg, env = lab
    s = signin(env)
    ep = s.start()[1]["episode"]
    try:
        for bad in ("", "abc", "code with spaces 1234567890", "x" * 600, CODE + ";rm"):
            st, body = s.code(ep, bad)
            assert st == 422 and body["result"] == "failed", bad
        assert not (cfg / "typed-code").exists()
        assert s.status()["state"] == "awaiting_code", "a mistyped code leaves the sign-in open"
    finally:
        s.close()


def test_wrong_episode_or_none_waiting_is_not_sent(lab):
    cfg, env = lab
    s = signin(env)
    assert s.code("ep_nope", CODE)[0] == 409
    ep = s.start()[1]["episode"]
    try:
        st, body = s.code("ep_other", CODE)
        assert st == 409 and body["result"] == "not_sent"
        assert not (cfg / "typed-code").exists()
    finally:
        s.close()


def test_the_sign_in_times_out(lab):
    cfg, env = lab
    now = [time.time()]
    s = signin(env, clock=lambda: now[0])
    ep = s.start()[1]["episode"]
    now[0] += CA.EPISODE_TTL_S + 1
    assert s.code(ep, CODE)[0] == 409
    assert s.status()["state"] == "failed" and "timed out" in s.status()["reason"]


def test_a_link_to_another_host_is_refused(lab):
    cfg, env = lab
    env["FAKE_URL"] = "https://claude.com.evil.example/oauth?x=1"
    st, body = signin(env).start()
    assert st == 502 and "not Claude's" in body["error"]


def test_no_link_is_a_502(lab, monkeypatch):
    cfg, env = lab
    env["FAKE_MODE"] = "nourl"
    monkeypatch.setattr(CA, "URL_WAIT_S", 2)
    st, body = signin(env).start()
    assert st == 502 and "no link" in body["error"]


def test_nothing_saved_or_an_old_login_or_no_answer_is_not_signed_in(lab):
    cfg, env = lab
    for mode, verify, word in (("nosave", None, "no new login"), ("stale", None, "out of date"),
                               ("ok", "fail", "did not answer")):
        env["FAKE_MODE"] = mode
        if verify:
            env["FAKE_VERIFY"] = verify
        if mode == "stale":             # a login that expired before Start: the new one is later, but still past
            gone = int((time.time() - 7200) * 1000)
            (cfg / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": gone,
                                                                                  "expiresAt": gone}}))
        s = signin(env)
        ep = s.start()[1]["episode"]
        st, body = s.code(ep, CODE)
        assert st == 422 and word in body["reason"], (mode, body)


def test_the_code_never_appears_in_a_body_or_the_status(lab):
    cfg, env = lab
    env["FAKE_MODE"] = "reject"
    s = signin(env)
    ep = s.start()[1]["episode"]
    out = [s.code(ep, CODE), s.status()]
    assert CODE not in json.dumps(out) and CODE.split("#")[0] not in json.dumps(out)


def test_login_state_from_the_refresh_expiry(tmp_path):
    p = tmp_path / "c.json"
    now = 1_800_000_000
    for left, want in ((100 * 3600, "ok"), (10 * 3600, "expiring"), (-60, "expired")):
        p.write_text(json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": (now + left) * 1000}}))
        assert CA.login_state(now, p)[0] == want
    p.write_text("{}")
    assert CA.login_state(now, p) == ("expired", None)


def test_url_allowlist():
    assert CA.allowed_url(GOOD_URL) and CA.allowed_url("https://platform.claude.com/x")
    assert CA.allowed_url("https://console.anthropic.com/x") and CA.allowed_url("https://claude.ai/x")
    for bad in ("http://claude.com/x", "https://claude.com.evil.example/x", "https://evilclaude.com/x",
                "https://example.com/?u=https://claude.com", "javascript:alert(1)"):
        assert not CA.allowed_url(bad), bad
    raw = "visit: \x1b]8;;" + GOOD_URL + "\x07\x1b[94m" + GOOD_URL + "\x1b[39m\x1b]8;;\x07\r\nPaste code here if prompted > "
    assert CA.extract_url(raw) == GOOD_URL


def test_a_rewrite_of_the_same_login_is_not_a_sign_in(lab):
    cfg, env = lab
    env["FAKE_MODE"] = "rewrite"
    s = signin(env)
    ep = s.start()[1]["episode"]
    st, body = s.code(ep, CODE)
    assert st == 422 and body["result"] == "failed", body


def test_the_test_question_runs_with_the_login_only(lab, tmp_path, monkeypatch):
    cfg, env = lab
    env["ANTHROPIC_API_KEY"] = "sk-test-not-real"  # pragma: allowlist secret
    (tmp_path / "proj" / ".claude").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "proj")
    s = signin(env)
    ep = s.start()[1]["episode"]
    assert s.code(ep, CODE) == (200, {"result": "signed_in"}), "no API key and not this project's directory"


def test_a_failed_write_ends_the_process(lab, monkeypatch):
    cfg, env = lab
    s = signin(env)
    ep = s.start()[1]["episode"]
    runner = s.ep["runner"]
    monkeypatch.setattr(runner, "write", lambda t: (_ for _ in ()).throw(OSError("pty gone")))
    st, body = s.code(ep, CODE)
    assert st == 422 and runner.closed and runner.exited() is not None


def test_an_exit_seen_after_the_pty_closed_is_still_reaped(lab, monkeypatch):
    """The pty can hit EOF before the process is reaped: the outcome is read from the exit, not "did not finish"."""
    cfg, env = lab
    env["FAKE_MODE"] = "nosave"
    s = signin(env)
    ep = s.start()[1]["episode"]
    runner = s.ep["runner"]
    real, calls = runner.exited, []

    def late():                         # the first looks see no exit yet, as when EOF wins the race
        calls.append(1)
        return None if len(calls) <= 3 else real()
    monkeypatch.setattr(runner, "read", lambda wait: False)
    monkeypatch.setattr(runner, "exited", late)
    st, body = s.code(ep, CODE)
    assert st == 422 and "no new login" in body["reason"], body


def test_an_unexpected_error_mid_sign_in_ends_the_episode(lab, monkeypatch):
    """signing_in has no expiry: a crash inside it must still end the episode, or every later Start is refused."""
    cfg, env = lab
    s = signin(env)
    ep = s.start()[1]["episode"]
    runner = s.ep["runner"]
    monkeypatch.setattr(s, "_advanced", lambda ep: 1 / 0)     # raises inside the wait, before any other kill
    st, body = s.code(ep, CODE)
    assert st == 422 and "ZeroDivisionError" in body["reason"] and CODE not in json.dumps(body), body
    assert runner.closed and runner.exited() is not None and s.status()["state"] == "failed"   # closed: only kill()
    monkeypatch.setattr(s, "_advanced", CA.SignIn._advanced.__get__(s))
    assert s.start()[1]["episode"] != ep
    s.close()


def test_a_backslash_or_control_char_link_is_refused():
    assert not CA.allowed_url("https://evil.example\\@claude.ai/x")
    assert not CA.allowed_url("https://claude.ai/x\x07y")
