"""GET /pending-approvals and every other large JSON route go out gzipped when the client asks (gm msg_cab150a4, 12-15).

The watch showed "Can't reach the gateway": the feed was 214 KB of plain JSON even with Accept-Encoding: gzip, and over
the phone relay (~35-40 KB/s) two fetches met the watch's 12 s timeout. The gateway's gzip middleware compresses a whole
JSON body of GZIP_MIN_BYTES or more when Accept-Encoding allows gzip, with Vary: Accept-Encoding. An old client, a small
body, a refusal (q=0), text, a stream and a file go out exactly as before.
"""
import asyncio
import gzip
import json
import os
import sys

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scripts.watch_gateway as G  # noqa: E402

BIG = {"ok": True, "pending": [{"id": f"apr_{i:04d}", "summary": "Decide by: 18:00 · words " * 40} for i in range(200)]}
SMALL = {"ok": True, "pending": []}


def _mini_app(tmp_path):
    big_file = tmp_path / "big.json"
    big_file.write_text(json.dumps(BIG))

    async def big(request):
        return web.json_response(BIG)

    async def small(request):
        return web.json_response(SMALL)

    async def text(request):
        return web.Response(text="x" * 50_000, content_type="text/plain")

    async def stream(request):
        r = web.StreamResponse(headers={"Content-Type": "application/json"})
        await r.prepare(request)
        await r.write(json.dumps(BIG).encode())
        await r.write_eof()
        return r

    async def file(request):
        return web.FileResponse(big_file)

    async def encoded(request):
        r = web.Response(body=gzip.compress(json.dumps(BIG).encode()), content_type="application/json")
        r.headers["Content-Encoding"] = "gzip"
        return r

    app = web.Application(middlewares=[G.gzip_middleware_factory()])
    for path, h in (("/big", big), ("/small", small), ("/text", text), ("/stream", stream), ("/file", file),
                    ("/encoded", encoded)):
        app.router.add_get(path, h)
    return app


def _get(make_app, path, headers=None):
    """(status, headers, RAW bytes on the wire, nothing decoded by the client). A fresh app per call: an aiohttp app
    belongs to the loop it first ran on."""
    async def go():
        async with TestClient(TestServer(make_app()), auto_decompress=False) as c:
            r = await c.get(path, headers=headers or {}, skip_auto_headers=("Accept-Encoding",))
            return r.status, r.headers, await r.read()
    return asyncio.run(go())


GZ = {"Accept-Encoding": "gzip, deflate"}     # what URLSession sends


def test_a_big_json_body_is_gzipped_for_a_client_that_asks(tmp_path):
    st, h, raw = _get(lambda: _mini_app(tmp_path), "/big", GZ)
    plain = json.dumps(BIG).encode()
    assert st == 200 and h.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in h.get("Vary", "")
    assert json.loads(gzip.decompress(raw)) == BIG
    assert len(raw) * 5 < len(plain), (len(raw), len(plain))
    assert int(h["Content-Length"]) == len(raw)


def test_an_old_client_or_a_refusal_gets_the_same_plain_json(tmp_path):
    app = lambda: _mini_app(tmp_path)  # noqa: E731
    for headers in ({}, {"Accept-Encoding": "identity"}, {"Accept-Encoding": "gzip;q=0"},
                    {"Accept-Encoding": "br"}, {"Accept-Encoding": "gzip;q=0, deflate"}):
        st, h, raw = _get(app, "/big", headers)
        assert st == 200 and "Content-Encoding" not in h, headers
        assert json.loads(raw) == BIG
        assert "Accept-Encoding" in h.get("Vary", ""), headers   # a cache must still key on it


def test_small_bodies_text_streams_files_and_encoded_bodies_are_untouched(tmp_path):
    app = lambda: _mini_app(tmp_path)  # noqa: E731
    st, h, raw = _get(app, "/small", GZ)
    assert "Content-Encoding" not in h and "Vary" not in h and json.loads(raw) == SMALL
    for path in ("/text", "/stream", "/file"):
        st, h, raw = _get(app, path, GZ)
        assert st == 200 and h.get("Content-Encoding") is None, path
        assert len(raw) >= 50_000, path
    st, h, raw = _get(app, "/encoded", GZ)
    assert h.get("Content-Encoding") == "gzip" and json.loads(gzip.decompress(raw)) == BIG   # not gzipped twice


def test_head_carries_the_gzipped_length_and_no_body(tmp_path):
    async def go():
        async with TestClient(TestServer(_mini_app(tmp_path)), auto_decompress=False) as c:
            g = await c.get("/big", headers=GZ, skip_auto_headers=("Accept-Encoding",))
            graw = await g.read()
            h = await c.head("/big", headers=GZ, skip_auto_headers=("Accept-Encoding",))
            return g.headers, graw, h.status, h.headers, await h.read()
    gh, graw, st, hh, hraw = asyncio.run(go())
    assert st == 200 and hh.get("Content-Encoding") == "gzip" and hraw == b""
    assert int(hh["Content-Length"]) == len(graw) == int(gh["Content-Length"])


def test_accepts_gzip():
    yes = ("gzip", "gzip, deflate", "deflate, gzip;q=0.5", "GZIP", "*", "x-gzip", "br, gzip;q=1.0")
    no = ("", None, "identity", "br", "gzip;q=0", "gzip;q=0.0", "*;q=0", "gzip;q=abc", "gzipx", "gzip;q=0, *",
          "*, gzip;q=0")
    for v in yes:
        assert G._accepts_gzip(v), v
    for v in no:
        assert not G._accepts_gzip(v), v


def test_the_live_feed_route_is_gzipped_and_still_scoped(monkeypatch, tmp_path):
    """build_app wires the middleware in front of the scope check: the real GET /pending-approvals handler, a big feed."""
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(G, "resolve_principal", lambda request: (
        {"id": "dev-read", "label": "watch", "scopes": ["read"]}
        if request.headers.get("Authorization") == "Bearer ok" else None))
    monkeypatch.setattr(G, "_pending_rows", lambda request: BIG["pending"])

    async def _noop(app):
        return None
    # build_app's background loops read paths fixed at import (live state): never started here.
    for hook in ("_start_pending_model_switches", "_start_attention_detector", "_start_supervision",
                 "_stop_pending_model_switches", "_stop_attention_detector"):
        monkeypatch.setattr(G, hook, _noop)
    app = G.build_app
    st, h, raw = _get(app, "/pending-approvals", {**GZ, "Authorization": "Bearer ok"})
    assert st == 200 and h.get("Content-Encoding") == "gzip"
    assert json.loads(gzip.decompress(raw)) == {"ok": True, "pending": BIG["pending"]}
    st, h, raw = _get(app, "/pending-approvals", {"Authorization": "Bearer ok"})
    assert st == 200 and "Content-Encoding" not in h and json.loads(raw)["pending"] == BIG["pending"]
    st, h, raw = _get(app, "/pending-approvals", GZ)
    assert st == 401 and json.loads(raw)["error"] == "unauthorized"
