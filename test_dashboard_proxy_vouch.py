"""The dashboard proxy's combo-proxy vouch (dashboard-proxy-vouch.js).

A vouched request may open the web terminal, a shell into a seat's pane. Only a loopback peer that names a user and
carries the shared secret (timing-safe) counts. Every other shape is refused, and none of them may THROW: the check
runs in the proxy's upgrade handler, where a throw takes the whole dashboard down.
Runs the real module under node; a missing node FAILS the test rather than skipping it.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
SECRET = "test-proxy-secret-0001"  # pragma: allowlist secret (a test fixture value)

RUNNER = r"""
const { comboProxyVouched } = require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
const out = cases.map((c) => {
  const req = { headers: c.headers, socket: { remoteAddress: c.peer } };
  try { return { name: c.name, ok: comboProxyVouched(req, c.file) }; }
  catch (e) { return { name: c.name, threw: String(e && e.code || e) }; }
});
process.stdout.write(JSON.stringify(out));
"""


def _node():
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required to run dashboard-proxy-vouch.js; it is not on PATH")
    return node


def _run(cases):
    r = subprocess.run([_node(), "-e", RUNNER, str(ROOT / "dashboard-proxy-vouch.js"), json.dumps(cases)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return {c["name"]: c for c in json.loads(r.stdout)}


@pytest.fixture
def secret_file(tmp_path):
    f = tmp_path / "secret"
    f.write_text(SECRET + "\n")
    os.chmod(f, 0o600)
    return str(f)


def _case(name, file, peer="127.0.0.1", **headers):
    h = {"x-orchestra-user": "owner", "x-orchestra-proxy-auth": SECRET}
    for k, v in headers.items():
        k = k.replace("_", "-")
        if v is None:
            h.pop(k, None)
        else:
            h[k] = v
    return {"name": name, "file": file, "peer": peer, "headers": h}


def test_only_the_loopback_proxy_with_the_secret_and_a_user_is_vouched(secret_file, tmp_path):
    same_len_multibyte = "é" + SECRET[1:]          # same string length, more UTF-8 bytes (a latin1 header byte)
    cases = [
        _case("vouched", secret_file),
        _case("ipv6 loopback", secret_file, peer="::1"),
        _case("off the box", secret_file, peer="100.64.0.9"),
        _case("no secret header", secret_file, x_orchestra_proxy_auth=None),
        _case("wrong secret", secret_file, x_orchestra_proxy_auth="guess"),
        _case("same length, other bytes", secret_file, x_orchestra_proxy_auth=SECRET[:-1] + "2"),
        _case("same length, multibyte", secret_file, x_orchestra_proxy_auth=same_len_multibyte),
        _case("no user named", secret_file, x_orchestra_user=None),
        _case("no secret file", str(tmp_path / "absent")),
    ]
    got = _run(cases)
    for c in cases:
        assert "threw" not in got[c["name"]], f'{c["name"]} threw {got[c["name"]].get("threw")}'
    assert {n for n, r in got.items() if r["ok"]} == {"vouched", "ipv6 loopback"}


def test_a_secret_file_others_can_read_is_ignored(secret_file):
    os.chmod(secret_file, 0o644)
    assert _run([_case("world-readable", secret_file)])["world-readable"] == {"name": "world-readable", "ok": False}


def test_an_empty_secret_file_vouches_for_nobody(tmp_path):
    f = tmp_path / "empty"
    f.write_text("\n")
    os.chmod(f, 0o600)
    assert _run([_case("empty file", str(f), x_orchestra_proxy_auth="")])["empty file"]["ok"] is False
    assert _run([_case("empty file, any header", str(f), x_orchestra_proxy_auth="x")])["empty file, any header"]["ok"] is False


def test_safe_equal_compares_bytes_and_never_throws():
    js = r"""
const { safeEqual } = require(process.argv[1]);
const r = [];
for (const [a, b] of [["abc", "abc"], ["abc", "abd"], ["ébc", "abc"], ["", ""], ["a", ""]]) {
  try { r.push(safeEqual(a, b)); } catch (e) { r.push("threw " + e.code); }
}
process.stdout.write(JSON.stringify(r));
"""
    out = subprocess.run([_node(), "-e", js, str(ROOT / "dashboard-proxy-vouch.js")], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, False, False, True, False]


def test_the_proxy_uses_the_byte_safe_compare_for_both_checks():
    src = (ROOT / "dashboard-proxy.js").read_text()
    assert 'require("./dashboard-proxy-vouch")' in src
    assert "timingSafeEqual(" not in src, "every compare goes through safeEqual (a raw call can throw on a crafted header)"
