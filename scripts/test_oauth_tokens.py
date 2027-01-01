"""One-button Connect: the refresh owner (scripts/oauth_tokens.py), connect_token.py and connect_revoke.py.

Fenced with connect_testkit: the token endpoint is the in-process FakeGoogle; nothing reaches the network.
"""
import json
import os
import stat
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_revoke  # noqa: E402
import connect_testkit as K  # noqa: E402
import connect_token  # noqa: E402
import oauth_tokens as ot  # noqa: E402
import secret_store as ss  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    e = K.fenced(monkeypatch, tmp_path)
    monkeypatch.setattr(ot, "_CACHE", {})
    rid = K.card(e["store"])
    value = {"refresh_token": K.SENTINEL_REFRESH, "provider": "google",
             "client_ref": {"seat": K.CLIENT_SEAT, "name": K.CLIENT_NAME}, "scopes": ["gmail.readonly"],
             "account": K.ACCOUNT, "hd": K.HD, "obtained_at": "2027-01-01T00:00:00+00:00"}
    ss.store_connected(rid, json.dumps(value), store=e["store"], resume=False)
    e["card"] = rid
    return e


def _audit(env):
    return [json.loads(line) for line in (env["root"] / "audit.jsonl").read_text().splitlines()]


def _refresh_posts(env):
    return [f for u, f in env["google"].posts if f.get("grant_type") == "refresh_token"]


def _connect_cards(env):
    c = env["store"]._conn()
    try:
        return [dict(r) for r in c.execute("SELECT * FROM approval_requests WHERE kind='connect' AND status='pending'")]
    finally:
        c.close()


def _no_secret_in_audit(env):
    text = (env["root"] / "audit.jsonl").read_text()
    assert not [s for s in K.secret_values() + ("SENTINEL-rotated-refresh-6c3d",) if s in text]


def test_an_access_token_is_refreshed_with_the_stored_token_and_the_client(env):
    assert ot.access_token(K.SEAT, K.TOKEN_NAME) == K.SENTINEL_ACCESS
    form = _refresh_posts(env)[0]
    assert form["refresh_token"] == K.SENTINEL_REFRESH and form["client_id"] == K.CLIENT_ID
    assert form["client_secret"] == K.SENTINEL_SECRET
    line = [a for a in _audit(env) if a["event"] == "token_refreshed"][-1]
    assert line["fp"] == ss.fingerprint(K.SENTINEL_REFRESH.encode()) and line["name"] == K.TOKEN_NAME
    _no_secret_in_audit(env)


def test_the_access_token_is_kept_in_memory_only(env):
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    assert len(_refresh_posts(env)) == 1, "the second call is served from memory"
    for p in env["data"].rglob("*"):
        if p.is_file():
            assert K.SENTINEL_ACCESS.encode() not in p.read_bytes(), p


def test_a_near_expiry_token_is_refreshed_again(env):
    import time
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    ot.access_token(K.SEAT, K.TOKEN_NAME, now=time.time() + 3599 - ot.LEEWAY_S + 1)
    assert len(_refresh_posts(env)) == 2


def test_a_new_refresh_token_rotates_the_file(env):
    env["google"].refresh_answer = (200, {"access_token": K.SENTINEL_ACCESS, "expires_in": 3599,
                                          "refresh_token": "SENTINEL-rotated-refresh-6c3d"})
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    f = env["root"] / K.SEAT / K.TOKEN_NAME
    assert json.loads(f.read_text())["refresh_token"] == "SENTINEL-rotated-refresh-6c3d"
    assert json.loads((f.parent / f"{K.TOKEN_NAME}.prev").read_text())["refresh_token"] == K.SENTINEL_REFRESH
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    rot = [a for a in _audit(env) if a["event"] == "stored"][-1]
    assert rot["surface"] == "refresh" and rot["kind"] == "oauth_refresh"
    assert rot["fp"] == ss.fingerprint(b"SENTINEL-rotated-refresh-6c3d")
    _no_secret_in_audit(env)


def test_invalid_grant_marks_it_dead_and_files_one_reconnect_card_per_day(env):
    env["google"].refresh_answer = (400, {"error": "invalid_grant"})
    with pytest.raises(ot.TokenError) as e:
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    assert e.value.code == "dead" and "filed" in e.value.detail
    assert [a for a in _audit(env) if a["event"] == "token_dead"][-1]["reason"] == "invalid_grant"
    cards = _connect_cards(env)
    assert len(cards) == 1 and json.loads(cards[0]["menu"])["connect"]["account"] == K.ACCOUNT
    n = len(env["google"].posts)
    for _ in range(3):
        with pytest.raises(ot.TokenError) as e:
            ot.access_token(K.SEAT, K.TOKEN_NAME)
        assert e.value.code == "dead"
    assert len(env["google"].posts) == n, "a dead token is refused without another call"
    assert len([a for a in _audit(env) if a["event"] == "reconnect_carded"]) == 1
    assert len(_connect_cards(env)) == 1
    _no_secret_in_audit(env)


def test_a_dead_token_recards_again_only_after_24_h(env):
    import time
    env["google"].refresh_answer = (400, {"error": "invalid_grant"})
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME, now=time.time() + ot.RECARD_S - 60)
    assert len([a for a in _audit(env) if a["event"] == "reconnect_carded"]) == 1
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME, now=time.time() + ot.RECARD_S + 60)
    assert len([a for a in _audit(env) if a["event"] == "reconnect_carded"]) == 2


def test_a_new_connect_brings_a_dead_token_back(env):
    env["google"].refresh_answer = (400, {"error": "invalid_grant"})
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    rid = _connect_cards(env)[0]["id"]
    value = json.loads((env["root"] / K.SEAT / K.TOKEN_NAME).read_text())
    ss.store_connected(rid, json.dumps(dict(value, refresh_token="SENTINEL-rotated-refresh-6c3d")),
                       store=env["store"], resume=False)
    env["google"].refresh_answer = None
    assert ot.access_token(K.SEAT, K.TOKEN_NAME) == K.SENTINEL_ACCESS


def test_another_provider_error_is_not_dead(env):
    env["google"].refresh_answer = (500, {"error": "backend_error"})
    with pytest.raises(ot.TokenError) as e:
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    assert e.value.code == "refresh_failed" and not [a for a in _audit(env) if a["event"] == "token_dead"]


def test_a_name_that_is_not_a_connect_token_is_refused(env):
    d = ss.seat_dir(K.SEAT)
    ss._write_private(d / "PLAIN_SECRET", b"x")
    with pytest.raises(ot.TokenError) as e:
        ot.access_token(K.SEAT, "PLAIN_SECRET")
    assert e.value.code == "not_connected"
    with pytest.raises(ot.TokenError):
        ot.access_token("seat-b", K.TOKEN_NAME)


# ---- connect_token.py ---------------------------------------------------------------------------------

def test_connect_token_pipes_the_access_token_only(env, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert connect_token.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 0
    out = capsys.readouterr()
    assert out.out == K.SENTINEL_ACCESS and K.SENTINEL_REFRESH not in out.out + out.err


def test_connect_token_refuses_a_terminal(env, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert connect_token.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 3
    assert K.SENTINEL_ACCESS not in capsys.readouterr().out and _refresh_posts(env) == []


def test_connect_token_is_own_seat_only(env, capsys, monkeypatch):
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"seat-b"})
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert connect_token.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 4
    assert capsys.readouterr().out == "" and _refresh_posts(env) == []


def test_connect_token_says_dead_with_exit_5(env, capsys, monkeypatch):
    env["google"].refresh_answer = (400, {"error": "invalid_grant"})
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert connect_token.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 5
    out = capsys.readouterr()
    assert out.out == "" and "REFUSED: dead" in out.err


# ---- connect_revoke.py --------------------------------------------------------------------------------

def _make_prev(env, old_rt="SENTINEL-older-refresh-17cc"):
    """A .prev beside the token (what a re-Connect or a rotation leaves): the older token is still live at Google."""
    f = env["root"] / K.SEAT / K.TOKEN_NAME
    cur = json.loads(f.read_text())
    ss._write_private(f.with_name(f"{K.TOKEN_NAME}.prev"), json.dumps(dict(cur, refresh_token=old_rt)).encode())


def _revokes(env):
    return [f["token"] for u, f in env["google"].posts if u.endswith("/revoke")]


def test_revoke_calls_google_first_then_deletes_the_token_and_its_prev(env, capsys):
    _make_prev(env)
    rid = K.card(env["store"], name=K.TOKEN_NAME)          # an open re-Connect card for the same NAME
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 0
    assert _revokes(env) == [K.SENTINEL_REFRESH, "SENTINEL-older-refresh-17cc"]
    left = sorted(p.name for p in (env["root"] / K.SEAT).iterdir())
    assert left == [], f"every copy deleted, nothing kept aside: {left}"
    line = [a for a in _audit(env) if a["event"] == "revoked"][-1]
    assert line["name"] == K.TOKEN_NAME and line["files"] == [K.TOKEN_NAME, f"{K.TOKEN_NAME}.prev"]
    assert env["store"].get(rid)["status"] != "pending"
    out = capsys.readouterr()
    assert K.SENTINEL_REFRESH not in out.out + out.err
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    _no_secret_in_audit(env)


def test_a_revoke_google_refuses_exits_non_zero_keeps_the_token_aside_and_the_sweep_retries(env, capsys):
    env["google"].revoke_status = 400
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 6
    assert "revoke_failed" in capsys.readouterr().err
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists(), "the seat can no longer use it"
    aside = [p for p in (env["root"] / K.SEAT).iterdir() if ".revoke-pending-" in p.name]
    assert len(aside) == 1 and stat.S_IMODE(aside[0].stat().st_mode) == 0o600
    assert [a for a in _audit(env) if a["event"] == "revoke_failed"][-1]["provider_status"] == {K.TOKEN_NAME: 400}
    assert not [a for a in _audit(env) if a["event"] == "revoked"]
    ss.sweep(store=env["store"])                             # still refused: kept
    assert aside[0].exists()
    env["google"].revoke_status = 200
    ss.sweep(store=env["store"])                             # confirmed: deleted
    assert not aside[0].exists()
    line = [a for a in _audit(env) if a["event"] == "revoked"][-1]
    assert line["retried"] is True and line["name"] == K.TOKEN_NAME
    _no_secret_in_audit(env)


DEAD = (400, {"error": "invalid_token", "error_description": "Token expired or revoked"})


def test_a_prev_google_already_killed_counts_as_revoked(env, capsys):
    """review r2: after a re-Connect the .prev is the dead token; Google answers 400 invalid_token for it."""
    _make_prev(env)
    env["google"].revoke_answers = {"SENTINEL-older-refresh-17cc": DEAD}
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 0
    assert sorted(p.name for p in (env["root"] / K.SEAT).iterdir()) == [], "nothing kept aside"
    line = [a for a in _audit(env) if a["event"] == "revoked"][-1]
    assert line["provider_status"] == {K.TOKEN_NAME: 200, f"{K.TOKEN_NAME}.prev": 400}
    assert not [a for a in _audit(env) if a["event"] == "revoke_failed"]


def test_a_pending_revoke_google_answers_invalid_token_is_deleted_by_the_sweep(env):
    env["google"].revoke_status = 503
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 6
    aside = [p for p in (env["root"] / K.SEAT).iterdir() if ".revoke-pending-" in p.name]
    assert len(aside) == 1
    env["google"].revoke_answers = {K.SENTINEL_REFRESH: DEAD}
    ss.sweep(store=env["store"])
    assert not aside[0].exists()
    assert [a for a in _audit(env) if a["event"] == "revoked"][-1]["retried"] is True


def test_a_400_that_is_not_invalid_token_is_not_a_confirmed_revoke(env):
    env["google"].revoke_answers = {K.SENTINEL_REFRESH: (400, {"error": "invalid_request"})}
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 6
    assert [p for p in (env["root"] / K.SEAT).iterdir() if ".revoke-pending-" in p.name]


def test_only_the_unconfirmed_file_goes_aside(env):
    _make_prev(env)
    env["google"].revoke_answers = {"SENTINEL-older-refresh-17cc": (503, {})}
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 6
    left = sorted(p.name for p in (env["root"] / K.SEAT).iterdir())
    assert len(left) == 1 and left[0].startswith(f".{K.TOKEN_NAME}.prev.revoke-pending-"), left


def test_an_unconfirmed_token_replaced_mid_revoke_is_kept_aside(env, monkeypatch):
    """review r2 low: a new Connect replaced the file while the revoke was in flight and Google did not confirm."""
    real = env["google"].http_post
    f = env["root"] / K.SEAT / K.TOKEN_NAME

    def racing(url, form, timeout=15.0):
        if url.endswith("/revoke"):
            cur = json.loads(f.read_text())
            ss._write_private(f, json.dumps(dict(cur, refresh_token="SENTINEL-new-connect-9a1b")).encode())
            return 503, {}
        return real(url, form, timeout)
    import connect_flow
    monkeypatch.setattr(connect_flow, "HTTP_POST", racing)
    with pytest.raises(ot.TokenError):
        ot.revoke(K.SEAT, K.TOKEN_NAME)
    assert json.loads(f.read_text())["refresh_token"] == "SENTINEL-new-connect-9a1b", "the new Connect is untouched"
    aside = [p for p in (env["root"] / K.SEAT).iterdir() if ".revoke-pending-" in p.name]
    assert len(aside) == 1 and json.loads(aside[0].read_text())["refresh_token"] == K.SENTINEL_REFRESH
    assert stat.S_IMODE(aside[0].stat().st_mode) == 0o600


def test_a_refresh_that_lands_after_a_revoke_returns_no_token(env, monkeypatch):
    """review r2 low: NAME revoked while its refresh was in flight: the seat gets not_connected, nothing cached."""
    def revoke_then_answer(form):
        (env["root"] / K.SEAT / K.TOKEN_NAME).unlink()
        return None
    env["google"].on_refresh = revoke_then_answer
    with pytest.raises(ot.TokenError) as e:
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    assert e.value.code == "not_connected"
    assert (K.SEAT, K.TOKEN_NAME) not in ot._CACHE


def test_a_secure_form_store_during_a_slow_revoke_is_not_busy(env, monkeypatch):
    import threading
    import time
    started, release = threading.Event(), threading.Event()
    real = env["google"].http_post

    def slow(url, form, timeout=15.0):
        if url.endswith("/revoke"):
            started.set()
            assert release.wait(30)
        return real(url, form, timeout)
    import connect_flow
    monkeypatch.setattr(connect_flow, "HTTP_POST", slow)
    t = threading.Thread(target=lambda: ot.revoke(K.SEAT, K.TOKEN_NAME))
    t.start()
    try:
        assert started.wait(10)
        form = ss.request(seat=K.SEAT, name="OTHER_PASSWORD", kind="password", label="x", purpose="",
                          store=env["store"])
        t0 = time.monotonic()
        ss.submit(form, {"value": "v-example"}, store=env["store"], resume=False)
        assert time.monotonic() - t0 < 5, "the store waited on the revoke"
    finally:
        release.set()
        t.join(30)


def test_revoke_is_own_seat_only(env, monkeypatch):
    import approval
    monkeypatch.setattr(approval, "_caller_identities", lambda: {"seat-b"})
    assert connect_revoke.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 4
    assert (env["root"] / K.SEAT / K.TOKEN_NAME).exists() and env["google"].posts == []


# ---- the store lock is never held across the provider call (fleet lead ruling B) -------------------------

def test_a_secure_form_store_during_a_slow_refresh_is_not_busy(env):
    import threading
    import time
    started, release = threading.Event(), threading.Event()

    def slow(form):
        started.set()
        assert release.wait(30), "the test never released the refresh"
        return None
    env["google"].on_refresh = slow
    got = {}
    t = threading.Thread(target=lambda: got.setdefault("tok", ot.access_token(K.SEAT, K.TOKEN_NAME)))
    t.start()
    try:
        assert started.wait(10), "the refresh never reached the provider"
        form = ss.request(seat=K.SEAT, name="OTHER_PASSWORD", kind="password", label="x", purpose="",
                          store=env["store"])
        t0 = time.monotonic()
        out = ss.submit(form, {"value": "v-example"}, store=env["store"], resume=False)
        assert time.monotonic() - t0 < 5, "the store waited on the refresh"
        assert out["name"] == "OTHER_PASSWORD"
    finally:
        release.set()
        t.join(30)
    assert got["tok"] == K.SENTINEL_ACCESS


def _rotate_elsewhere(env, new_rt):
    """What another process does meanwhile: it stores a newer refresh token for the same NAME."""
    with ss._lock(10):
        value = json.loads((env["root"] / K.SEAT / K.TOKEN_NAME).read_text())
        ot._rotate_locked(K.SEAT, K.TOKEN_NAME, dict(value, refresh_token=new_rt))


def test_a_rotation_made_meanwhile_is_kept_not_overwritten(env):
    def race(form):
        _rotate_elsewhere(env, "SENTINEL-theirs-refresh-41aa")
        return 200, {"access_token": K.SENTINEL_ACCESS, "expires_in": 3599,
                     "refresh_token": "SENTINEL-ours-refresh-93bb"}
    env["google"].on_refresh = race
    assert ot.access_token(K.SEAT, K.TOKEN_NAME) == K.SENTINEL_ACCESS
    value = json.loads((env["root"] / K.SEAT / K.TOKEN_NAME).read_text())
    assert value["refresh_token"] == "SENTINEL-theirs-refresh-41aa"


def test_invalid_grant_for_a_token_replaced_meanwhile_retries_with_the_new_one(env):
    seen = []

    def race(form):
        seen.append(form["refresh_token"])
        if len(seen) == 1:
            _rotate_elsewhere(env, "SENTINEL-theirs-refresh-41aa")
            return 400, {"error": "invalid_grant"}
        return None
    env["google"].on_refresh = race
    assert ot.access_token(K.SEAT, K.TOKEN_NAME) == K.SENTINEL_ACCESS
    assert seen == [K.SENTINEL_REFRESH, "SENTINEL-theirs-refresh-41aa"]
    assert not [a for a in _audit(env) if a["event"] == "token_dead"]


def test_the_audit_is_read_once_per_locked_step(env, monkeypatch):
    calls = []
    real = ss._audit_lines
    monkeypatch.setattr(ss, "_audit_lines", lambda: calls.append(1) or real())
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    assert len(calls) == 2, f"{len(calls)} reads of the audit for one refresh (snapshot + record)"
