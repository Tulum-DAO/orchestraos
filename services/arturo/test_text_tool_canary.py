"""The daily text canary passes only on a 200 turn that answered and called the expected tool; anything else is a
FAIL line, exit 1, and one alarm when ARTURO_CANARY_ALARM_TO is set (never on a pass)."""
from services.arturo import text_tool_canary as canary


class _Proxy:
    def __init__(self, result=None, raises=None):
        self.result, self.raises, self.calls = result, raises, []

    def text_turn(self, text, conversation_id, principal=None, record=True):
        self.calls.append((text, conversation_id, principal, record))
        if self.raises:
            raise self.raises
        return self.result


def _run(monkeypatch, proxy, alarm_to="gm"):
    if alarm_to:
        monkeypatch.setenv(canary.ALARM_ENV, alarm_to)
    else:
        monkeypatch.delenv(canary.ALARM_ENV, raising=False)
    monkeypatch.delenv(canary.ASK_ENV, raising=False)
    monkeypatch.delenv(canary.TOOL_ENV, raising=False)
    alarms, lines = [], []
    rc = canary.main(proxy=proxy, alarm=lambda to, line: alarms.append((to, line)), out=lines.append)
    return rc, alarms, lines


def test_pass_mails_nobody_and_saves_nothing(monkeypatch):
    p = _Proxy((200, {"ok": True, "reply_text": "WhatsApp intake is running.", "tools_called": ["pipeline_status"]}))
    rc, alarms, lines = _run(monkeypatch, p)
    assert rc == 0 and alarms == [] and "PASS" in lines[0]
    text, conv, principal, record = p.calls[0]
    assert principal == "fleet" and record is False and conv.startswith("canary_")


def test_refused_follow_up_round_alarms(monkeypatch):
    # the 12-01..12-05 failure: the tool ran, the follow-up round was refused, the turn came back an error
    p = _Proxy((502, {"ok": False, "error": "brain failed", "reply_text": "", "tools_called": ["pipeline_status"]}))
    rc, alarms, lines = _run(monkeypatch, p)
    assert rc == 1 and len(alarms) == 1 and alarms[0][0] == "gm"
    assert "status 502" in alarms[0][1] and "empty answer" in alarms[0][1]


def test_empty_answer_alarms(monkeypatch):
    rc, alarms, _ = _run(monkeypatch, _Proxy((200, {"ok": True, "reply_text": "  ", "tools_called": ["pipeline_status"]})))
    assert rc == 1 and "empty answer" in alarms[0][1]


def test_answer_without_the_tool_alarms(monkeypatch):
    rc, alarms, _ = _run(monkeypatch, _Proxy((200, {"ok": True, "reply_text": "Probably.", "tools_called": []})))
    assert rc == 1 and "pipeline_status not called (called: none)" in alarms[0][1]


def test_a_crashing_turn_is_a_fail_not_a_crash(monkeypatch):
    rc, alarms, _ = _run(monkeypatch, _Proxy(raises=RuntimeError("boom")))
    assert rc == 1 and "raised RuntimeError" in alarms[0][1]


def test_no_alarm_seat_prints_only(monkeypatch):
    rc, alarms, lines = _run(monkeypatch, _Proxy((200, {"ok": True, "reply_text": "", "tools_called": []})), alarm_to=None)
    assert rc == 1 and alarms == [] and lines[0].split(" ", 1)[1].startswith("FAIL")


def test_a_failed_alarm_send_still_exits_1(monkeypatch):
    monkeypatch.setenv(canary.ALARM_ENV, "gm")
    lines = []

    def bad(to, line):
        raise OSError("store locked")
    rc = canary.main(proxy=_Proxy((200, {"ok": True, "reply_text": "", "tools_called": []})), alarm=bad, out=lines.append)
    assert rc == 1 and lines[-1] == "alarm not sent: OSError"
