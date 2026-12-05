"""The native after-call answer runs the caller's ask through the text turn and posts ONE line itself: that turn must
save nothing to the thread (else the thread holds the answer twice), and a failed turn of the DEFAULT brain must be an
error (else its apology is posted as the answer)."""
import importlib.util
import pathlib

from services.arturo.conftest import as_fleet


def _load_proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_ARTURO_BRAIN", "api")
    spec = importlib.util.spec_from_file_location("arturo_proxy_norecord", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return as_fleet(mod)


def _recording(P, monkeypatch):
    saved = []
    monkeypatch.setattr(P, "_record_text_turn", lambda **kw: saved.append(kw["reply"]))
    return saved


def test_record_false_saves_nothing_and_returns_the_reply(monkeypatch, tmp_path):
    P = _load_proxy(monkeypatch, tmp_path)
    saved = _recording(P, monkeypatch)
    P._brain_reply = lambda m, c: ("Yes, it's running.", [])
    status, body = P.text_turn("is it running", "web_norec1", principal="fleet", record=False)
    assert status == 200 and body["reply_text"] == "Yes, it's running." and saved == []


def test_an_ordinary_turn_still_saves(monkeypatch, tmp_path):
    P = _load_proxy(monkeypatch, tmp_path)
    saved = _recording(P, monkeypatch)
    P._brain_reply = lambda m, c: ("Yes.", [])
    assert P.text_turn("is it running", "web_norec2", principal="fleet")[0] == 200 and saved == ["Yes."]


def test_record_false_a_failed_default_brain_is_an_error_not_its_apology(monkeypatch, tmp_path):
    P = _load_proxy(monkeypatch, tmp_path)
    saved = _recording(P, monkeypatch)

    def failing(m, c):
        P._brain.TURN_FAILURE.set({"code": "brain_http_500"})
        return "Sorry, I couldn't reach my brain just now.", []
    P._brain_reply = failing
    status, body = P.text_turn("is it running", "web_norec3", principal="fleet", record=False)
    assert status == 502 and body["ok"] is False and body["error"] == "brain_http_500" and saved == []
    P._brain_reply = lambda m, c: ("  ", [])
    status, body = P.text_turn("is it running", "web_norec4", principal="fleet", record=False)
    assert status == 502 and body["error"] == "empty_response"
