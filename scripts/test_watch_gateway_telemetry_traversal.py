"""Gateway /telemetry: an attempt id is a file name, never a path (ARTURO-V3 P0.1, R18, item 5).

POST /telemetry?attempt_id=<id> wrote <telemetry>/<id>_client.json and GET /telemetry/{id} read <id>_client.json and
<id>_server.jsonl, both with the id pasted into the path: `../` walked out of state/telemetry. A bad id must be refused
(400) before any file is opened. SYNTHETIC files in a temp data dir only.
"""
import asyncio
import json
import os
import sys

from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import watch_gateway as G  # noqa: E402

TOKEN = "test-token-telemetry"


class _PostReq:
    def __init__(self, attempt_id, data):
        self.query = {"token": TOKEN, "attempt_id": attempt_id}
        self._data = data

    async def json(self):
        return self._data


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(G, "gateway_token", lambda: TOKEN)
    (tmp_path / "state" / "telemetry").mkdir(parents=True)


def _post(attempt_id, data):
    return asyncio.run(G.handle_telemetry(_PostReq(attempt_id, data)))


def _view(attempt_id):
    return asyncio.run(G.handle_telemetry_view(make_mocked_request("GET", "/telemetry/x", match_info={"id": attempt_id})))


def test_post_refuses_a_path_in_the_attempt_id(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _post("../../escaped", [{"timestamp": 1}])
    assert r.status == 400
    assert not (tmp_path / "escaped_client.json").exists()
    assert not any(tmp_path.rglob("escaped_client.json"))
    assert _post("att-1\n", [{"timestamp": 1}]).status == 400   # a trailing newline is not a name either


def test_view_refuses_a_path_and_reads_nothing_outside(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    (tmp_path / "outside_client.json").write_text(json.dumps([{"timestamp": 1, "marker": "private-marker-5521"}]))
    r = _view("../../outside")
    assert r.status == 400
    assert "private-marker-5521" not in (r.text or "")


def test_a_real_attempt_round_trips(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert _post("att-20270102-1", [{"timestamp": 1, "marker": "ok-marker"}]).status == 200
    assert (tmp_path / "state" / "telemetry" / "att-20270102-1_client.json").exists()
    r = _view("att-20270102-1")
    assert r.status == 200
    assert "ok-marker" in r.text
