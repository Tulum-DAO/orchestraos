"""service_watch: one alarm per outage (mail + one card) once a service has been down 10+ min, cleared on recovery."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import service_watch as W  # noqa: E402


class Fakes:
    def __init__(self):
        self.up = {"gateway": True, "arturo_native": False}
        self.mails, self.cards, self.resolved = [], [], []
        self.mail_ok = True

    def check(self, host, port):
        return self.up[{8890: "gateway", 5076: "arturo_native"}[port]]

    def mail(self, subject, body):
        self.mails.append(subject)
        return self.mail_ok

    def file_card(self, name, label, down_since):
        self.cards.append(name)
        return f"apr_{name}"

    def resolve_card(self, rid, line):
        self.resolved.append(rid)
        return True


SVCS = [("gateway", "127.0.0.1", 8890), ("arturo_native", "127.0.0.1", 5076)]


def _tick(f, state, now):
    return W.tick(SVCS, state, now, check=f.check, mail=f.mail, file_card=f.file_card, resolve_card=f.resolve_card,
                  down_after=600)


def test_down_under_ten_minutes_says_nothing_then_one_alarm_then_quiet():
    f, st = Fakes(), {}
    _tick(f, st, 1000)
    _tick(f, st, 1599)
    assert f.mails == [] and f.cards == [] and st["arturo_native"]["down_since"] == 1000
    _tick(f, st, 1600)
    assert len(f.mails) == 1 and "arturo_native" in f.mails[0] and f.cards == ["arturo_native"]
    _tick(f, st, 1660)
    _tick(f, st, 5000)
    assert len(f.mails) == 1 and f.cards == ["arturo_native"]                 # one per outage
    assert "gateway" not in st or not st["gateway"].get("down_since")


def test_recovery_resolves_the_card_mails_once_and_rearms():
    f, st = Fakes(), {}
    _tick(f, st, 1000)
    _tick(f, st, 1600)
    f.up["arturo_native"] = True
    _tick(f, st, 1700)
    assert f.resolved == ["apr_arturo_native"] and len(f.mails) == 2 and "back" in f.mails[1]
    assert "arturo_native" not in st
    f.up["arturo_native"] = False
    _tick(f, st, 2000)
    _tick(f, st, 2600)
    assert len(f.mails) == 3 and f.cards == ["arturo_native", "arturo_native"]


def test_a_blip_that_recovers_before_the_alarm_says_nothing():
    f, st = Fakes(), {}
    _tick(f, st, 1000)
    f.up["arturo_native"] = True
    _tick(f, st, 1100)
    assert f.mails == [] and f.cards == [] and f.resolved == [] and "arturo_native" not in st


def test_a_mail_that_fails_is_tried_again_next_tick_without_a_second_card():
    f, st = Fakes(), {}
    f.mail_ok = False
    _tick(f, st, 1000)
    _tick(f, st, 1600)
    f.mail_ok = True
    _tick(f, st, 1660)
    assert len(f.mails) == 2 and all("DOWN" in m for m in f.mails) and f.cards == ["arturo_native"]
    _tick(f, st, 1720)
    assert len(f.mails) == 2                                                  # sent once it went


def test_state_survives_a_restart_of_the_beat(tmp_path):
    p = tmp_path / "service-watch.json"
    f, st = Fakes(), {}
    _tick(f, st, 1000)
    W.save_state(p, st)
    st2 = W.load_state(p)
    _tick(f, st2, 1600)
    assert len(f.mails) == 1 and json.loads(p.read_text())["arturo_native"]["down_since"] == 1000


def test_parse_svc():
    assert W.parse_svc("arturo_native=127.0.0.1:5076") == ("arturo_native", "127.0.0.1", 5076)


def test_the_card_is_a_pending_waiting_on_you_task_and_the_server_closes_it(tmp_path):
    from approval_schema import ApprovalStore
    s = ApprovalStore(db_path=tmp_path / "tasks.db")
    s.migrate()
    file_card, resolve_card = W.card_functions(s)
    rid = file_card("arturo_native", "Arturo's native voice service", 1000.0)
    row = s.get(rid)
    assert row["status"] == "pending" and row["kind"] == "human_task"
    assert row["question"] == "Arturo's native voice service is down" and row["summary"].startswith("Decide by: ")
    assert file_card("arturo_native", "Arturo's native voice service", 1000.0) == rid     # same outage: same card
    assert resolve_card(rid, "BACK UP") is True and s.get(rid)["status"] == "resolved_elsewhere"
