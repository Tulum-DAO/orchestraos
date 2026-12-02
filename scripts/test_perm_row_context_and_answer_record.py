"""A permission card carries the command it is about, and every pane answer says who answered (ITEM 0, 2026-12-02).

2026-12-01 23:16-23:45Z: a subagent's rm-guard prompt sat on a seat for 29 min. The gateway served it as a perm:
row, but the row had no command, so the web could not answer it (/agent-key checks expect.context against the
screen), and the answer at 23:45Z left a menu-answers line with no device and no telemetry row at all.
"""
import json

import answer_telemetry as AT
import scripts.watch_gateway as G

CTX = "Bash command · from the general-purpose agent\nrm -f $RB/*.err\nDangerous rm operation on possibly-empty variable path"
MENU = {"kind": "permission", "question": "Do you want to proceed? [Bash]", "context": CTX,
        "options": [{"n": "1", "label": "Yes"}, {"n": "2", "label": "No"}], "selected_n": "1", "captured_at": 1.0}


class _Req(dict):
    def __init__(self, principal=None, actor=""):
        super().__init__()
        if principal is not None:
            self["principal"] = principal
        self.headers = {"X-Actor": actor} if actor else {}


def test_the_permission_row_carries_the_command_the_web_must_send_back(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    row = G._perm_pseudo_row("pm-x", MENU)
    assert row["menu"]["context"] == CTX
    # what the web sends back as expect.context names THIS prompt to the gateway's check
    assert G._expect_key("pm-x", {"question": row["question"], "context": row["menu"]["context"]}) \
        == G._menu_key("pm-x", MENU)


def test_a_permission_row_with_no_command_has_an_empty_context_and_stays_terminal_only(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    row = G._perm_pseudo_row("pm-x", {**MENU, "context": ""})
    assert row["menu"]["context"] == "" and row["answer_in_terminal"] is True


def _answers(tmp_path, monkeypatch):
    log, tel = tmp_path / "menu-answers.jsonl", tmp_path / "telemetry.jsonl"
    monkeypatch.setenv("MENU_ANSWER_LOG", str(log))
    monkeypatch.setenv("ANSWER_TELEMETRY_PATH", str(tel))
    read = lambda p: [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []  # noqa: E731
    return lambda: (read(log), read(tel))


def test_a_pane_answer_from_a_device_records_the_device_and_a_telemetry_row(monkeypatch, tmp_path):
    rows = _answers(tmp_path, monkeypatch)
    G._record_menu_answer(_Req({"id": "dev_7", "label": "Shaw's iPhone"}), "pm-x", MENU, option_n="1")
    answers, tel = rows()
    assert answers[-1]["device"] == "dev_7:Shaw's iPhone" and answers[-1]["kind"] == "permission"
    assert tel[-1]["event"] == "menu_answered" and tel[-1]["session"] == "pm-x"
    assert tel[-1]["device"] == "dev_7:Shaw's iPhone" and tel[-1]["option_n"] == "1" and tel[-1]["dismissed"] is False


def test_the_fleet_bearer_is_no_device_and_a_dismiss_is_recorded_too(monkeypatch, tmp_path):
    rows = _answers(tmp_path, monkeypatch)
    G._record_menu_answer(_Req({"id": "legacy"}), "pm-x", MENU, dismissed=True)
    answers, tel = rows()
    assert answers[-1]["device"] is None
    assert tel[-1]["event"] == "menu_answered" and tel[-1]["dismissed"] is True and tel[-1]["device"] is None


def test_a_broken_telemetry_log_never_fails_the_answer_record(monkeypatch, tmp_path):
    rows = _answers(tmp_path, monkeypatch)
    monkeypatch.setattr(AT, "_emit", lambda rec: (_ for _ in ()).throw(OSError("disk full")))
    G._record_menu_answer(_Req(), "pm-x", MENU, option_n="2")
    answers, _ = rows()
    assert answers[-1]["option_n"] == "2"
