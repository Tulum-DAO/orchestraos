"""The dev terminal's keepalive (dashboard-terminal-keepalive.js): one 20 s timer per socket, however often the pane
behind it is reincarnated, and none once the socket closes.

The reincarnation path in dashboard-proxy.js drops the socket's close/error listeners (they killed the old pty) and
attaches a new keepalive. It used to leave the first timer running forever, waking every 20 s after the socket closed
(codex-gm, PR #721 round 1). Runs the real module under node with setInterval/clearInterval counted; a missing node
FAILS the test rather than skipping it.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

RUNNER = r"""
const { EventEmitter } = require("events");
let live = 0;
const realSet = global.setInterval, realClear = global.clearInterval;
const timers = new Set();
global.setInterval = (fn, ms) => { const t = realSet(fn, ms); timers.add(t); live = timers.size; return t; };
global.clearInterval = (t) => { timers.delete(t); live = timers.size; realClear(t); };
const { attachTerminalKeepalive } = require(process.argv[1]);
const n = Number(process.argv[2]);
const ws = new EventEmitter();
ws.readyState = 1; ws.ping = () => {}; ws.send = () => {};
const seen = [];
attachTerminalKeepalive(ws, 20000);
seen.push(live);
for (let i = 0; i < n; i++) {
  // dashboard-proxy.js's reincarnation: the old pty's listeners go, a new keepalive is attached.
  ws.removeAllListeners("close"); ws.removeAllListeners("error");
  attachTerminalKeepalive(ws, 20000);
  seen.push(live);
}
ws.emit("close");
seen.push(live);
for (const t of timers) realClear(t);
process.stdout.write(JSON.stringify(seen));
"""


def _run(n):
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required to run dashboard-terminal-keepalive.js; it is not on PATH")
    r = subprocess.run([node, "-e", RUNNER, str(ROOT / "dashboard-terminal-keepalive.js"), str(n)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.parametrize("n", [0, 1, 3])
def test_one_live_timer_per_socket_across_reincarnations_and_none_after_close(n):
    seen = _run(n)
    assert seen[:-1] == [1] * (n + 1), f"live intervals after each attach: {seen[:-1]}"
    assert seen[-1] == 0, "the socket closed: no keepalive left running"


def test_the_proxy_uses_the_module():
    src = (ROOT / "dashboard-proxy.js").read_text()
    assert 'require("./dashboard-terminal-keepalive")' in src
    assert "function attachTerminalKeepalive" not in src, "one keepalive, in the module the test runs"
