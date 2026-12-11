"""The dashboard proxy (dashboard-proxy.js) waits for a parked seat's wake as long as the API does.

POST /api/agents/:id/wake sends nothing until the seat is up (about 15-25 s, up to 150 s), and the proxy's ordinary
/api/* socket timeout (30 s) would answer the browser 502 "upstream unreachable" for a wake that is still landing.
These run the REAL proxy under node in front of a stand-in API whose answers take longer than a shortened ordinary
timeout (ORCHESTRA_PROXY_API_TIMEOUT_MS): the wake still gets the API's answer, an ordinary POST still times out.
A missing node FAILS the test; missing root npm deps skip it.
"""
import http.server
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent   # the checkout: dashboard-proxy.js is at its root
HOLD_S = 2.0                                     # how long the stand-in API takes to answer
IDLE_MS = 700                                    # the shortened ordinary /api/* timeout under test


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        time.sleep(HOLD_S)                                     # nothing is sent until the answer is ready
        body = b'{"ok": true, "action": "resumed", "ms": 2000}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def proxy(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required to run dashboard-proxy.js; it is not on PATH")
    if subprocess.run([node, "-e", "require.resolve('ws')"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("the root npm deps (ws) are not installed; run `npm ci` at the checkout root")
    api_port, port = _free_port(), _free_port()
    api = http.server.ThreadingHTTPServer(("127.0.0.1", api_port), _Handler)
    api.daemon_threads = True
    threading.Thread(target=api.serve_forever, daemon=True).start()
    env = {**os.environ, "ORCHESTRA_API_PORT": str(api_port), "ORCHESTRA_DASHBOARD_PORT": str(port),
           "ORCHESTRA_DASHBOARD_HOST": "127.0.0.1", "ORCHESTRA_DIR": str(tmp_path),
           "ORCHESTRA_PROXY_API_TIMEOUT_MS": str(IDLE_MS)}
    proc = subprocess.Popen([node, str(ROOT / "dashboard-proxy.js")], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("the proxy did not start: " + (proc.stdout.read() if proc.stdout else ""))
    yield port
    proc.kill(); proc.wait(timeout=5)
    api.shutdown()


def _post(port, path):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
              .encode())
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    return data


def test_a_slow_wake_gets_the_apis_answer(proxy):
    data = _post(proxy, "/api/agents/dev-parked/wake")
    assert data.startswith(b"HTTP/1.1 200"), data[:200]
    assert b'"action": "resumed"' in data


def test_an_ordinary_post_still_times_out(proxy):
    # The control: the same wait on any other /api/* POST is cut at the ordinary timeout, so the wake above passed
    # because of its own timeout, not because the knob did nothing.
    data = _post(proxy, "/api/agents/dev-parked/other")
    assert data.startswith(b"HTTP/1.1 502"), data[:200]
    assert b"upstream unreachable" in data


def test_only_post_to_wake_gets_the_long_timeout(proxy):
    # A path that merely starts with "wake", or goes below it, keeps the ordinary timeout.
    for path in ("/api/agents/dev-parked/wake-later", "/api/agents/dev-parked/wake/x"):
        data = _post(proxy, path)
        assert data.startswith(b"HTTP/1.1 502"), (path, data[:200])
