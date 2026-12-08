# RED-first: the install brain may be a named CLI brain ("claude:opus") with the API brain as a LOGGED fallback.
# The owner does not want Arturo answering on the API brain (Gemini) by default; it stays only for when the named
# brain fails, and every swap is logged (INSTALL-BRAIN-FALLBACK), never silent.
import logging

from services.arturo import brain as B


def _probes(*rows):
    return [{"id": rid, "cli": cli, "installed": True, "authed": ok} for rid, cli, ok in rows]


class _Api(B.Brain):
    kind = "api"
    model = "gemini-2.5-flash"

    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None):
        self.calls += 1
        if stream:
            return (B.make_chunk(c) for c in ["from ", "api"])
        return B.make_response("from api")

    def describe(self):
        return {"kind": "api", "model": self.model, "provider": "gemini"}


def _boom(spec, timeout):
    raise RuntimeError("cli exploded")


def test_install_brain_names_the_cli_brain_and_its_fallback():
    api = _Api()
    b = B.install_brain("claude:opus", api, _probes(("claude", "claude", True)), runner=lambda s, t: "hi")
    d = b.describe()
    assert d["kind"] == "runtime" and d["runtime"] == "claude" and d["model"] == "opus"
    assert d["fallback"] == {"kind": "api", "model": "gemini-2.5-flash", "provider": "gemini"}
    assert b.kind == "runtime" and b.model == "opus"


def test_the_cli_brain_answers_and_the_fallback_is_not_called():
    api = _Api()
    b = B.install_brain("claude:opus", api, _probes(("claude", "claude", True)), runner=lambda s, t: "from opus")
    assert b.complete([{"role": "user", "content": "hi"}]).choices[0].message.content == "from opus"
    assert api.calls == 0


def test_a_failed_cli_turn_is_answered_by_the_fallback_and_logged(caplog):
    api = _Api()
    b = B.install_brain("claude:opus", api, _probes(("claude", "claude", True)), runner=_boom)
    with caplog.at_level(logging.WARNING):
        r = b.complete([{"role": "user", "content": "hi"}])
    assert r.choices[0].message.content == "from api"          # not the CLI's apology sentence
    assert api.calls == 1
    assert any("INSTALL-BRAIN-FALLBACK" in m for m in caplog.messages)


def test_a_failed_streamed_turn_streams_the_fallback():
    api = _Api()
    b = B.install_brain("claude:opus", api, _probes(("claude", "claude", True)), runner=_boom)
    chunks = list(b.complete([{"role": "user", "content": "hi"}], stream=True))
    assert "".join(c.choices[0].delta.content for c in chunks) == "from api"


def test_the_fallback_leaves_the_turn_unfailed_and_the_strict_flag_as_it_was():
    api = _Api()
    b = B.install_brain("claude:opus", api, _probes(("claude", "claude", True)), runner=_boom)
    tok = B.STRICT_TURN.set(False)
    try:
        b.complete([{"role": "user", "content": "hi"}])
        assert B.TURN_FAILURE.get() is None
        assert B.STRICT_TURN.get() is False
    finally:
        B.STRICT_TURN.reset(tok)


def test_a_cli_that_is_not_logged_in_keeps_the_api_brain_with_a_log_line(caplog):
    api = _Api()
    with caplog.at_level(logging.WARNING):
        b = B.install_brain("claude:opus", api, _probes(("claude", "claude", False)))
    assert b is api
    assert any("INSTALL-BRAIN-UNAVAILABLE" in m for m in caplog.messages)


def test_no_spec_keeps_the_selected_brain():
    api = _Api()
    assert B.install_brain("", api, _probes(("claude", "claude", True))) is api
    assert B.install_brain(None, api, []) is api
