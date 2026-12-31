"""GET/PUT /agent-model: the catalog it offers, who may switch, and the host's default model.

The live path is driven with a stand-in for the pane: `send` plays the Claude CLI (it writes
the settings file's "model" key, as an interactive `/model` does, and appends the
`<local-command-stdout>Set model to ...` line to the transcript). No real CLI and no real
settings file are touched: every path is under tmp_path.
"""
import json
import os
import threading

import pytest

import scripts.agent_model as AM
import scripts.watch_gateway as G
from scripts.test_gateway_scopes import _FakeRequest, _run


# --- catalog ---------------------------------------------------------------------------------

def _providers(tmp_path):
    p = tmp_path / "providers.json"
    p.write_text(json.dumps({"providers": [
        {"id": "claude", "model_catalog": {"static": [
            {"id": "claude-opus-5-5", "label": "Opus 5.5", "capabilities": {"context_window": 200000}},
            {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "capabilities": {"context_window": 200000}}]}},
        {"id": "codex", "model_catalog": {"static": [{"id": "gpt-5.6-terra", "label": "GPT-5.6 Terra"}]}},
    ]}))
    return p


def test_the_catalog_is_the_live_answer_then_static_then_live_only_ids(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / AM.RESPONSE_CACHE).write_text(json.dumps({"providers": [{"id": "claude", "models": [
        {"id": "claude-fable-5-1", "label": "Fable 5.1"},
        {"id": "claude-opus-5-5[1m]", "label": "Opus 5.5 (1M)"}]}]}))
    (state / AM.LIVE_CATALOG).write_text(json.dumps({"providers": {"claude": ["claude-haiku-4-5", "claude-opus-5-5"]}}))
    rows = AM.load_catalog("claude", _providers(tmp_path), state)
    # claude-opus-5-5 (the 200k Opus 5.5) is in both the static list and the live one, and still left out.
    assert [r["id"] for r in rows] == ["claude-fable-5-1", "claude-opus-5-5[1m]", "claude-sonnet-5-5",
                                      "claude-opus-5[1m]", "claude-haiku-4-5"]
    by = {r["id"]: r for r in rows}
    assert by["claude-opus-5-5[1m]"]["subtitle"] == "1M context"
    assert by["claude-sonnet-5-5"] == {"id": "claude-sonnet-5-5", "title": "Sonnet 5.5", "subtitle": "200K context"}
    assert by["claude-haiku-4-5"]["title"] == "claude-haiku-4-5"          # live-only: no label known


def test_a_seat_is_never_offered_the_200k_opus_under_any_of_its_names(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    # Claude's own model list names it "opus" and "default"; other aliases are other models.
    (state / AM.RESPONSE_CACHE).write_text(json.dumps({"providers": [{"id": "claude", "models": [
        {"id": "default", "label": "Default (recommended)"}, {"id": "opus", "label": "Opus 5.5"},
        {"id": "fable", "label": "Fable 5.1"}, {"id": "claude-opus-5-5[1m]", "label": "Opus 5.5 (1M)"}]}]}))
    rows = AM.load_catalog("claude", _providers(tmp_path), state)
    ids = [r["id"] for r in rows]
    assert not {"claude-opus-5-5", "opus", "default"} & set(ids)
    assert ids[:2] == ["fable", "claude-opus-5-5[1m]"]
    desc = AM.describe("claude", "claude-opus-5-5[1m]", rows, {})
    assert "opus" not in desc["allowed"] and "claude-opus-5-5[1m]" in desc["allowed"]


def test_seats_are_offered_the_1m_models_even_with_no_catalog_files(tmp_path):
    rows = AM.load_catalog("claude", tmp_path / "absent.json", tmp_path / "nowhere")
    assert [(r["id"], r["title"], r.get("subtitle")) for r in rows] == [
        ("claude-opus-5-5[1m]", "Opus 5.5 (1M)", "1M context"), ("claude-opus-5[1m]", "Opus 5 (1M)", "1M context")]
    assert AM.load_catalog("codex", tmp_path / "absent.json", tmp_path / "nowhere") == []


def test_missing_or_broken_cache_files_mean_fewer_rows_not_an_error(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / AM.RESPONSE_CACHE).write_text("{not json")
    assert [r["id"] for r in AM.load_catalog("codex", _providers(tmp_path), state)] == ["gpt-5.6-terra"]
    assert AM.load_catalog("codex", tmp_path / "absent.json", tmp_path / "nowhere") == []


def test_off_runtimes_is_an_install_setting():
    assert AM.off_runtimes({"AGENT_MODEL_OFF": "gemini=out of usage, grok"}) == {
        "gemini": "out of usage", "grok": "switched off on this server"}
    assert AM.off_runtimes({}) == {}


ROWS = [{"id": "a", "title": "A"}, {"id": "b", "title": "B"}]


def test_claude_and_codex_switch_live_and_gemini_at_the_next_rotation():
    d = AM.describe("claude", "a", ROWS, {})
    assert d["how"] == "live" and d["allowed"] == ["a", "b"] and d["unavailable"] == {}
    assert all(m["available"] for m in d["models"]) and d["model"] == "a"
    assert AM.describe("codex", None, ROWS, {})["how"] == "live"
    assert AM.describe("gemini", None, ROWS, {})["how"] == "next_rotation"


@pytest.mark.parametrize("runtime,off,reason", [
    ("gemini", {"gemini": "out of usage"}, "out of usage"),
    ("grok", {}, "this runtime cannot switch models yet"),
    (None, {}, "this agent's runtime is not known"),
])
def test_a_runtime_that_cannot_switch_still_lists_its_rows_with_the_reason(runtime, off, reason):
    d = AM.describe(runtime, "a", ROWS, off)
    assert d["how"] is None and d["allowed"] == []
    assert d["unavailable"] == {"a": reason, "b": reason}
    assert [m["available"] for m in d["models"]] == [False, False]
    assert {m["reason"] for m in d["models"]} == {reason}


# --- the host settings key ---------------------------------------------------------------------

def _settings(tmp_path, data, mode=0o600):
    p = tmp_path / "cfg" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))
    os.chmod(p, mode)
    return p


def test_only_the_model_key_is_put_back_and_the_rest_is_kept(tmp_path):
    p = _settings(tmp_path, {"model": "opus", "hooks": {"Stop": [1]}})
    p.write_text(json.dumps({"model": "claude-haiku-4-5", "hooks": {"Stop": [1, 2]}, "theme": "dark"}))
    assert AM.write_model_key(p, "opus")
    assert json.loads(p.read_text()) == {"model": "opus", "hooks": {"Stop": [1, 2]}, "theme": "dark"}
    assert oct(p.stat().st_mode & 0o777) == oct(0o600)
    assert [x.name for x in p.parent.iterdir() if x.name.endswith(".tmp")] == []


def test_a_key_that_was_absent_is_removed_again(tmp_path):
    p = _settings(tmp_path, {"theme": "dark"})
    before = AM.read_model_key(p)
    p.write_text(json.dumps({"theme": "dark", "model": "claude-opus-5-5"}))
    assert AM.write_model_key(p, before)
    assert json.loads(p.read_text()) == {"theme": "dark"}


def test_a_settings_file_that_is_not_an_object_is_never_overwritten(tmp_path):
    p = _settings(tmp_path, [1, 2])
    with pytest.raises(ValueError):
        AM.write_model_key(p, "opus")
    assert json.loads(p.read_text()) == [1, 2]


# --- the live switch --------------------------------------------------------------------------

class FakeClaude:
    """Plays the CLI's side of `/model <id>`: saves the pick as the host default, then prints."""

    def __init__(self, settings, jsonl, answer="Set model to `Opus 5.5` and saved as your default for new sessions",
                 busy=False, late_save=False):
        self.settings, self.jsonl, self.answer = settings, jsonl, answer
        self.busy, self.late_save, self.sent = busy, late_save, []

    def send(self, text):
        self.sent.append(text)
        if self.busy:
            return False, {"reason": "busy", "state": "working"}
        model = text.split(" ", 1)[1]
        if not self.late_save:
            self._save(model)
        if self.answer is not None:
            with open(self.jsonl, "a") as f:
                f.write(json.dumps({"type": "user", "timestamp": "2099-01-01T00:00:00.000Z", "message": {
                    "role": "user", "content": f"<local-command-stdout>{self.answer}</local-command-stdout>"}}) + "\n")
        self._pending = model
        return True, {}

    def _save(self, model):
        data = json.loads(self.settings.read_text())
        data["model"] = model
        self.settings.write_text(json.dumps(data))

    def sleep(self, _s):
        if self.late_save and getattr(self, "_pending", None):     # the save lands after the print
            self._save(self._pending)
            self._pending = None


def _live(tmp_path, claude, **kw):
    return AM.switch_live(model="claude-opus-5-5", settings_path=claude.settings, send=claude.send,
                          find_jsonl=lambda: claude.jsonl, timeout_s=0, sleep=claude.sleep,
                          now=lambda: "2026-10-22T00:00:00.000Z", **kw)


def _setup(tmp_path, **kw):
    s = _settings(tmp_path, {"model": "opus", "hooks": {}})
    j = tmp_path / "t.jsonl"
    j.write_text(json.dumps({"type": "user", "timestamp": "2026-10-01T00:00:00.000Z", "message": {
        "content": "<local-command-stdout>Set model to `Haiku 4.5` and saved as your default</local-command-stdout>"}}) + "\n")
    return FakeClaude(s, j, **kw)


def test_a_live_switch_is_confirmed_and_the_host_default_comes_back(tmp_path):
    c = _setup(tmp_path)
    status, body = _live(tmp_path, c)
    assert c.sent == ["/model claude-opus-5-5"]
    assert status == 200 and body == {"ok": True, "model": "claude-opus-5-5", "switching": "switched",
                                      "display": "Opus 5.5"}
    assert json.loads(c.settings.read_text()) == {"model": "opus", "hooks": {}}


def test_a_save_that_lands_after_the_print_is_still_undone(tmp_path):
    c = _setup(tmp_path, late_save=True)
    status, _ = _live(tmp_path, c)
    assert status == 200 and json.loads(c.settings.read_text())["model"] == "opus"


def test_a_busy_agent_is_409_and_nothing_changes(tmp_path):
    c = _setup(tmp_path, busy=True)
    status, body = _live(tmp_path, c)
    assert status == 409 and body["error"] == "busy" and body["state"] == "working"
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_no_answer_is_unconfirmed_and_an_older_line_does_not_count(tmp_path):
    c = _setup(tmp_path, answer=None)          # the transcript only has the 10-01 Haiku line
    status, body = _live(tmp_path, c)
    assert status == 502 and body["error"] == "unconfirmed"
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_any_other_command_output_is_a_refusal_with_its_words(tmp_path):
    c = _setup(tmp_path, answer="Model 'claude-opus-5-5' not found")
    status, body = _live(tmp_path, c)
    assert status == 502 and body == {"ok": False, "error": "refused", "detail": "Model 'claude-opus-5-5' not found"}


def test_two_switches_at_once_still_leave_the_host_default_as_it_was(tmp_path):
    """The lock is what makes this hold. The worst order is forced with events: B starts after A
    has typed (the setting now holds A's pick) and before A puts it back, and B puts its snapshot
    back last. Without the lock B's snapshot IS A's pick, so an agent's model would end up as
    every new session's default. With it, B waits for A and snapshots the person's own value."""
    s = _settings(tmp_path, {"model": "opus"})
    a_sent, b_sent, a_done = threading.Event(), threading.Event(), threading.Event()

    def switch(name, model, after_send, settle):
        j = tmp_path / f"{name}.jsonl"
        j.write_text("")
        c = FakeClaude(s, j)

        def send(text):
            out = c.send(text)
            after_send.set()
            return out
        AM.switch_live(model=model, settings_path=s, send=send, find_jsonl=lambda: j, timeout_s=0,
                       sleep=lambda _s: settle(), now=lambda: "2026-10-22T00:00:00.000Z")

    def run_a():
        switch("a", "m1", a_sent, lambda: b_sent.wait(1.0))   # hold the restore until B has typed
        a_done.set()

    def run_b():
        a_sent.wait(2.0)
        switch("b", "m2", b_sent, lambda: a_done.wait(1.0))   # restore only after A finished

    ts = [threading.Thread(target=run_a), threading.Thread(target=run_b)]
    [t.start() for t in ts]
    [t.join(5) for t in ts]
    assert json.loads(s.read_text())["model"] == "opus"


def test_scan_reads_only_lines_after_the_send(tmp_path):
    j = tmp_path / "t.jsonl"
    j.write_text("\n".join([
        json.dumps({"type": "user", "timestamp": "2026-10-22T05:00:00.000Z", "message": {
            "content": "<local-command-stdout>Set model to `Fable 5.1` and saved</local-command-stdout>"}}),
        json.dumps({"type": "assistant", "timestamp": "2026-10-22T06:00:01.000Z", "message": {
            "content": [{"type": "text", "text": "<local-command-stdout>Set model to `X`</local-command-stdout>"}]}}),
        json.dumps({"type": "user", "timestamp": "2026-10-22T06:00:02.000Z", "message": {
            "content": [{"type": "text", "text": "<local-command-stdout>Set model to `Opus 5.5` and saved as your default for new sessions</local-command-stdout>"}]}}),
        '{"torn',
    ]))
    assert AM.scan_switch_result(j, "2026-10-22T06:00:00.000Z") == ("set", "Opus 5.5")
    assert AM.scan_switch_result(j, "2026-10-22T07:00:00.000Z") is None


# --- the gateway route ------------------------------------------------------------------------

class _Req(_FakeRequest):
    def __init__(self, method, body=None, query=None, actor=None, principal=None):
        super().__init__(method, "/agent-model", {"X-Actor": actor} if actor else {})
        self._body, self.query = body, query or {}
        self["principal"] = principal if principal is not None else {"id": "legacy", "label": "", "scopes": ["*"]}

    async def json(self):
        return self._body


@pytest.fixture
def gw(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-token-value")
    monkeypatch.setattr(G, "_tmux_session_names", lambda: {"dev"})
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "claude", "claude-opus-5-5"))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, p, st: [
        {"id": "claude-opus-5-5", "title": "Opus 5.5"}, {"id": "claude-sonnet-5-5", "title": "Sonnet 5.5"}])
    monkeypatch.delenv("AGENT_MODEL_OFF", raising=False)
    monkeypatch.setenv("MODEL_PINS_FILE", str(tmp_path / "model_pins.json"))   # never the live pins (absent: no pins)
    seen = {"live": [], "stored": []}
    monkeypatch.setattr(AM, "switch_live", lambda **kw: (seen["live"].append(kw["model"]) or
                                                         (200, {"ok": True, "model": kw["model"], "switching": "switched"})))
    import identity_store.identity_writer as IW
    monkeypatch.setattr(IW, "update_session", lambda d, root, f: seen["stored"].append((root, f)) or True)
    monkeypatch.setattr(IW, "green_alias_sessions", lambda d, root: [])   # never the live registry
    return seen


def _body(resp):
    return json.loads(resp.body)


def test_get_lists_the_agents_models(gw):
    r = _run(G.handle_agent_model(_Req("GET", query={"session": "dev"})))
    b = _body(r)
    assert r.status == 200 and b["model"] == "claude-opus-5-5" and b["how"] == "live"
    assert b["allowed"] == ["claude-opus-5-5", "claude-sonnet-5-5"]


def test_the_fleet_token_alone_cannot_switch_a_model(gw):
    for actor in (None, "automation:bot"):
        r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, actor=actor)))
        assert r.status == 403
    assert gw["live"] == [] and gw["stored"] == []


def test_a_person_switches_it_and_the_seat_keeps_the_model(gw):
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, actor="app:ios")))
    assert r.status == 200 and _body(r)["switching"] == "switched" and _body(r)["stored"] is True
    assert gw["live"] == ["claude-sonnet-5-5"] and gw["stored"] == [("dev", {"model": "claude-sonnet-5-5"})]


def test_a_paired_device_needs_no_actor_header(gw):
    dev = {"id": "dev123", "label": "Phone", "scopes": ["read", "message"]}
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, principal=dev)))
    assert r.status == 200


def test_a_model_not_offered_is_422_and_the_same_model_is_a_no_op(gw):
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "gpt-5"}, actor="app:ios")))
    assert r.status == 422
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-opus-5-5"}, actor="app:ios")))
    assert r.status == 200 and _body(r)["changed"] is False
    assert gw["live"] == [] and gw["stored"] == []


def test_gemini_is_stored_for_the_next_rotation_and_nothing_is_typed(gw, monkeypatch):
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("cx", {}, "gemini", "gpt-5.6-terra"))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, p, st: [{"id": "gpt-5.6-terra", "title": "T"},
                                                              {"id": "gpt-5.6-luna", "title": "L"}])
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "gpt-5.6-luna"}, actor="operator:web")))
    assert r.status == 200 and _body(r)["switching"] == "next_rotation"
    assert gw["live"] == [] and gw["stored"] == [("cx", {"model": "gpt-5.6-luna"})]


def test_a_switched_off_runtime_refuses_with_its_reason(gw, monkeypatch):
    monkeypatch.setenv("AGENT_MODEL_OFF", "claude=out of usage")
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, actor="app:ios")))
    assert r.status == 422 and _body(r)["error"] == "out of usage"


def test_an_unknown_session_is_404(gw):
    r = _run(G.handle_agent_model(_Req("GET", query={"session": "nope"})))
    assert r.status == 404


def test_the_routes_are_mounted_with_their_scopes():
    app = G.build_app()
    mounted = {(route.method.upper(), res.canonical) for res in app.router.resources() for route in res}
    assert {("GET", "/agent-model"), ("PUT", "/agent-model")} <= mounted
    assert G.ROUTE_SCOPES[("GET", "/agent-model")] == "read"
    assert G.ROUTE_SCOPES[("PUT", "/agent-model")] == "message"


# --- codex R1: ids, confirmation, crash safety, store failures ---------------------------------

def test_a_catalog_id_that_could_type_something_else_is_never_offered(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / AM.LIVE_CATALOG).write_text(json.dumps({"providers": {"claude": [
        "claude-opus-5-5\n/clear", "a b", "claude-opus-5-5[1m]", "-x"]}}))
    # only the well-shaped ids: the live one (also a seat model) and the other seat model
    assert [r["id"] for r in AM.load_catalog("claude", tmp_path / "none.json", state)] == [
        "claude-opus-5-5[1m]", "claude-opus-5[1m]"]
    status, body = AM.switch_live(model="x\n/clear", settings_path=tmp_path / "s.json", send=None,
                                  find_jsonl=lambda: None)
    assert status == 400


def test_a_line_already_in_the_file_never_confirms_whatever_its_timestamp(tmp_path):
    j = tmp_path / "t.jsonl"
    j.write_text(json.dumps({"type": "user", "timestamp": "2099-01-01T00:00:00.000Z", "message": {
        "content": "<local-command-stdout>Set model to `Opus 5.5`</local-command-stdout>"}}) + "\n")
    off = AM.file_size(j)
    assert AM.scan_switch_result(j, "2026-10-22T00:00:00.000Z", off) is None
    assert AM.scan_switch_result(j, "2026-10-22T00:00:00.000Z") == ("set", "Opus 5.5")   # no offset: ts only


def test_a_confirmation_naming_another_model_is_not_a_switch(tmp_path):
    c = _setup(tmp_path, answer="Set model to `Fable 5.1` and saved as your default for new sessions")
    status, body = _live(tmp_path, c)
    assert status == 502 and body["error"] == "a different model was confirmed"
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_a_save_after_the_restore_is_caught_by_the_second_look(tmp_path, monkeypatch):
    """The CLI's save lands just AFTER the first restore (its own save timed out and finished
    late). Only the second look puts the setting back."""
    c = _setup(tmp_path, late_save=True)
    real, restores = AM.write_model_key, []

    def write_then_late_save(path, value):
        ok = real(path, value)
        restores.append(value)
        if len(restores) == 1:
            c._save("claude-opus-5-5")
        return ok
    monkeypatch.setattr(AM, "write_model_key", write_then_late_save)
    status, _ = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send,
                               find_jsonl=lambda: c.jsonl, timeout_s=0, sleep=lambda _s: None,
                               now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 200 and json.loads(c.settings.read_text())["model"] == "opus"


def test_a_switch_that_died_mid_way_is_restored_by_the_next_one(tmp_path):
    c = _setup(tmp_path)
    c.settings.write_text(json.dumps({"model": "claude-haiku-4-5", "hooks": {}}))   # the dead switch's pick
    (c.settings.parent / AM.JOURNAL_NAME).write_text(json.dumps({"present": True, "model": "opus"}))
    status, _ = _live(tmp_path, c)
    assert status == 200 and json.loads(c.settings.read_text())["model"] == "opus"
    assert not (c.settings.parent / AM.JOURNAL_NAME).exists()


def test_an_absent_key_journal_removes_the_key(tmp_path):
    s = _settings(tmp_path, {"model": "claude-haiku-4-5", "theme": "dark"})
    (s.parent / AM.JOURNAL_NAME).write_text(json.dumps({"present": False}))
    assert AM.recover_pending(s) and json.loads(s.read_text()) == {"theme": "dark"}


def test_a_restore_that_cannot_happen_is_a_500_not_an_exception(tmp_path):
    c = _setup(tmp_path)
    real = c.send

    def send(text):
        out = real(text)
        c.settings.write_text("[1]")                 # the file is no longer an object
        return out
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=send,
                                  find_jsonl=lambda: c.jsonl, timeout_s=0, sleep=lambda _s: None,
                                  now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 500 and body["error"] == "host default model not restored" and body["switched"] is True
    assert (c.settings.parent / AM.JOURNAL_NAME).exists()         # kept for the next switch


def test_a_next_rotation_switch_that_is_not_stored_is_an_error(gw, monkeypatch):
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("cx", {}, "gemini", "gpt-5.6-terra"))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, p, st: [{"id": "gpt-5.6-terra", "title": "T"},
                                                              {"id": "gpt-5.6-luna", "title": "L"}])
    import identity_store.identity_writer as IW
    monkeypatch.setattr(IW, "update_session", lambda d, root, f: False)
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "gpt-5.6-luna"}, actor="app:ios")))
    assert r.status == 502 and _body(r)["error"] == "not stored"
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "gpt-5.6-terra"}, actor="app:ios")))
    assert r.status == 200 and _body(r) == {"ok": True, "model": "gpt-5.6-terra", "changed": False,
                                            "switching": "next_rotation"}


def test_a_live_switch_the_seat_did_not_keep_says_so(gw, monkeypatch):
    import identity_store.identity_writer as IW
    monkeypatch.setattr(IW, "update_session", lambda d, root, f: False)
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, actor="app:ios")))
    b = _body(r)
    assert r.status == 200 and b["switching"] == "switched" and b["stored"] is False and "warning" in b


def test_an_unknown_transcript_means_nothing_is_typed(tmp_path):
    c = _setup(tmp_path)
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send,
                                  find_jsonl=lambda: None, timeout_s=0, sleep=lambda _s: None)
    assert status == 502 and body["error"] == "unconfirmable" and c.sent == []
    assert not (c.settings.parent / AM.JOURNAL_NAME).exists()


def test_a_send_that_raises_is_a_502_and_the_default_still_comes_back(tmp_path):
    c = _setup(tmp_path)

    def send(text):
        c._save("claude-opus-5-5")             # the CLI saved, then the send path blew up
        raise RuntimeError("tmux went away")
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=send,
                                  find_jsonl=lambda: c.jsonl, timeout_s=0, sleep=lambda _s: None)
    assert status == 502 and body["error"] == "switch failed" and "tmux went away" in body["detail"]
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_a_transcript_that_shrank_confirms_nothing(tmp_path):
    j = tmp_path / "t.jsonl"
    j.write_text(json.dumps({"type": "user", "timestamp": "2099-01-01T00:00:00.000Z", "message": {
        "content": "<local-command-stdout>Set model to `Opus 5.5`</local-command-stdout>"}}) + "\n")
    assert AM.scan_switch_result(j, "2026-10-22T00:00:00.000Z", AM.file_size(j) + 500) is None


def test_a_recheck_sleep_that_raises_still_restores(tmp_path):
    c = _setup(tmp_path)
    calls = []

    def sleep(_s):
        calls.append(_s)
        if len(calls) == 2:
            raise RuntimeError("interrupted")
    status, _ = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send,
                               find_jsonl=lambda: c.jsonl, timeout_s=0, sleep=sleep,
                               now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 200 and json.loads(c.settings.read_text())["model"] == "opus"


def test_a_failed_switch_names_the_models(gw, monkeypatch):
    monkeypatch.setattr(AM, "switch_live", lambda **kw: (502, {"ok": False, "error": "unconfirmed"}))
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "claude-sonnet-5-5"}, actor="app:ios")))
    assert r.status == 502 and _body(r)["model"] == "claude-sonnet-5-5" and _body(r)["current"] == "claude-opus-5-5"


# --- the confirm dialog (Claude Code 2.1.284, a seat with history; measured 2026-10-22) --------

DIALOG = """  Your next response will be slower and use more tokens
  This conversation is cached for the current model. Switching to {name} means the full history gets re-read on your next message.
  ❯ 1. Yes, switch to {name}
    2. No, go back
"""


class DialogClaude(FakeClaude):
    """A seat with history: `/model` opens the dialog; "1" saves and prints, "2" goes back."""

    def __init__(self, *a, offer="Opus 5.5", lose_keys=False, **k):
        super().__init__(*a, **k)
        self.offer, self.lose_keys, self.screen, self.keyed = offer, lose_keys, "❯ \n", []

    def send(self, text):
        self.sent.append(text)
        self._pending = text.split(" ", 1)[1]
        self.screen = DIALOG.format(name=self.offer)
        return True, {}

    def keys(self, k):
        self.keyed.append(k)
        if self.lose_keys and k == "1":
            return
        if k == "1" and "Yes, switch to" in self.screen:
            self._save(self._pending)
            with open(self.jsonl, "a") as f:
                f.write(json.dumps({"type": "user", "timestamp": "2099-01-01T00:00:00.000Z", "message": {
                    "content": f"<local-command-stdout>Set model to `{self.offer}` and saved as your default for new sessions</local-command-stdout>"}}) + "\n")
        self.screen = "❯ \n"

    def capture(self):
        return self.screen


def _dialog_setup(tmp_path, **kw):
    s = _settings(tmp_path, {"model": "opus", "hooks": {}})
    j = tmp_path / "t.jsonl"
    j.write_text("")
    return DialogClaude(s, j, **kw)


def _dialog_run(c):
    return AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send, find_jsonl=lambda: c.jsonl,
                          capture=c.capture, keys=c.keys, timeout_s=0.05, sleep=lambda _s: None,
                          now=lambda: "2026-10-22T00:00:00.000Z")


def test_the_confirm_dialog_is_answered_yes_for_the_model_asked_and_the_default_still_comes_back(tmp_path):
    c = _dialog_setup(tmp_path)
    status, body = _dialog_run(c)
    assert status == 200 and body["display"] == "Opus 5.5"
    assert c.keyed == ["1"] and "Yes, switch" not in c.screen
    assert json.loads(c.settings.read_text())["model"] == "opus"        # the save came inside the lock


def test_a_dialog_offering_another_model_is_answered_no(tmp_path):
    c = _dialog_setup(tmp_path, offer="Fable 5.1")
    status, body = _dialog_run(c)
    assert status == 502 and body == {"ok": False, "error": "the agent offered a different model", "detail": "Fable 5.1"}
    assert c.keyed == ["2"] and json.loads(c.settings.read_text())["model"] == "opus"


def test_a_dialog_still_open_at_the_end_is_answered_no_never_left(tmp_path):
    c = _dialog_setup(tmp_path, lose_keys=True)                          # the "1" never lands
    status, body = _dialog_run(c)
    assert status == 502 and body["error"] == "unconfirmed"
    assert c.keyed == ["1", "2"] and "Yes, switch" not in c.screen


def test_the_real_dialog_text_parses():
    assert AM.switch_dialog(DIALOG.format(name="Sonnet 5.5")) == "Sonnet 5.5"
    assert AM.switch_dialog("❯ 1. Yes, switch to X\n") is None                 # half a dialog is not one
    assert AM.switch_dialog("❯ ") is None


def test_a_pane_still_asking_at_the_end_is_never_a_success(tmp_path):
    """Neither "1" nor "2" lands (a frozen pane): the last screen read before the lock is released
    still shows the question, so the answer says so."""
    c = _dialog_setup(tmp_path)
    c.keys = lambda k: c.keyed.append(k)                 # keys reach nothing
    status, body = _dialog_run(c)
    assert status == 502 and body["error"] == "the agent is still asking to confirm the switch"
    assert body["detail"] == "Opus 5.5" and c.keyed == ["1", "2"]


def test_dialog_text_that_is_not_at_the_bottom_is_not_open():
    answered_above = DIALOG.format(name="Sonnet 5.5") + "  ⎿  Set model to Sonnet 5.5\n❯ \n"
    assert AM.switch_dialog(answered_above) is None
    assert AM.switch_dialog(DIALOG.format(name="Sonnet 5.5") + "\n\n") == "Sonnet 5.5"   # blank lines below are fine


def test_a_stale_dialog_above_the_prompt_gets_no_key(tmp_path):
    c = _dialog_setup(tmp_path)
    real_send = c.send

    def send(text):
        out = real_send(text)
        c.screen = DIALOG.format(name="Opus 5.5") + "  ⎿  something else\n❯ \n"     # not open
        return out
    c.send = send
    status, body = _dialog_run(c)
    assert c.keyed == [] and status == 502 and body["error"] == "unconfirmed"


def test_a_dialog_seen_after_the_deadline_is_declined_not_accepted(tmp_path):
    c = _dialog_setup(tmp_path)
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send,
                                  find_jsonl=lambda: c.jsonl, capture=c.capture, keys=c.keys, timeout_s=0,
                                  sleep=lambda _s: None, now=lambda: "2026-10-22T00:00:00.000Z")
    assert c.keyed == ["2"] and status == 502 and json.loads(c.settings.read_text())["model"] == "opus"


# --- a send verifier that reads the open dialog as "not submitted" (measured 2026-10-22) ---

LIVE_DIALOG_SCREEN = """❯ reply with just the word ok
● ok
✻ Crunched for 2s · done 5:11 AM
❯ /model claude-opus-5-5
──────────────────────────────────────────────────
  Switch model?
  Your next response will be slower and use more tokens
  This conversation is cached for the current model. Switching to Opus 5.5 means the full history gets re-read on your next message.
  ❯ 1. Yes, switch to Opus 5.5
    2. No, go back

"""


def test_the_live_screen_measured_on_a_real_seat_is_an_open_dialog():
    assert AM.switch_dialog(LIVE_DIALOG_SCREEN) == "Opus 5.5"


def test_a_send_reported_unverified_while_the_dialog_is_open_still_answers_it(tmp_path):
    """A gateway's verified_inject read the open dialog as text still in the composer and
    answered unverified_submit: the switch called it unsent and left the pane in the dialog."""
    c = _dialog_setup(tmp_path)
    real_send = c.send

    def send(text):
        real_send(text)
        c.screen = LIVE_DIALOG_SCREEN
        return False, {"reason": "unverified_submit", "state": "idle", "cleared": False}
    c.send = send
    status, body = _dialog_run(c)
    assert status == 200 and body["display"] == "Opus 5.5"
    assert c.keyed == ["1"] and "Yes, switch" not in c.screen
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_a_send_reported_unverified_offering_another_model_is_answered_no(tmp_path):
    c = _dialog_setup(tmp_path, offer="Fable 5.1")
    real_send = c.send

    def send(text):
        real_send(text)
        return False, {"reason": "unverified_submit"}
    c.send = send
    status, body = _dialog_run(c)
    assert status == 502 and body["detail"] == "Fable 5.1" and c.keyed == ["2"]


def test_an_unverified_send_with_no_dialog_is_still_not_sent_and_gets_no_key(tmp_path):
    c = _dialog_setup(tmp_path)

    def send(text):
        c.sent.append(text)                                   # the text never left the composer
        return False, {"reason": "unverified_submit", "cleared": True}
    c.send = send
    status, body = _dialog_run(c)
    assert status == 502 and body["error"] == "not sent" and c.keyed == []
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_a_send_that_raises_after_opening_the_dialog_never_leaves_it_open(tmp_path):
    c = _dialog_setup(tmp_path)
    real_send = c.send

    def send(text):
        real_send(text)
        raise RuntimeError("tmux went away mid-verify")
    c.send = send
    status, body = _dialog_run(c)
    assert status == 502 and body["error"] == "switch failed"
    assert c.keyed == ["2"] and "Yes, switch" not in c.screen


def test_a_busy_refusal_never_keys_a_dialog_that_is_not_ours(tmp_path):
    c = _dialog_setup(tmp_path)
    c.screen = DIALOG.format(name="Opus 5.5")                # someone else's question, already open

    def send(text):
        return False, {"reason": "busy"}                       # nothing typed
    c.send = send
    status, _body = _dialog_run(c)
    assert status == 409 and c.keyed == []


def test_a_dialog_already_open_before_the_send_is_refused_and_nothing_is_typed(tmp_path):
    """Codex r1 on #464: a question already on screen is not ours (a person's own /model, another
    caller's): the switch must not type into it, upgrade it, or answer it."""
    c = _dialog_setup(tmp_path)
    c.screen = DIALOG.format(name="Opus 5.5")

    def send(text):
        c.sent.append(text)
        return False, {"reason": "unverified_submit"}
    c.send = send
    status, body = _dialog_run(c)
    assert status == 409 and body["error"] == "busy" and c.sent == [] and c.keyed == []
    assert json.loads(c.settings.read_text())["model"] == "opus"


def test_a_dialog_that_opens_late_after_an_unverified_send_is_still_answered(tmp_path):
    """Codex r1 on #464: the dialog can render after the send check gave up."""
    c = _dialog_setup(tmp_path)
    real_send = c.send
    reads = {"n": 0}

    def send(text):
        real_send(text)
        c.screen = "❯ /model claude-opus-5-5\n"               # not drawn yet
        return False, {"reason": "unverified_submit", "cleared": False}
    real_capture = c.capture

    def capture():
        reads["n"] += 1
        if reads["n"] == 4:                                    # appears a little later
            c.screen = DIALOG.format(name="Opus 5.5")
        return real_capture()
    c.send, c.capture = send, capture
    status, body = _dialog_run(c)
    assert status == 200 and c.keyed == ["1"] and "Yes, switch" not in c.screen


def test_an_unverified_send_whose_text_was_cleared_waits_for_nothing(tmp_path):
    c = _dialog_setup(tmp_path)
    naps = []

    def send(text):
        return False, {"reason": "unverified_submit", "cleared": True}
    c.send = send
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=c.settings, send=c.send,
                                  find_jsonl=lambda: c.jsonl, capture=c.capture, keys=c.keys, timeout_s=0.05,
                                  sleep=naps.append, now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 502 and body["error"] == "not sent" and c.keyed == [] and naps == []


def test_an_unverified_send_on_a_seat_without_history_that_switched_is_a_success(tmp_path):
    """No dialog without history: `/model` switches at once. A misreading send check must not turn
    a real switch into "not sent"; the CLI's own line decides."""
    s = _settings(tmp_path, {"model": "opus", "hooks": {}})
    j = tmp_path / "t.jsonl"
    j.write_text("")
    c = FakeClaude(s, j)
    real_send = c.send

    def send(text):
        real_send(text)
        return False, {"reason": "unverified_submit", "cleared": False}
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=s, send=send, find_jsonl=lambda: j,
                                  capture=lambda: "❯ \n", keys=lambda _k: None, timeout_s=0.05,
                                  sleep=lambda _s: None, now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 200 and body["display"] == "Opus 5.5"
    assert json.loads(s.read_text())["model"] == "opus"


def test_an_unverified_send_never_answered_still_takes_back_a_late_save(tmp_path):
    s = _settings(tmp_path, {"model": "opus", "hooks": {}})
    j = tmp_path / "t.jsonl"
    j.write_text("")

    def send(text):
        return False, {"reason": "unverified_submit", "cleared": False}

    naps = []

    def sleep(sec):
        naps.append(sec)
        if sec == 5.0:                                         # lands during the second look
            s.write_text(json.dumps({"model": "claude-opus-5-5", "hooks": {}}))
    status, body = AM.switch_live(model="claude-opus-5-5", settings_path=s, send=send, find_jsonl=lambda: j,
                                  capture=lambda: "❯ \n", keys=lambda _k: None, timeout_s=0, sleep=sleep,
                                  now=lambda: "2026-10-22T00:00:00.000Z")
    assert status == 502 and body["error"] == "not sent"
    assert 5.0 in naps                                         # the second look ran: the text may have landed
    assert json.loads(s.read_text())["model"] == "opus"


def test_a_single_version_id_matches_its_own_display_and_not_a_point_release():
    # Claude Code confirms claude-opus-5[1m] as "Opus 5 (1M context)"; the catalog title differs.
    assert AM.display_matches("Opus 5 (1M context)", "claude-opus-5[1m]", "Opus 5 (1M)")
    assert AM.display_matches("Opus 5", "claude-opus-5", None)
    assert not AM.display_matches("Opus 5.5", "claude-opus-5", None)
    assert not AM.display_matches("Opus 5.5 (1M context)", "claude-opus-5[1m]", None)
    assert AM.display_matches("Opus 5.5 (1M context)", "claude-opus-5-5[1m]", None)
    assert not AM.display_matches("Opus 5", "claude-opus-5-5", None)
    assert not AM.display_matches("Sonnet 5", "claude-opus-5", None)


# --- the one automation allowed: limit-watch drops a Fable-limited seat to Opus 5.5 (operator 2026-11-26) ----

FABLE, OPUS1M = "claude-fable-5-1[1m]", "claude-opus-5-5[1m]"


@pytest.fixture
def fable(gw, monkeypatch, tmp_path):
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "claude", FABLE))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, p, st: [
        {"id": FABLE, "title": "Fable 5.1 (1M)"}, {"id": OPUS1M, "title": "Opus 5.5 (1M)"},
        {"id": "claude-sonnet-5-5", "title": "Sonnet 5.5"}])
    (tmp_path / "state" / "usage").mkdir(parents=True)

    def limited(row):
        (tmp_path / "state" / "usage" / "limits.json").write_text(json.dumps({"seats": {"dev": row} if row else {}}))
    limited({"runtime": "claude", "window": "credits", "model": "Fable"})
    return limited


def _drop(model=OPUS1M, actor="automation:limit-watch"):
    return _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": model}, actor=actor)))


def test_limit_watch_drops_a_fable_limited_seat_to_opus_5_5(gw, fable):
    r = _drop()
    assert r.status == 200 and _body(r)["switching"] == "switched"
    assert gw["live"] == [OPUS1M] and gw["stored"] == [("dev", {"model": OPUS1M})]


def test_limit_watch_may_switch_to_nothing_but_opus_5_5(gw, fable):
    r = _drop(model="claude-sonnet-5-5")
    assert r.status == 403 and gw["live"] == []


def test_limit_watch_leaves_a_seat_not_on_fable_alone(gw, fable, monkeypatch):
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "claude", "claude-opus-5[1m]"))
    r = _drop()
    assert r.status == 409 and _body(r)["reason"] == "not_fable" and gw["live"] == []


def test_limit_watch_needs_a_fable_limit_on_record_for_that_seat(gw, fable):
    for row in (None, {"window": "5-hour"}, {"window": "credits", "model": "Opus"}):
        fable(row)
        r = _drop()
        assert r.status == 409 and _body(r)["reason"] == "no_limit"
    assert gw["live"] == []


def test_any_other_automation_actor_is_still_refused(gw, fable):
    for actor in ("automation:bot", "automation", None, "automation:limit-watch-x"):
        r = _drop(actor=actor)
        assert r.status == 403
    assert gw["live"] == []


def test_limit_watch_passes_the_protected_sessions_choke_point(gw, fable, monkeypatch):
    monkeypatch.setattr(G, "_protected_cfg", lambda: {"enabled": True})
    monkeypatch.setattr(G, "_session_is_protected", lambda s, cfg: True)
    assert _drop().status == 200
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": OPUS1M}, actor="automation:bot")))
    assert r.status == 403


def test_r1_the_fable_conditions_are_rechecked_under_the_switch_lock(gw, fable, monkeypatch):
    # a person switched the seat off Fable while this request waited for the lock: the fresh read refuses it
    reads = iter([("dev", {}, "claude", FABLE), ("dev", {}, "claude", "claude-sonnet-5-5")])
    monkeypatch.setattr(G, "_seat_for_session", lambda s: next(reads))
    r = _drop()
    assert r.status == 409 and _body(r)["reason"] == "not_fable" and gw["live"] == []


def test_r1_a_persons_waiting_pick_is_never_replaced_by_the_drop(gw, fable, monkeypatch):
    from scripts import agent_model_pending as AMP
    monkeypatch.setattr(AMP, "get", lambda f, s: {"model": "claude-sonnet-5-5", "by": "app:ios"})
    r = _drop()
    assert r.status == 409 and _body(r)["reason"] == "person_pick_waiting" and gw["live"] == []


# --- the weekly Fable window: proactive drop at 95% and the way back after its reset (gm order msg_514c57ad) ---

import time as _t


def _reading(tmp_path, pct, as_of=None, reset=None, login="strategysimple"):
    (tmp_path / "state" / "account_locations.json").write_text(json.dumps(
        {"accounts": {login: {"where": "shared"}, "default": {"where": "vault"}}}))
    (tmp_path / "state" / "usage" / f"api-claude-{login}.json").write_text(json.dumps(
        {"as_of": _t.time() - 60 if as_of is None else as_of,
         "windows": {"weekly-fable": {"used_pct": pct, "resets_at": reset}}}))


def _dropped(tmp_path, rec):
    (tmp_path / "state" / "limit_watch").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "limit_watch" / "model-drop.json").write_text(json.dumps({"dropped": {"dev": rec}}))


def test_w_proactive_drop_needs_no_banner_when_the_shared_login_reads_95(gw, fable, tmp_path):
    fable(None)                                                             # no banner row
    _reading(tmp_path, 95.0)
    r = _drop()
    assert r.status == 200 and gw["live"] == [OPUS1M]


def test_w_proactive_drop_refused_under_95_or_on_a_stale_reading(gw, fable, tmp_path):
    fable(None)
    for pct, age in ((94.0, 60), (99.0, 31 * 60)):
        _reading(tmp_path, pct, as_of=_t.time() - age)
        r = _drop()
        assert r.status == 409 and _body(r)["reason"] == "no_limit"
    assert gw["live"] == []


def _ours(by="limit-watch", model=OPUS1M):
    from scripts import agent_model_pending as AMP
    AMP.note_switched(AMP.state_path(G.ORCH_DIR), "dev", model, by)


def _back(monkeypatch, current=OPUS1M):
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "claude", current))
    return _drop(model=FABLE)


def test_w_return_to_the_recorded_fable_model_after_the_reset(gw, fable, tmp_path, monkeypatch):
    reset = _t.time() - 600
    _dropped(tmp_path, {"from": FABLE, "resets_at": reset})
    _reading(tmp_path, 3.0, as_of=_t.time() - 60, reset=reset + 7 * 86400)
    _ours()
    r = _back(monkeypatch)
    assert r.status == 200 and gw["live"] == [FABLE]


def test_w_return_refusals(gw, fable, tmp_path, monkeypatch):
    reset = _t.time() - 600
    cases = [
        ({"from": FABLE, "resets_at": reset}, (3.0, _t.time() - 60), "claude-opus-5[1m]", "not_dropped"),
        (None, (3.0, _t.time() - 60), OPUS1M, "no_drop"),
        ({"from": "claude-fable-9[1m]", "resets_at": reset}, (3.0, _t.time() - 60), OPUS1M, "no_drop"),
        ({"from": FABLE, "resets_at": reset}, (96.0, _t.time() - 60), OPUS1M, "not_reset"),
        ({"from": FABLE, "resets_at": reset}, (3.0, reset - 60), OPUS1M, "not_reset"),        # read before the reset
        ({"from": FABLE, "resets_at": _t.time() + 600}, (3.0, _t.time() - 60), OPUS1M, "not_reset"),
    ]
    _ours()
    for rec, (pct, as_of), current, reason in cases:
        _dropped(tmp_path, rec) if rec else _dropped(tmp_path, {})
        _reading(tmp_path, pct, as_of=as_of)
        r = _back(monkeypatch, current)
        assert r.status == 409 and _body(r)["reason"] == reason, (rec, pct, current, _body(r))
    assert gw["live"] == []


def test_w_limit_watch_may_not_switch_to_any_other_model(gw, fable, monkeypatch):
    for m in ("claude-sonnet-5-5", "claude-opus-5[1m]", "claude-fable-5-1; rm", "gpt-5"):
        r = _drop(model=m)
        assert r.status == 403, m
    assert gw["live"] == []


def test_w_the_return_is_rechecked_under_the_lock(gw, fable, tmp_path, monkeypatch):
    reset = _t.time() - 600
    _dropped(tmp_path, {"from": FABLE, "resets_at": reset})
    _reading(tmp_path, 3.0)
    _ours()
    reads = iter([("dev", {}, "claude", OPUS1M), ("dev", {}, "claude", "claude-opus-5[1m]")])
    monkeypatch.setattr(G, "_seat_for_session", lambda s: next(reads))
    r = _drop(model=FABLE)
    assert r.status == 409 and _body(r)["reason"] == "not_dropped" and gw["live"] == []



def test_r1_a_person_switch_after_the_drop_blocks_the_return(gw, fable, tmp_path, monkeypatch):
    reset = _t.time() - 600
    _dropped(tmp_path, {"from": FABLE, "resets_at": reset})
    _reading(tmp_path, 3.0)
    _ours(by="ios", model=OPUS1M)                                          # the person picked Opus again
    r = _back(monkeypatch)
    assert r.status == 409 and _body(r)["reason"] == "moved_since" and gw["live"] == []


def test_r1_every_immediate_switch_records_who_made_it(gw, fable):
    from scripts import agent_model_pending as AMP
    assert _drop().status == 200
    assert AMP.last(AMP.state_path(G.ORCH_DIR), "dev") == {**AMP.last(AMP.state_path(G.ORCH_DIR), "dev"),
                                                          "model": OPUS1M, "by": "limit-watch", "outcome": "switched"}


# --- the model a seat is on NOW (gm 2026-11-26): the live transcript, not the registry's stored model -------
# The first proactive Fable drop switched gm to Opus 5.5, but
# GET /agent-model kept reading registry.json, which still said claude-fable-5-1[1m].

def _transcript(path, *rows):
    """rows: (model, ts) for an answer, or ("set:<display>", ts) for the CLI's switch confirmation."""
    with open(path, "w") as f:
        for model, ts in rows:
            if model.startswith("set:"):
                f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"role": "user", "content":
                        f"<local-command-stdout>Set model to `{model[4:]}` and saved</local-command-stdout>"}}) + "\n")
                continue
            f.write(json.dumps({"type": "assistant", "timestamp": ts, "message": {"model": model}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"content": "x"}}) + "\n")
    return path


DROP = {"model": "claude-opus-5-5[1m]", "at": "2026-11-26T23:10:20+00:00", "outcome": "switched"}


def test_m1_the_newest_evidence_in_the_transcript_is_read(tmp_path):
    p = _transcript(tmp_path / "t.jsonl", ("claude-fable-5-1", "2026-11-26T22:00:00.000Z"),
                    ("claude-opus-5-5", "2026-11-26T23:11:00.000Z"), ("<synthetic>", "2026-11-26T23:11:00.000Z"))
    assert AM.transcript_model(p) == ("model", "claude-opus-5-5", "2026-11-26T23:11:00.000Z")
    q = _transcript(tmp_path / "q.jsonl", ("claude-fable-5-1", "2026-11-26T22:00:00.000Z"),
                    ("set:Opus 5.5 (1M context)", "2026-11-26T23:10:19.000Z"))
    assert AM.transcript_model(q) == ("set", "Opus 5.5 (1M context)", "2026-11-26T23:10:19.000Z")
    assert AM.transcript_model(tmp_path / "missing.jsonl") is None
    assert AM.transcript_model(None) is None


def test_m2_a_dropped_seat_reads_opus_with_its_exact_id_though_the_registry_says_fable():
    seen = ("model", "claude-opus-5-5", "2026-11-26T23:11:00.000Z")
    assert AM.live_model("claude-fable-5-1[1m]", seen, DROP) == "claude-opus-5-5[1m]"
    assert AM.live_model("claude-fable-5-1[1m]", seen, None) == "claude-opus-5-5"


def test_m3_the_stored_id_is_kept_when_the_transcript_agrees_with_it():
    seen = ("model", "claude-fable-5-1", "2026-11-26T22:00:00.000Z")
    assert AM.live_model("claude-fable-5-1[1m]", seen, None) == "claude-fable-5-1[1m]"


def test_m4_a_switch_the_seat_has_not_answered_on_yet_counts_by_its_own_confirmation_line():
    seen = ("set", "Opus 5.5 (1M context)", "2026-11-26T23:10:19.000Z")
    assert AM.live_model("claude-fable-5-1[1m]", seen, DROP) == "claude-opus-5-5[1m]"
    # codex R2 on #672: a fresh occupant switched before its first answer is on the new model
    assert AM.live_model("claude-fable-5-1[1m]", seen, DROP) != "claude-fable-5-1[1m]"
    # a person switched it back after the drop, and the seat has answered since: the transcript wins
    seen2 = ("model", "claude-fable-5-1", "2026-11-26T23:20:00.000Z")
    assert AM.live_model("claude-opus-5-5[1m]", seen2, DROP) == "claude-fable-5-1"
    # a switch that did not happen supplies no id
    failed = dict(DROP, outcome="failed")
    assert AM.live_model("claude-fable-5-1[1m]", ("model", "claude-fable-5-1", "t"), failed) == "claude-fable-5-1[1m]"


def test_m5_no_evidence_is_the_stored_model_never_an_earlier_occupants_switch():
    # codex R1 on #672: the switch record is keyed by tmux name only; a fresh spawn in that pane with
    # nothing in its transcript yet runs its stored model, so the previous occupant's switch never counts.
    fable_switch = dict(DROP, model="claude-fable-5-1[1m]")
    assert AM.live_model("claude-opus-5-5[1m]", None, fable_switch) == "claude-opus-5-5[1m]"
    assert AM.live_model("claude-fable-5-1[1m]", None, None) == "claude-fable-5-1[1m]"
    assert AM.live_model(None, None, None) is None


def test_m6_the_gateway_seat_lookup_reports_the_live_model_for_a_dropped_seat(monkeypatch, tmp_path):
    t = _transcript(tmp_path / "t.jsonl", ("claude-opus-5-5", "2026-11-26T23:11:00.000Z"))
    meta = {"runtime": "claude", "model": "claude-fable-5-1[1m]"}
    monkeypatch.setattr(G, "_load_json", lambda p: {"agents": {"gm": meta}})
    monkeypatch.setattr(G, "_resolve_sess_meta", lambda agents: {"gm": ("gm", meta)})
    monkeypatch.setattr(G, "_agent_status", lambda: type("S", (), {"get_agent_status": staticmethod(
        lambda s: {"process": {"runtime": "claude"}})})())
    monkeypatch.setattr(G, "_seat_transcript_path", lambda s, m=None: t)
    monkeypatch.setattr(G, "_last_switch", lambda s: DROP)
    assert G._seat_for_session("gm") == ("gm", meta, "claude", "claude-opus-5-5[1m]")
    # a Codex seat has no Claude transcript: its stored model stands
    monkeypatch.setattr(G, "_agent_status", lambda: type("S", (), {"get_agent_status": staticmethod(
        lambda s: {"process": {"runtime": "codex"}})})())
    assert G._seat_for_session("gm")[3] == "claude-fable-5-1[1m]"


def test_m7_a_persons_own_switch_resolves_by_the_catalog_never_to_a_model_it_contradicts():
    # codex R3 on #672: registry Fable, no gateway switch, the person re-picks Opus by /model
    seen = ("set", "Opus 5.5 (1M context)", "2026-11-26T23:30:00.000Z")
    ids = ["claude-fable-5-1", "claude-opus-5-5", "claude-opus-5-5[1m]", "claude-sonnet-5-5"]
    assert AM.live_model("claude-fable-5-1[1m]", seen, None, ids) == "claude-opus-5-5[1m]"
    assert AM.live_model("claude-fable-5-1[1m]", ("set", "Opus 5.5", "t"), None, lambda: ids) == "claude-opus-5-5"
    assert AM.live_model("claude-fable-5-1[1m]", seen, None, None) is None        # unknown, not Fable
    boom = lambda: (_ for _ in ()).throw(OSError("catalog"))
    assert AM.live_model("claude-fable-5-1[1m]", seen, None, boom) is None


def test_m8_the_catalog_fallback_never_reports_the_other_context_variant():
    # codex R4 on #672: the live catalog may hold only the 1M Opus; "Opus 5.5" is the 200k one
    assert AM.live_model("claude-fable-5-1[1m]", ("set", "Opus 5.5", "t"), None, ["claude-opus-5-5[1m]"]) is None
    assert AM.live_model("claude-fable-5-1[1m]", ("set", "Opus 5.5 (1M context)", "t"), None,
                         ["claude-opus-5-5"]) is None
