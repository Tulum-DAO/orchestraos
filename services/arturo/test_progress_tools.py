"""The progress tool group on the RELAY path (arturo-proxy's _bound_tools / execute_tool + progress_tools.py), against
a stub Progress app on an ephemeral local port serving a captured-shape tools.json. Never the live app or its token."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from services.arturo import progress_tools as pt
from services.arturo.test_spending_tools import Clock, _AllLogs, _names, all_logs  # noqa: F401 — shared helpers
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared proxy fixture

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "progress_tools.json").read_text())
LIVE_TOKEN = os.path.expanduser("~/apps/progress/data/agent-token")       # the real app's token: never touched
CID = "00000000-0000-4000-8000-0000000000pg"
NOTE = "a unique fake note about the lighthouse in Oaxaca"
PROGRESS = {"progress_" + x["function"]["name"] for x in FIXTURE}
READS = {"progress_get_today", "progress_list_pending"}


class StubProgress:
    """tools.json + the tool endpoints with the app's own rules: bearer = the CURRENT token file; unknown fields 422;
    an idempotency key replays its stored receipt (a reused key with a different body is 409
    idempotency_key_reused); a prompt already answered is 409 already_answered. `drop_next` closes the connection
    AFTER committing (the lost-response case)."""

    def __init__(self, token_path):
        self.token_path = token_path
        self.tools = json.loads(json.dumps(FIXTURE))
        self.requests, self.answers, self.receipts = [], [], {}
        self.drop_next = 0
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                stub.requests.append(("GET", self.path, dict(self.headers), None))
                if self.path == "/api/agent/tools.json":
                    return self._send(200, stub.tools)
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                stub.requests.append(("POST", self.path, dict(self.headers), body))
                code, obj = stub.handle(self.path, self.headers, body)
                if stub.drop_next:
                    stub.drop_next -= 1
                    self.close_connection = True
                    self.connection.shutdown(2)       # committed, but the response is lost
                    return
                return self._send(code, obj)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def handle(self, path, headers, body):
        if headers.get("Authorization") != "Bearer " + open(self.token_path).read().strip():
            return 401, {"ok": False, "error": "unauthorized"}
        name = path.rsplit("/", 1)[-1]
        spec = {t["function"]["name"]: t["function"] for t in self.tools}.get(name)
        if spec is None:
            return 404, {"ok": False, "error": "not_found"}
        unknown = set(body) - set(spec["parameters"].get("properties", {}))
        if unknown:
            return 422, {"ok": False, "error": "unknown_fields", "message": "That check-in doesn't take those details."}
        if name == "list_pending":
            return 200, {"ok": True, "message": "One check-in is waiting: Direction.",
                         "items": [{"prompt_id": "pr_15", "title": "Direction", "version": 3}]}
        if name == "get_today":
            return 200, {"ok": True, "message": "Today you've answered 3 of 6.", "answered": 3, "target": 6}
        if name == "log_answer":
            key = body.get("idempotency_key")
            canon = json.dumps({k: v for k, v in body.items() if k != "idempotency_key"}, sort_keys=True)
            if key in self.receipts:
                was_canon, receipt = self.receipts[key]
                if was_canon != canon:
                    return 409, {"ok": False, "error": "idempotency_key_reused",
                                 "message": "That save was already sent with different details."}
                return 200, receipt
            if any(a["prompt_id"] == body["prompt_id"] for a in self.answers):
                return 409, {"ok": False, "error": "already_answered",
                             "message": "Direction is already answered for today. Want to add a correction?"}
            self.answers.append(dict(body))
            receipt = {"ok": True, "receipt_id": f"rc_{len(self.answers)}", "state": "applied",
                       "resource_id": body["prompt_id"], "version": 4, "answered": 4, "target": 6}
            self.receipts[key] = (canon, receipt)
            return 200, receipt
        return 200, {"ok": True, "message": f"{name} ran"}

    def posts(self, name=None):
        return [r for r in self.requests if r[0] == "POST" and (name is None or r[1].endswith("/" + name))]


@pytest.fixture()
def app(tmp_path, monkeypatch):
    tok = tmp_path / "agent-token"
    tok.write_text("tok-PPPP-first-progress-value\n")
    os.chmod(tok, 0o600)
    stub = StubProgress(str(tok))
    monkeypatch.setenv(pt.TOKEN_FILE_ENV, str(tok))
    monkeypatch.setenv(pt.URL_ENV, stub.url)
    monkeypatch.setenv(pt.ENABLE_ENV, "1")
    stub.tok = tok
    assert str(tok) != LIVE_TOKEN and ":8770" not in stub.url
    yield stub
    stub.close()


@pytest.fixture()
def PG(P, app, monkeypatch):
    """The proxy with its progress group armed against the stub (the proxy's own is unarmed on import)."""
    g = pt.ProgressTools(clock=Clock()).arm(background=False)
    monkeypatch.setattr(P, "_PROGRESS", g)
    return P


def _turn(P, principal="fleet", fenced=False, cid=CID):
    t = P._voice_turn(cid, principal, None)
    t["fenced"] = fenced
    return t


def _call(P, name, args, said, turn=None):
    return P._as_turn(turn or _turn(P), P.execute_tool, name, args, user_turns=list(said))


# ---- P1: off unless turned on --------------------------------------------------------------------------------------
@pytest.mark.parametrize("env", [None, "0"])
def test_off_by_default_and_by_zero_the_group_is_absent_and_never_fetched(P, app, monkeypatch, env):
    if env is None:
        monkeypatch.delenv(pt.ENABLE_ENV)
    else:
        monkeypatch.setenv(pt.ENABLE_ENV, env)
    g = pt.ProgressTools(clock=Clock()).arm(background=False)
    monkeypatch.setattr(P, "_PROGRESS", g)
    assert not g.armed and g.names() == set()
    assert not _names(P._bound_tools(_turn(P), use_current=False)) & PROGRESS
    assert app.requests == []


def test_the_proxy_never_reaches_the_app_on_import(P, app):
    assert not P._PROGRESS.armed and app.requests == []


# ---- offered tools + descriptions ----------------------------------------------------------------------------------
def test_a_fleet_turn_is_offered_the_generated_group_with_the_key_hidden(PG):
    tools = {t["function"]["name"]: t["function"] for t in PG._bound_tools(_turn(PG), use_current=False)}
    assert PROGRESS <= set(tools)
    for n in PROGRESS:
        d = tools[n]["description"]
        assert "private PROGRESS app" in d and "never hand it to gm" in d and f"namespaced as {n}" in d
    la = tools["progress_log_answer"]
    assert "idempotency_key" not in la["parameters"]["properties"]
    assert "idempotency_key" not in la["parameters"]["required"]
    assert "his own words" in la["description"] and "never infer" in la["description"]
    assert set(tools) & PROGRESS and _names(PG._bound_tools(_turn(PG, principal="owner:d1"), use_current=False)) >= PROGRESS


def test_non_fleet_turns_are_never_offered_it_and_calling_it_runs_nothing(PG, app):
    turn = _turn(PG, principal="device:abc")
    assert not _names(PG._bound_tools(turn, use_current=False)) & PROGRESS
    assert _call(PG, "progress_list_pending", {}, ["what's pending"], turn).startswith("NOT RUN")
    assert app.posts() == []


def test_a_fenced_turn_keeps_the_lookups_but_not_the_writes(PG, app):
    turn = _turn(PG, fenced=True)
    assert _names(PG._bound_tools(turn, use_current=False)) & PROGRESS == READS
    assert not _call(PG, "progress_list_pending", {}, ["anything pending?"], turn).startswith(("NOT RUN", "ERROR"))
    w = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "away"}, ["mark it away"], turn)
    assert w.startswith("NOT RUN") and "Progress app" in w and app.answers == []


def test_a_tool_the_app_adds_later_is_a_write_unless_marked_read_only(PG, app):
    app.tools.append({"type": "function", "function": {"name": "skip_prompt", "description": "Skip a check-in.",
                                                       "parameters": {"type": "object", "properties": {}}}})
    app.tools.append({"type": "function", "function": {"name": "get_day", "x-read-only": True, "description": "A day.",
                                                       "parameters": {"type": "object", "properties": {}}}})
    assert PG._PROGRESS.refresh()
    assert PG._PROGRESS.is_write("progress_skip_prompt") and PG._PROGRESS.is_read("progress_get_day")


# ---- P4: spoken results; the token per call ------------------------------------------------------------------------
def test_a_read_says_the_apps_sentence_and_carries_its_data(PG, app):
    out = _call(PG, "progress_list_pending", {}, ["what's pending in Progress?"])
    assert out.startswith("One check-in is waiting: Direction.") and '"prompt_id":"pr_15"' in out
    (_, path, headers, body), = app.posts("list_pending")
    assert headers["X-Agent-Source"] == "arturo" and body == {}


def test_the_token_is_read_per_call_and_never_in_a_result(PG, app):
    _call(PG, "progress_get_today", {}, ["how am I doing"])
    app.tok.write_text("tok-PPPP-second-progress-value\n")
    out = _call(PG, "progress_get_today", {}, ["and now"])
    assert "3 of 6" in out and "tok-PPPP" not in out
    assert [r[2]["Authorization"] for r in app.posts()][-1].endswith("second-progress-value")


# ---- P2: idempotent writes -----------------------------------------------------------------------------------------
def test_a_write_carries_an_arturo_key_and_the_models_own_key_is_never_sent(PG, app):
    out = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "away", "idempotency_key": "model-made"},
                ["mark it away"])
    assert out.startswith("Saved, 4 of 6.") and '"receipt_id":"rc_1"' in out
    (_, _, _, body), = app.posts("log_answer")
    assert body["idempotency_key"].startswith("arturo-") and body["idempotency_key"] != "model-made"
    assert len(app.answers) == 1


def test_the_same_write_asked_twice_in_one_turn_is_one_answer(PG, app):
    args = {"prompt_id": "pr_15", "choice": "away"}
    a = _call(PG, "progress_log_answer", dict(args), ["mark it away"])
    b = _call(PG, "progress_log_answer", dict(args), ["mark it away"])
    keys = {r[3]["idempotency_key"] for r in app.posts("log_answer")}
    assert len(keys) == 1 and len(app.answers) == 1 and a.startswith("Saved") and b.startswith("Saved")


def test_a_lost_response_is_retried_once_with_the_same_key_and_saves_once(PG, app):
    app.drop_next = 1
    out = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "toward"}, ["toward"])
    posts = app.posts("log_answer")
    assert len(posts) == 2 and posts[0][3] == posts[1][3]                  # same body, same key
    assert out.startswith("Saved, 4 of 6.") and len(app.answers) == 1
    assert ("progress_log_answer", "retry-same-key") in PG._PROGRESS.trace


def test_an_unreachable_app_is_retried_once_then_said_plainly(PG, app, monkeypatch):
    monkeypatch.setenv(pt.URL_ENV, "http://127.0.0.1:9")                  # nothing listens
    out = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "toward"}, ["toward"])
    assert out.startswith("ERROR: Progress app: I couldn't reach the Progress app")


# ---- P3: a 409 / 422 is a question, never a retry with new values --------------------------------------------------
def test_already_answered_comes_back_as_a_question_and_is_not_retried(PG, app):
    _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "toward"}, ["toward"])
    out = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "away"}, ["actually away"])
    assert out.startswith("ASK FIRST: Direction is already answered for today. Want to add a correction?")
    assert "Do not call it again with different values" in out
    assert len(app.posts("log_answer")) == 2 and len(app.answers) == 1     # one try each, nothing forced


def test_unknown_fields_come_back_as_a_question(PG, app):
    out = _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "away", "mood": "meh"}, ["away"])
    assert out.startswith("ASK FIRST: That check-in doesn't take those details.") and app.answers == []


# ---- P5: no words in logs ------------------------------------------------------------------------------------------
def test_a_note_never_reaches_a_log_line(PG, app, all_logs):
    _call(PG, "progress_log_answer", {"prompt_id": "pr_15", "choice": "away", "note": NOTE}, ["away, " + NOTE])
    blob = "\n".join(all_logs.lines)
    assert "[progress progress_log_answer write]" in blob and "'note'" in blob
    assert NOTE not in blob and "lighthouse" not in blob and app.answers[0]["note"] == NOTE


def test_a_model_made_key_never_reaches_a_tool_that_takes_none(PG, app):
    out = _call(PG, "progress_list_pending", {"idempotency_key": "model-made"}, ["what's pending?"])
    assert out.startswith("One check-in is waiting")
    (_, _, _, body), = app.posts("list_pending")
    assert body == {}


@pytest.mark.parametrize("env", ["", "yes", "true"])
def test_only_exactly_1_turns_the_group_on(P, app, monkeypatch, env):
    monkeypatch.setenv(pt.ENABLE_ENV, env)
    g = pt.ProgressTools(clock=Clock()).arm(background=False)
    assert not g.armed and g.names() == set() and app.requests == []


def test_a_keyed_write_with_no_conversation_or_words_is_refused_not_given_a_fixed_key(PG, app):
    g = PG._PROGRESS
    for scope, turn_key in ((None, "t1"), ("fleet|c1", None), (None, None)):
        out = g.call("progress_log_answer", {"prompt_id": "pr_15", "choice": "away"}, scope=scope, turn_key=turn_key)
        assert out["ok"] is False and out["error"] == "NO_KEY"
    assert app.posts("log_answer") == []
    assert g.call("progress_list_pending", {}, scope=None, turn_key=None)["ok"]     # a read needs no key
