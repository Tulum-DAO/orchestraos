"""chat_attach.py: a seat puts a file in the operator's chat through the gateway's POST /upload.

A loopback stand-in for the gateway records each request and answers as the uploads route does. The CLI runs as a
subprocess from an unrelated cwd, with the gateway URL and token file given by env (as `orchestra up` gives them).
"""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "chat_attach.py")
TOKEN = "test-bearer-for-chat-attach"


class _Gateway:
    def __init__(self, status=200, answer=None):
        self.requests, self.status, self.answer = [], status, answer
        gw = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                gw.requests.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                    "ctype": self.headers.get("Content-Type"), "body": body})
                out = gw.answer if gw.answer is not None else {
                    "ok": True, "path": "/data/state/uploads/1798000000_ab12cd.pdf",
                    "filename": "1798000000_ab12cd.pdf", "originalname": "Q4 report.pdf", "size": 14}
                raw = json.dumps(out).encode()
                self.send_response(gw.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def gw():
    g = _Gateway()
    yield g
    g.close()


@pytest.fixture()
def env(tmp_path, gw):
    tok = tmp_path / "watch-gateway-token"
    tok.write_text(TOKEN + "\n")
    e = dict(os.environ, WATCH_GATEWAY_URL=gw.url, WATCH_GATEWAY_TOKEN_FILE=str(tok), HOME=str(tmp_path / "home"))
    e.pop("WATCH_GATEWAY_UPLOAD_MAX", None)
    return e


def _run(env, *args, cwd):
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=env, cwd=str(cwd),
                          timeout=60)


def _file(tmp_path, name, data=b"%PDF-1.7 hello"):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def test_a_file_goes_up_with_the_bearer_and_prints_the_marker(env, gw, tmp_path):
    other = tmp_path / "some-seat-cwd"
    other.mkdir()
    pdf = _file(tmp_path, "Q4 report.pdf")
    r = _run(env, pdf, cwd=other)
    assert r.returncode == 0, r.stderr
    assert r.stdout == '[attached: "Q4 report.pdf" /data/state/uploads/1798000000_ab12cd.pdf (pdf, 14 B)]\n'
    [req] = gw.requests
    assert req["path"] == "/upload" and req["auth"] == f"Bearer {TOKEN}"
    assert req["ctype"].startswith("multipart/form-data; boundary=")
    assert b'name="file"; filename="Q4 report.pdf"' in req["body"]
    assert b"Content-Type: application/pdf" in req["body"] and b"%PDF-1.7 hello" in req["body"]


def test_the_token_is_never_printed(env, gw, tmp_path):
    ok = _run(env, _file(tmp_path, "a.png", b"\x89PNG data"), cwd=tmp_path)
    bad = _run(env, str(tmp_path / "missing.png"), cwd=tmp_path)
    gone = _run(dict(env, WATCH_GATEWAY_URL="http://127.0.0.1:9"), _file(tmp_path, "b.png", b"\x89PNG"), cwd=tmp_path)
    for r in (ok, bad, gone):
        assert TOKEN not in r.stdout + r.stderr


def test_over_the_cap_is_refused_before_anything_is_sent(env, gw, tmp_path):
    env = dict(env, WATCH_GATEWAY_UPLOAD_MAX="1024")
    big = _file(tmp_path, "big.mp4", b"x" * 2048)
    r = _run(env, big, cwd=tmp_path)
    assert r.returncode == 1 and r.stdout == ""
    assert "over the gateway's 1 KB cap" in r.stderr
    assert gw.requests == []


@pytest.mark.parametrize("name,data,why", [("notes.exe", b"MZ..", ".exe files are not taken"),
                                           ("empty.pdf", b"", "empty file")])
def test_a_type_or_empty_file_the_route_drops_is_refused_locally(env, gw, tmp_path, name, data, why):
    r = _run(env, _file(tmp_path, name, data), cwd=tmp_path)
    assert r.returncode == 1 and why in r.stderr
    assert gw.requests == []


def test_a_missing_file_and_a_directory_are_refused(env, gw, tmp_path):
    r = _run(env, str(tmp_path / "nope.pdf"), str(tmp_path), cwd=tmp_path)
    assert r.returncode == 1 and r.stderr.count("not a file") == 2
    assert gw.requests == []


def test_one_refusal_does_not_stop_the_others(env, gw, tmp_path):
    r = _run(env, str(tmp_path / "nope.pdf"), _file(tmp_path, "b.pdf"), cwd=tmp_path)
    assert r.returncode == 1
    assert r.stdout.count("[attached: ") == 1 and len(gw.requests) == 1


def test_a_gateway_refusal_is_reported_with_its_reason(tmp_path, env):
    g = _Gateway(status=413, answer={"ok": False, "error": "file exceeds 100MB cap"})
    try:
        r = _run(dict(env, WATCH_GATEWAY_URL=g.url), _file(tmp_path, "c.pdf"), cwd=tmp_path)
    finally:
        g.close()
    assert r.returncode == 1 and r.stdout == ""
    assert "gateway refused it (HTTP 413: file exceeds 100MB cap)" in r.stderr


def test_an_unreachable_gateway_is_a_refusal_not_a_traceback(env, tmp_path):
    r = _run(dict(env, WATCH_GATEWAY_URL="http://127.0.0.1:9"), _file(tmp_path, "d.pdf"), cwd=tmp_path)
    assert r.returncode == 1 and "gateway unreachable" in r.stderr and "Traceback" not in r.stderr


def test_no_token_file_is_a_refusal(env, gw, tmp_path):
    r = _run(dict(env, WATCH_GATEWAY_TOKEN_FILE=str(tmp_path / "no-token")), _file(tmp_path, "e.pdf"), cwd=tmp_path)
    assert r.returncode == 1 and "no gateway token" in r.stderr
    assert gw.requests == []


def test_the_marker_matches_the_shape_the_apps_read(env, gw, tmp_path):
    gw.answer = {"ok": True, "path": "/d/state/uploads/1798000001_zz99yy.jpeg", "filename": "1798000001_zz99yy.jpeg",
                 "originalname": "IMG 0001.JPEG", "size": 3 * 1048576 + 1}
    r = _run(env, _file(tmp_path, "IMG 0001.JPEG", b"\xff\xd8\xff jpeg"), cwd=tmp_path)
    assert r.stdout.strip() == '[attached: "IMG 0001.JPEG" /d/state/uploads/1798000001_zz99yy.jpeg (jpeg, 3.0 MB)]'


def test_no_arguments_is_a_usage_error(env, tmp_path):
    r = _run(env, cwd=tmp_path)
    assert r.returncode == 2 and "chat_attach.py <file>" in r.stderr


def test_the_gateway_parser_reads_back_the_exact_name(tmp_path):
    # The real aiohttp multipart parser the gateway's handle_upload uses, on names that break a plain filename=.
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    sys.path.insert(0, HERE)
    import chat_attach as CA

    async def h(req):
        f = await (await req.multipart()).next()
        return web.json_response({"name": f.name, "filename": f.filename, "data": (await f.read()).decode()})

    async def go(names):
        app = web.Application()
        app.router.add_post("/upload", h)
        out = []
        async with TestClient(TestServer(app)) as c:
            for n in names:
                b, body = CA._multipart(n, b"DATA")
                r = await c.post("/upload", data=body, headers={"Content-Type": f"multipart/form-data; boundary={b}"})
                out.append(await r.json())
        return out

    names = ["a;b;c.pdf", 'Q4 "final".pdf', "caf\u00e9 men\u00fa.pdf", "\\lead.pdf", "100%41.pdf", "a b.pdf"]
    for n, got in zip(names, asyncio.run(go(names))):
        assert got == {"name": "file", "filename": n, "data": "DATA"}, (n, got)


def test_the_allow_list_matches_the_uploads_route():
    sys.path.insert(0, HERE)
    import chat_attach as CA
    ts = open(os.path.join(os.path.dirname(HERE), "api", "src", "routes", "uploads.ts")).read()
    block = re.search(r"const ALLOWED_EXTS = new Set\(\[(.*?)\]\)", ts, re.S).group(1)
    assert set(re.findall(r"'([a-z0-9]+)'", block)) == set(CA.ALLOWED_EXTS)


def test_an_unreadable_file_is_a_refusal_and_the_rest_still_go(env, gw, tmp_path):
    locked = _file(tmp_path, "locked.pdf")
    os.chmod(locked, 0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user that reads any file")
        r = _run(env, locked, _file(tmp_path, "ok.pdf"), cwd=tmp_path)
    finally:
        os.chmod(locked, 0o600)
    assert r.returncode == 1 and "cannot read it (PermissionError)" in r.stderr and "Traceback" not in r.stderr
    assert r.stdout.count("[attached: ") == 1


def test_a_port_that_does_not_speak_http_is_a_refusal(env, tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def garbage():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b"SSH-2.0-not-http\r\n")
        c.close()

    threading.Thread(target=garbage, daemon=True).start()
    try:
        r = _run(dict(env, WATCH_GATEWAY_URL=f"http://127.0.0.1:{srv.getsockname()[1]}"), _file(tmp_path, "f.pdf"),
                 cwd=tmp_path)
    finally:
        srv.close()
    assert r.returncode == 1 and "gateway unreachable" in r.stderr and "Traceback" not in r.stderr


@pytest.mark.parametrize("answer", [{"ok": True, "path": "/d/u/x.pdf", "filename": "x.pdf", "size": "lots"},
                                    {"ok": True, "path": "relative/x.pdf"},
                                    {"ok": True, "path": "/d/u/x.pdf", "originalname": 'a"\nb.pdf', "size": 9}])
def test_an_odd_gateway_answer_never_breaks_the_line(env, gw, tmp_path, answer):
    gw.answer = answer
    r = _run(env, _file(tmp_path, "g.pdf"), cwd=tmp_path)
    assert "Traceback" not in r.stderr
    if answer["path"].startswith("/"):
        assert r.returncode == 0
        assert re.fullmatch(r'\[attached: "[^"\n]*" /d/u/x\.pdf \(pdf, \d+ (B|KB|MB)\)\]\n', r.stdout), r.stdout
    else:
        assert r.returncode == 1 and "usable stored path" in r.stderr


@pytest.mark.parametrize("n,label", [(512, "512 B"), (1024, "1 KB"), (105472, "103 KB"), (1048576, "1.0 MB"),
                                     (1310720, "1.3 MB"), (1153434, "1.1 MB"), (104857600, "100.0 MB")])
def test_the_size_label_matches_the_apps(n, label):
    # agent-send.ts humanSize: (n / 1048576).toFixed(1); a tie such as 1.25 rounds up there
    sys.path.insert(0, HERE)
    import chat_attach as CA
    assert CA.human(n) == label


def test_a_gateway_url_without_a_scheme_is_a_refusal(env, gw, tmp_path):
    r = _run(dict(env, WATCH_GATEWAY_URL="127.0.0.1:9091"), _file(tmp_path, "h.pdf"), cwd=tmp_path)
    assert r.returncode == 1 and "gateway unreachable" in r.stderr and "Traceback" not in r.stderr


def test_a_bad_cap_setting_means_the_default(env, gw, tmp_path):
    r = _run(dict(env, WATCH_GATEWAY_UPLOAD_MAX="100MB"), _file(tmp_path, "i.pdf"), cwd=tmp_path)
    assert r.returncode == 0 and "Traceback" not in r.stderr


@pytest.mark.parametrize("status,answer,why", [
    (200, ["not", "a", "dict"], "usable stored path"),
    (200, {"ok": True, "path": "/d/u/with space.pdf"}, "usable stored path"),
    (400, {"ok": False, "error": "line one\nline two"}, "HTTP 400: line one line two)"),
])
def test_odd_answers_are_one_line_refusals(env, tmp_path, status, answer, why):
    g = _Gateway(status=status, answer=answer)
    try:
        r = _run(dict(env, WATCH_GATEWAY_URL=g.url), _file(tmp_path, "j.pdf"), cwd=tmp_path)
    finally:
        g.close()
    assert r.returncode == 1 and why in r.stderr and "Traceback" not in r.stderr
    assert r.stderr.count("\n") == 1


def test_a_reply_without_a_display_name_shows_the_cleaned_local_name(env, gw, tmp_path):
    gw.answer = {"ok": True, "path": "/d/u/1_x.pdf", "filename": "1_x.pdf", "size": 9}
    r = _run(env, _file(tmp_path, "inv\u202eoice   2024.pdf"), cwd=tmp_path)
    assert r.stdout == '[attached: "invoice 2024.pdf" /d/u/1_x.pdf (pdf, 9 B)]\n'
