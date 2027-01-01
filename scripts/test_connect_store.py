"""One-button Connect: the episode store (scripts/connect_store.py).

Fenced: a scratch data dir (ORCHESTRA_DIR) and HOME, no approvals db, no network. Each guard has its own test.
"""
import json
import os
import stat
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_store as cs  # noqa: E402

CARD = "apr_connect_test_1"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    return {"root": tmp_path / "data" / "state" / "secrets", "tmp": tmp_path}


def _new(now=1000.0, **kw):
    args = dict(card_id=CARD, seat="seat-a", provider="google", name="GMAIL_TOKEN_A", scopes=["gmail.readonly"],
                expected_account="reader@example.com", expected_hd="example.com", device="dev-1:phone", now=now)
    args.update(kw)
    return cs.create(**args)


def _file(env, ep):
    return env["root"] / ".connect" / f"{ep['id']}.json"


def test_an_episode_is_a_0600_file_in_a_0700_dir_and_keeps_only_the_launch_hash(env):
    ep, launch = _new()
    f = _file(env, ep)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700
    assert launch and launch not in f.read_text(), "the launch token is hashed at rest"
    assert json.loads(f.read_text())["launch_hash"] == cs._hash(launch)


def test_a_symlinked_connect_dir_is_refused_and_not_followed(env):
    elsewhere = env["tmp"] / "elsewhere"
    elsewhere.mkdir()
    env["root"].mkdir(parents=True)
    (env["root"] / ".connect").symlink_to(elsewhere)
    with pytest.raises(Exception):
        _new()
    assert list(elsewhere.iterdir()) == []


def test_a_launch_token_opens_once_and_draws_state_pkce_and_nonce(env):
    ep, launch = _new()
    got, opened, reason = cs.launch(launch, "google", now=1010.0)
    assert reason is None and got["id"] == ep["id"]
    assert len(opened["state"]) >= 43 and len(opened["nonce"]) >= 43
    stored = json.loads(_file(env, ep).read_text())
    assert stored["status"] == "opened" and stored["state_hash"] == cs._hash(opened["state"])
    assert opened["state"] not in _file(env, ep).read_text(), "only the state's hash is kept"
    assert opened["challenge"] == cs.pkce_challenge(stored["verifier"])
    assert stored["verifier"] not in json.dumps(opened), "the verifier never leaves the store"


def test_a_launch_token_is_single_use(env):
    _ep, launch = _new()
    assert cs.launch(launch, "google", now=1010.0)[2] is None
    assert cs.launch(launch, "google", now=1011.0)[2] == "launch_used"


def test_a_launch_token_expires_after_120_s(env):
    _ep, launch = _new()
    assert cs.launch(launch, "google", now=1000.0 + cs.LAUNCH_TTL_S + 1)[2] == "expired"
    assert cs.launch(launch, "google", now=1000.0 + 5)[2] == "launch_used", "burned by the expired try"


def test_an_unknown_or_other_provider_launch_token_is_refused(env):
    _ep, launch = _new()
    assert cs.launch("x" * 43, "google", now=1010.0)[2] == "launch_unknown"
    assert cs.launch(launch, "github", now=1010.0)[2] == "launch_unknown"
    assert cs.launch(None, "google", now=1010.0)[2] == "launch_unknown"


def _opened(env, now=1000.0):
    ep, launch = _new(now=now)
    _, opened, reason = cs.launch(launch, "google", now=now + 1)
    assert reason is None
    return ep, opened


def test_the_state_is_taken_once(env):
    ep, opened = _opened(env)
    got, reason = cs.take_state(opened["state"], "google", now=1100.0)
    assert reason is None and got["id"] == ep["id"]
    assert cs.take_state(opened["state"], "google", now=1101.0)[1] == "state_used"


def test_an_unknown_state_is_refused(env):
    _opened(env)
    assert cs.take_state("y" * 43, "google", now=1100.0) == (None, "state_unknown")
    assert cs.take_state("", "google", now=1100.0) == (None, "state_unknown")


def test_an_expired_state_fails_and_is_burned(env):
    _ep, opened = _opened(env)
    assert cs.take_state(opened["state"], "google", now=1000.0 + cs.EPISODE_TTL_S + 1)[1] == "expired"
    assert cs.take_state(opened["state"], "google", now=1100.0)[1] == "state_used"


def test_a_state_for_another_provider_is_unknown_and_burned(env):
    _ep, opened = _opened(env)
    assert cs.take_state(opened["state"], "github", now=1100.0) == (None, "state_unknown")
    assert cs.take_state(opened["state"], "google", now=1100.0)[1] == "state_used"


def test_the_cookie_binds_the_state(env):
    _ep, opened = _opened(env)
    c = cs.cookie_value(opened["state"])
    assert opened["state"] not in c
    assert cs.cookie_matches(opened["state"], c)
    assert not cs.cookie_matches(opened["state"], None)
    assert not cs.cookie_matches(opened["state"], "")
    assert not cs.cookie_matches(opened["state"], cs.cookie_value("z" * 43))
    assert stat.S_IMODE((env["root"] / ".connect" / ".cookie_key").stat().st_mode) == 0o600


def test_pkce_is_s256_rfc7636_appendix_b(env):
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # pragma: allowlist secret (RFC 7636 test vector)
    challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"  # pragma: allowlist secret (RFC 7636 test vector)
    assert cs.pkce_challenge(verifier) == challenge


def test_finish_drops_the_verifier_and_nonce_and_the_view_has_no_secret(env):
    ep, opened = _opened(env)
    cs.finish(ep["id"], "ok", account_masked="r•••@example.com")
    stored = json.loads(_file(env, ep).read_text())
    assert stored["verifier"] is None and stored["nonce"] is None
    view = cs.public_view(stored, now=1100.0)
    assert view["state"] == "ok" and view["account_masked"] == "r•••@example.com"
    assert not ({"verifier", "nonce", "state_hash", "launch_hash"} & set(view))


def test_the_view_says_expired_after_ten_minutes(env):
    ep, _launch = _new()
    assert cs.public_view(cs.get(ep["id"]), now=1000.0 + cs.EPISODE_TTL_S + 1)["state"] == "expired"
    assert cs.public_view(cs.get(ep["id"]), now=1001.0)["state"] == "pending"


def test_old_episodes_are_swept(env):
    old, _ = _new(now=1000.0)
    _new(now=1000.0 + cs.KEEP_S + 5)
    assert cs.get(old["id"]) is None


def test_a_bad_episode_id_is_not_found(env):
    assert cs.get("../secrets") is None and cs.get("cep_short") is None


def test_two_first_launches_at_once_make_one_cookie_key(env, monkeypatch):
    """Both see no key, then race to make it: the second look under the store lock finds the first one's."""
    import threading
    barrier = threading.Barrier(2, timeout=10)
    first = set()
    real_read = cs._read_key

    def read(p):
        me = threading.get_ident()
        got = real_read(p)
        if got is None and me not in first:
            first.add(me)
            barrier.wait()               # both threads have seen "no key" before either writes
        return got
    writes = []
    real_write = cs.ss._write_private

    def write(path, data):
        if path.name == ".cookie_key":
            writes.append(1)
        return real_write(path, data)
    monkeypatch.setattr(cs, "_read_key", read)
    monkeypatch.setattr(cs.ss, "_write_private", write)
    vals = []
    ts = [threading.Thread(target=lambda: vals.append(cs.cookie_value("s" * 43))) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert len(vals) == 2 and vals[0] == vals[1]
    assert writes == [1], f"the key was written {len(writes)} times"


def test_a_forged_or_stale_index_file_finds_nothing(env):
    ep, launch = _new()
    forged = "f" * 43
    cs._write_index("state_hash", cs._hash(forged), ep["id"])      # points at a real episode whose hash differs
    assert cs.take_state(forged, "google", now=1010.0) == (None, "state_unknown")
    cs._write_index("launch_hash", cs._hash(forged), ep["id"])
    assert cs.launch(forged, "google", now=1010.0)[2] == "launch_unknown"
    assert cs.launch(launch, "google", now=1010.0)[2] is None, "the real launch still works"


def test_index_files_go_with_their_swept_episode(env):
    old, _ = _new(now=1000.0)
    d = env["root"] / ".connect"
    assert (d / f"L-{old['launch_hash']}").exists()
    _new(now=1000.0 + cs.KEEP_S + 5)
    assert not (d / f"L-{old['launch_hash']}").exists()
