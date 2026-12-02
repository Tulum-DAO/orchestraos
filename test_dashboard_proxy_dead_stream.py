"""dashboard-proxy.js proxyTo: an upstream that dies mid-response ends the browser's response too.

2026-12-01: the API restart at 21:57Z closed every stream it was serving, but proxyTo only piped the API's response
into the browser's. A pipe whose source dies without ending never ends its destination, so each browser kept a
silent, open connection: EventSource saw no error, never reconnected, and a chat send then had no stream to bring
its rows back (Shaw's lost row, 24 min, until a seat switch reopened the streams).

These cases run proxyTo itself, cut verbatim out of dashboard-proxy.js, under node, between a real upstream and a
real client. A missing node FAILS the test rather than skipping it.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

HARNESS = r"""
const http = require("http");
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const pick = (name) => {
  const line = src.split("\n").find((l) => l.startsWith("function " + name + "("));
  if (!line) throw new Error("no function " + name + " in dashboard-proxy.js");
  return line;
};
// The proxy's own functions, verbatim. http.request is wrapped only to keep a handle on the upstream request.
let lastUpstream = null;
const realRequest = http.request;
http.request = (...a) => { lastUpstream = realRequest(...a); return lastUpstream; };
eval(pick("orchestraPeer") + "\n" + pick("proxyTo") + "\nglobalThis.proxyTo = proxyTo;");
const mode = process.argv[2];
let crashed = null;
process.on("uncaughtException", (e) => { crashed = e.code || e.message; });

const BIG = 8 * 1024 * 1024;
const upstream = http.createServer((req, res) => {
  if (mode === "big-body") {                      // an ordinary, complete response: every byte must arrive
    res.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": String(BIG) });
    res.end(Buffer.alloc(BIG, 120));
    return;
  }
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  res.write(": hello\n\n");
  if (mode === "upstream-dies") setTimeout(() => req.socket.destroy(), 150);   // the API restarts mid-stream
});
upstream.listen(0, "127.0.0.1", () => {
  const proxy = http.createServer((req, res) => proxyTo("http://127.0.0.1:" + upstream.address().port, req, res, 30000));
  proxy.listen(0, "127.0.0.1", () => {
    const t0 = Date.now();
    let closedAt = null, firstByte = false, bytes = 0, complete = null;
    const creq = http.get({ host: "127.0.0.1", port: proxy.address().port, path: "/api/agents/x/transcript/stream" }, (cres) => {
      cres.on("data", (d) => {
        bytes += d.length;
        if (!firstByte && mode === "error-after-headers") setTimeout(() => lastUpstream.emit("error", new Error("boom")), 50);
        firstByte = true;
      });
      if (mode === "big-body") {                    // a slow reader, so the proxy is still flushing when the API ends
        cres.pause();
        setTimeout(() => cres.resume(), 300);
      }
      cres.on("close", () => { if (closedAt === null) closedAt = Date.now() - t0; complete = cres.complete; });
    });
    creq.on("error", () => { if (closedAt === null) closedAt = Date.now() - t0; });
    setTimeout(() => {
      process.stdout.write(JSON.stringify({ firstByte, closedAt, crashed, bytes, complete, want: BIG }));
      process.exit(0);
    }, 2500);
  });
});
"""


def _run(mode):
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required to run dashboard-proxy.js's proxyTo; it is not on PATH")
    out = subprocess.run([node, "-e", HARNESS, str(ROOT / "dashboard-proxy.js"), mode],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


def test_the_browser_stream_closes_when_the_api_dies_mid_stream():
    got = _run("upstream-dies")
    assert got["firstByte"], got                     # the stream was flowing through the proxy
    assert got["closedAt"] is not None and got["closedAt"] < 1500, got   # and it ended, so EventSource reconnects
    assert got["crashed"] is None, got


def test_an_upstream_error_after_the_headers_closes_the_browser_stream_without_throwing():
    got = _run("error-after-headers")
    assert got["firstByte"], got
    assert got["crashed"] is None, got               # never writeHead after the headers went out
    assert got["closedAt"] is not None, got


def test_a_live_stream_stays_open_while_the_api_keeps_it_open():
    got = _run("upstream-stays")
    assert got["firstByte"] and got["closedAt"] is None and got["crashed"] is None, got


def test_a_complete_response_still_arrives_whole():
    """The close handler must not cut a response the API finished: only an incomplete one is ended early."""
    got = _run("big-body")
    assert got["bytes"] == got["want"] and got["complete"] is True and got["crashed"] is None, got
