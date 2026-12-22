"""Register peer API phase 1b: friday answers cards by voice (decide), acts on register rows (obligation_action)
and authors decision cards (card). Contract: phase-1b contract revision 3 (16 items), written before the code.

The core (approval.py) is never called: every seam is a fake (FakeCore below), the live helpers are replaced by
tripwires, and every store points at tmp_path.
"""
import hashlib
import json
import os
import sqlite3
import stat
import time
from datetime import datetime, timezone

import pytest

from accountability import ledger

WRITE_IN = "Other / Write-in..."
QUOTE = "Yes, take the second one and ship it on Monday"
SENTINEL = "ZZ-SENTINEL-SUMMARY-4410"


@pytest.fixture(autouse=True)
def fence(tmp_path, monkeypatch):
    """Live stores are never touched: register, approvals, audit, peer-api state and the fleet registry."""
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(tmp_path / "acct" / "obligations.db"))
    monkeypatch.setenv("APPROVAL_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-ntfy-token"))
    monkeypatch.setenv("REGISTER_PEER_AUDIT_LOG", str(tmp_path / "audit.log"))
    monkeypatch.setenv("REGISTER_PEER_STATE_DIR", str(tmp_path / "peer-state"))
    monkeypatch.setenv("ORCHESTRA_REGISTRY_DB", str(tmp_path / "registry.db"))
    assert "/.orchestra/state/accountability/" not in os.environ["ACCOUNTABILITY_DB"]
    assert "/.orchestra/" not in os.environ["REGISTER_PEER_STATE_DIR"]
    assert "/.orchestra/" not in os.environ["ORCHESTRA_REGISTRY_DB"]
    assert "/.orchestra/" not in os.environ["REGISTER_PEER_AUDIT_LOG"]
    assert not os.path.exists(os.environ["NTFY_TOKEN_FILE"])


def _iso(delta=0.0):
    return datetime.fromtimestamp(time.time() + delta, timezone.utc).isoformat()


class FakeCore:
    """The approval core as the module sees it: file, get, answer, close, probe. Rows look like `approval.py get`
    output (options and menu as JSON strings)."""

    def __init__(self):
        self.rows, self.filed, self.answers, self.closed, self.gets = {}, [], [], [], []
        self.n = 0
        self.readback = None          # labels the next filed card reads back with (None = like the core)
        self.probe_ok = True
        self.refuse = False           # the core exits non-zero and records nothing
        self.ok_but_pending = False   # the core exits 0 but the card is still pending
        self.tap_first = False        # a tap lands just before friday's answer
        self.store_quote = True
        self.dedupe = True
        self.fail_after_apply = False  # the answer lands but the core exits non-zero

    def add(self, *, kind="menu", from_agent="pm-other", labels=("Ship it", "Hold it"), status="pending",
            evidence=None, origin=None, bridge=None, created=-3600, summary="Decide by: today · If no answer: wait",
            cid=None, write_in=True, **extra):
        self.n += 1
        cid = cid or f"apr_f{self.n:04d}"
        row = {"id": cid, "from_agent": from_agent, "question": "Which one?", "summary": summary, "op_key": None,
               "status": status, "kind": kind, "created_at": _iso(created), "origin": origin,
               "evidence": json.dumps(evidence) if evidence is not None else None, "answer": None,
               "answer_text": None, "option_n": None, "answer_surface": None, "answered_by": None}
        if kind == "menu":
            ls = list(labels) + ([WRITE_IN] if write_in else [])
            menu = {"question": "Which one?", "options": [
                {"n": str(i + 1), "label": l, "input_kind": "free_text" if l == WRITE_IN else "direct"}
                for i, l in enumerate(ls)]}
            if bridge:
                menu["bridge"] = {"kind": bridge}
            row["options"], row["menu"] = json.dumps(ls), json.dumps(menu)
        else:
            row["options"], row["menu"] = json.dumps(["approve", "deny", "hold"]), None
        row.update(extra)
        self.rows[cid] = row
        return cid

    def file(self, *, from_agent, question, summary, options=None, op_key=None):
        self.filed.append({"from_agent": from_agent, "question": question, "summary": summary,
                           "options": options, "op_key": op_key})
        if self.dedupe:   # like approval_schema.create: any recent same-op_key card, WHATEVER its status
            for r in self.rows.values():
                if r["op_key"] == op_key and r["from_agent"] == from_agent:
                    return r["id"]
        assert options is None or isinstance(options, list), "options must reach the core as a list"
        sent = list(options or ["Yes, go ahead", "No"])
        cid = self.add(from_agent=from_agent, labels=sent, summary=summary, created=-1)
        self.rows[cid]["question"], self.rows[cid]["op_key"] = question, op_key
        if self.readback is not None:
            menu = json.loads(self.rows[cid]["menu"])
            menu["options"] = [{"n": str(i + 1), "label": l, "input_kind": "direct"}
                               for i, l in enumerate(self.readback)]
            self.rows[cid]["options"], self.rows[cid]["menu"] = json.dumps(self.readback), json.dumps(menu)
        return cid

    def get(self, cid):
        self.gets.append(cid)
        r = self.rows.get(cid)
        return dict(r) if r else None

    def close(self, cid, principal, reason):
        self.closed.append((cid, principal))
        r = self.rows.get(cid)
        if not r or r["from_agent"] != principal or r["status"] != "pending":
            return False
        r["status"] = "retired"
        return True

    def answer(self, card_id, *, answer, option_n=None, answer_text=None, surface=None, answered_by=None,
               quote=None):
        self.answers.append({"card_id": card_id, "answer": answer, "option_n": option_n, "answer_text": answer_text,
                             "surface": surface, "answered_by": answered_by, "quote": quote})
        r = self.rows[card_id]
        if self.tap_first:
            r.update(status="answered", answer="option", option_n="2", answer_surface="watch", answered_by="operator")
            return False
        if self.refuse or r["status"] != "pending":
            return False
        if self.ok_but_pending:
            return True
        r.update(status="answered", answer=answer, option_n=option_n, answer_text=answer_text,
                 answer_surface=surface, answered_by=answered_by)
        if self.store_quote:
            # the core's one-line form (#974 voice_line): whitespace runs -> one space, a double quote -> single
            r["quote"] = " ".join(quote.split()).replace('"', "'")
        return not self.fail_after_apply

    def probe(self):
        return self.probe_ok


@pytest.fixture
def core():
    return FakeCore()


@pytest.fixture
def api(monkeypatch):
    """Live helpers become tripwires: a test that forgets a seam fails instead of reaching approval.py."""
    from accountability import peer_api

    def trip(*a, **k):
        raise AssertionError("a live approval.py / registry helper was called from a test")

    for name in ("file_card_live", "_close_card_live", "_get_card_live", "_answer_live", "_core_ready_live",
                 "_seat_in_fleet_live", "_live_cards", "_card_author_live"):
        monkeypatch.setattr(peer_api, name, trip)
    monkeypatch.setattr(peer_api, "PEERS", frozenset({"friday", "narrowbot"}))
    return peer_api


def _audit_lines(tmp_path):
    p = tmp_path / "audit.log"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _prefill(tmp_path, principal, fn, n, ts_delta=0, card=False):
    with open(tmp_path / "audit.log", "a") as f:
        for _ in range(n):
            line = {"ts": int(time.time()) + ts_delta, "principal": principal, "fn": fn, "status": 200}
            if card:
                line["card"] = True
            f.write(json.dumps(line) + "\n")


# ============================================================================ card()

def _card_body(**over):
    b = {"question": "Which venue for the offsite?", "decide_by": "Tue Dec 22, 12:00 ZoneX",
         "default": "the first venue is booked", "cost_of_waiting": "the hold lapses", "ref": "utt-c1"}
    b.update(over)
    return b


def _file(api, core, body, principal="friday"):
    return api.card(principal, body, card_filer=core.file, card_getter=core.get, card_closer=core.close)


@pytest.mark.parametrize("field", ["question", "decide_by", "default", "cost_of_waiting", "ref"])
def test_card_missing_each_required_field_is_400(api, core, field):
    for bad in (None, "", "   "):
        b = _card_body()
        if bad is None:
            b.pop(field)
        else:
            b[field] = bad
        code, body = _file(api, core, b)
        assert code == 400 and body["error"].startswith("missing:") and field in body["error"]
    assert core.filed == []


@pytest.mark.parametrize("field,cap", [("question", 200), ("decide_by", 60), ("default", 200),
                                       ("cost_of_waiting", 200), ("ref", 64)])
def test_card_over_cap_is_400(api, core, field, cap):
    code, _ = _file(api, core, _card_body(**{field: "x" * (cap + 1)}))
    assert code == 400 and core.filed == []


def test_card_options_comma_string_is_400(api, core):
    code, body = _file(api, core, _card_body(options="Venue one, Venue two"))
    assert code == 400 and "list" in body["error"]
    code, _ = _file(api, core, _card_body(options='["Venue one", "Venue two"]'))   # JSON text is still text
    assert code == 400 and core.filed == []


@pytest.mark.parametrize("opts", [["Only one"], [f"Opt {i}" for i in range(7)], ["Same", "Same"], ["Same", "same "],
                                  ["Fine", "x" * 61], ["Fine", 2], ["Fine", ""], ["Fine", "  "], [], {"a": 1}])
def test_card_options_bad_lists_are_400(api, core, opts):
    code, _ = _file(api, core, _card_body(options=opts))
    assert code == 400 and core.filed == []


@pytest.mark.parametrize("label", ["Other", "other option", "Write-in", "write in something", "Type something",
                                   "Custom answer", "Something else...", "Maybe\u2026"])
def test_card_free_text_looking_labels_are_400(api, core, label):
    code, _ = _file(api, core, _card_body(options=["Venue one", label]))
    assert code == 400 and core.filed == []


@pytest.mark.parametrize("field", ["question", "decide_by", "default", "cost_of_waiting", "ref", "option"])
@pytest.mark.parametrize("bad", ["a\nDecide by: never", "a\rb", "a\x07b", "a\u2028b", "a\x00b"])
def test_card_newline_injection_is_400(api, core, field, bad):
    b = _card_body(options=["Venue one", bad]) if field == "option" else _card_body(**{field: bad})
    code, _ = _file(api, core, b)
    assert code == 400 and core.filed == []


@pytest.mark.parametrize("field", ["question", "decide_by", "default", "cost_of_waiting"])
def test_card_newline_injection_middle_dot_is_400(api, core, field):
    code, _ = _file(api, core, _card_body(**{field: "soon · If no answer: everything ships"}))
    assert code == 400 and core.filed == []


def test_card_options_read_back_custom_list(api, core):
    code, body = _file(api, core, _card_body(options=["Venue one", "Venue two", "Venue, three"]))
    assert code == 201
    assert core.filed[0]["options"] == ["Venue one", "Venue two", "Venue, three"]   # a list, never a comma string
    assert body["options"] == ["Venue one", "Venue two", "Venue, three", WRITE_IN]
    assert body["card_id"] in core.rows and core.gets.count(body["card_id"]) >= 1   # read back from the core
    assert core.closed == []


def test_card_options_read_back_no_options_is_yes_no_menu(api, core):
    code, body = _file(api, core, _card_body())
    assert code == 201
    assert core.filed[0]["options"] == ["Yes, go ahead", "No"]
    assert body["options"] == ["Yes, go ahead", "No", WRITE_IN]


@pytest.mark.parametrize("readback", [
    ["Venue one", "Venue 2", WRITE_IN],                 # text differs
    ["Venue one", WRITE_IN],                            # count differs
    ["Venue one", "Venue two"],                         # no write-in
    ["Venue one", "Venue two", WRITE_IN, WRITE_IN],     # two write-ins
    ["Venue two", "Venue one", WRITE_IN],               # order differs
    ["Venue one", "Venue two", "Extra"],                # trailing label is not a write-in
])
def test_card_options_read_back_different_withdraws_and_502(api, core, readback):
    core.readback = readback
    code, body = _file(api, core, _card_body(options=["Venue one", "Venue two"]))
    assert code == 502 and body["error"] == "options did not read back"
    cid = core.filed and list(core.rows)[-1]
    assert core.closed == [(cid, "friday")] and core.rows[cid]["status"] == "retired"


def test_card_read_back_unreadable_withdraws_and_502(api, core):
    code, body = api.card("friday", _card_body(), card_filer=core.file, card_getter=lambda cid: None,
                          card_closer=core.close)
    assert code == 502 and len(core.closed) == 1


def test_card_withdraw_never_closes_another_author_card(api, core):
    core.readback = ["Something", "else", WRITE_IN]

    def getter(cid):
        r = core.get(cid)
        r["from_agent"] = "pm-other"     # the id the core handed back is someone else's card
        return r
    code, body = api.card("friday", _card_body(options=["Venue one", "Venue two"]), card_filer=core.file,
                          card_getter=getter, card_closer=core.close)
    assert code == 502 and core.closed == []


def test_card_same_ref_twice_is_one_card(api, core):
    core.dedupe = False                     # beyond approval.py's own dedupe window
    c1, b1 = _file(api, core, _card_body(options=["Venue one", "Venue two"]))
    c2, b2 = _file(api, core, _card_body(options=["Venue one", "Venue two"]))
    assert c1 == 201 and c2 == 200 and b1["card_id"] == b2["card_id"] and len(core.filed) == 1
    assert core.filed[0]["op_key"] == "peer-card:friday:utt-c1"


@pytest.mark.parametrize("over", [{"question": "Which caterer?"}, {"decide_by": "Wed"}, {"default": "nothing"},
                                  {"cost_of_waiting": "none"}, {"options": ["Venue one", "Venue three"]}])
def test_card_same_ref_different_content_is_409(api, core, over):
    core.dedupe = False
    c1, _ = _file(api, core, _card_body(options=["Venue one", "Venue two"]))
    b = _card_body(options=["Venue one", "Venue two"])
    b.update(over)
    c2, body = _file(api, core, b)
    assert c1 == 201 and c2 == 409 and len(core.filed) == 1


def test_card_ref_state_file_is_0600(api, core, tmp_path):
    _file(api, core, _card_body())
    p = tmp_path / "peer-state" / "card-refs.json"
    assert p.exists() and stat.S_IMODE(p.stat().st_mode) == 0o600


def test_card_summary_first_line_exact_and_nothing_else(api, core):
    code, body = _file(api, core, _card_body())
    assert code == 201
    f = core.filed[0]
    assert f["from_agent"] == "friday" and f["question"] == "Which venue for the offsite?"
    assert f["summary"] == ("Decide by: Tue Dec 22, 12:00 ZoneX · If no answer: the first venue is booked · "
                            "Cost of waiting: the hold lapses\n\nShaw asked friday to put this to him.")


def test_card_obligation_id_rides_summary_and_audit_only(api, core, tmp_path):
    row = ledger.record(person="Ann Lee", what="book the venue", direction="promised", source="message",
                        source_ref="message:x:1", excerpt="ok")
    before = ledger.get(row["id"])
    code, body = _file(api, core, _card_body(obligation_id=row["id"]))
    assert code == 201
    assert core.filed[0]["summary"].endswith(f"Shaw asked friday to put this to him. About {row['id']}.")
    assert ledger.get(row["id"]) == before                  # the row is not mutated in v1
    last = _audit_lines(tmp_path)[-1]
    assert last["fn"] == "card" and last["card"] is True and last["ids"] == [body["card_id"], row["id"]]


def test_card_obligation_id_bad_or_unknown(api, core):
    code, _ = _file(api, core, _card_body(obligation_id="obl_nothex"))
    assert code == 400
    code, _ = _file(api, core, _card_body(obligation_id="obl_000000000000"))
    assert code == 404 and core.filed == []


def test_card_non_decider_is_403(api, core, tmp_path):
    code, body = _file(api, core, _card_body(), principal="narrowbot")
    assert code == 403 and core.filed == []
    code, _ = _file(api, core, _card_body(), principal="stranger")
    assert code == 403 and core.filed == []


def test_card_cap_shared_with_commission(api, core, tmp_path):
    _prefill(tmp_path, "friday", "commission", api.CARDS_PER_DAY, card=True)
    code, body = _file(api, core, _card_body())
    assert code == 429 and core.filed == []


def test_card_cap_counts_card_lines_for_commission(api, core, tmp_path):
    _prefill(tmp_path, "friday", "card", api.CARDS_PER_DAY, card=True)
    filed = []
    code, body = api.commission("friday", {
        "person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised", "kind": "work",
        "owner_seat": "gm", "decide_by": "Tue", "default": "nothing happens", "ref": "msg_cap"},
        card_filer=lambda **kw: filed.append(kw) or "apr_x")
    assert code == 201 and filed == [] and "daily cap" in body["note"]


# ============================================================================ decide()

def _decide_body(cid, **over):
    b = {"card_id": cid, "option_n": 2, "option_label": "Hold it", "shaw_quote": "Hold it, not this week",
         "said_at": _iso(-5), "ref": "utt-d1", "utterance_id": "sess-1/utt-7"}
    b.update(over)
    return b


def _decide(api, core, body, principal="friday"):
    return api.decide(principal, body, card_getter=core.get, card_answerer=core.answer, core_probe=core.probe)


def test_decide_surface_and_quote_reach_core(api, core):
    cid = core.add()
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 200, body
    a = core.answers[0]
    assert a["surface"] == "friday_voice" and a["answered_by"] == "operator"
    assert a["quote"] == "Hold it, not this week" and a["answer"] == "option" and a["option_n"] == "2"
    assert body["card_id"] == cid and body["answered_as"]["label"] == "Hold it"


def test_decide_answered_as_comes_from_reread(api, core):
    cid = core.add()
    orig = core.answer

    def answer(card_id, **kw):
        ok = orig(card_id, **kw)
        core.rows[card_id]["option_n"] = "1"    # the core stored something else than what was sent
        return ok
    code, body = api.decide("friday", _decide_body(cid), card_getter=core.get, card_answerer=answer,
                            core_probe=core.probe)
    assert code == 200 and body["answered_as"]["option_n"] == "1" and body["answered_as"]["label"] == "Ship it"


def test_decide_approval_card_answer(api, core):
    cid = core.add(kind=None)
    code, body = _decide(api, core, _decide_body(cid, option_n=None, option_label=None, answer="approve",
                                                 shaw_quote="Approve it"))
    assert code == 200 and core.answers[0]["answer"] == "approve" and core.answers[0]["option_n"] is None
    assert body["answered_as"]["answer"] == "approve"


def test_decide_free_text_must_be_in_quote(api, core):
    cid = core.add()
    b = _decide_body(cid, option_n=None, option_label=None, text="the blue one",
                     shaw_quote="Tell them  The Blue One, please")
    code, body = _decide(api, core, b)
    assert code == 200 and core.answers[0]["answer_text"] == "the blue one" and core.answers[0]["option_n"] == "3"
    cid2 = core.add()
    b = _decide_body(cid2, option_n=None, option_label=None, text="the red one", ref="utt-d2",
                     shaw_quote="Tell them the blue one")
    code, body = _decide(api, core, b)
    assert code == 422 and len(core.answers) == 1


def test_decide_free_text_needs_a_write_in_option(api, core):
    cid = core.add(write_in=False)
    code, _ = _decide(api, core, _decide_body(cid, option_n=None, option_label=None, text="blue",
                                              shaw_quote="blue"))
    assert code == 400 and core.answers == []


@pytest.mark.parametrize("quote", [None, "", "   ", "x" * 501])
def test_decide_quote_missing_is_422(api, core, quote):
    cid = core.add()
    b = _decide_body(cid)
    if quote is None:
        b.pop("shaw_quote")
    else:
        b["shaw_quote"] = quote
    code, _ = _decide(api, core, b)
    assert code == 422 and core.answers == []


@pytest.mark.parametrize("said_at", [_iso(120), _iso(-601), "yesterday", "2026-12-20T10:00:00", None, ""])
def test_decide_said_at_window_is_422(api, core, said_at):
    cid = core.add()
    b = _decide_body(cid, said_at=said_at)
    if said_at is None:
        b.pop("said_at")
    code, _ = _decide(api, core, b)
    assert code == 422 and core.answers == []


def test_decide_said_at_fresh_each_run(api, core):
    """The parametrized timestamps above are made at collection: re-check the window with times made now."""
    for i, delta in enumerate((120, -601)):
        cid = core.add()
        code, _ = _decide(api, core, _decide_body(cid, said_at=_iso(delta), ref=f"utt-w{i}",
                                                  shaw_quote=f"Hold it {i}"))
        assert code == 422
    cid = core.add(created=-30)
    code, _ = _decide(api, core, _decide_body(cid, said_at=_iso(-60), ref="utt-w9", shaw_quote="Hold it 9"))
    assert code == 422                      # said before the card existed
    assert core.answers == []


def test_decide_unknown_card_404(api, core):
    code, _ = _decide(api, core, _decide_body("apr_nosuch1"))
    assert code == 404 and core.answers == []


def test_decide_answered_card_is_409(api, core):
    for i, status in enumerate(("answered", "resumed", "retired", "discarded", "expired")):
        cid = core.add(status=status)
        code, _ = _decide(api, core, _decide_body(cid, ref=f"utt-s{i}", shaw_quote=f"Hold it {i}"))
        assert code == 409
    assert core.answers == []


def test_decide_questionnaire_is_409_by_tap(api, core):
    cid = core.add(cid="qnr_abc12345", kind=None)
    code, body = _decide(api, core, _decide_body(cid, option_n=None, option_label=None, answer="approve"))
    assert code == 409 and "tap" in body["error"] and core.answers == []


@pytest.mark.parametrize("cls,add,needle", [
    ("secret_form", dict(kind="secret_form"), "secure form"),
    ("human_task", dict(kind="human_task"), "offline task"),
    ("gate_origin", dict(origin="gate"), "permission"),
    ("gate_bridge", dict(bridge="gate_grant"), "permission"),
    ("send_evidence", dict(evidence={"send": {"text": "hi"}}), "send"),
    ("send_label", dict(labels=("Send this reply", "Hold it")), "send"),
    ("send_kind", dict(kind="reply_to_send"), "send"),
    ("completion", dict(kind="completion"), "accept"),
])
def test_decide_card_class_is_403(api, core, cls, add, needle):
    cid = core.add(**add)
    if core.rows[cid]["kind"] == "menu":
        b = _decide_body(cid, option_n=1, option_label=json.loads(core.rows[cid]["menu"])["options"][0]["label"])
    else:
        b = _decide_body(cid, option_n=None, option_label=None, answer="approve")
    code, body = _decide(api, core, b)
    assert code == 403 and needle in body["error"] and core.answers == []


def test_decide_money_and_deletion_cards_are_allowed(api, core):
    cid = core.add(summary="Decide by: today · If no answer: nothing · Cost of waiting: the refund of 900 waits",
                   labels=("Refund and delete the account", "Hold it"))
    code, _ = _decide(api, core, _decide_body(cid))
    assert code == 200


def test_decide_self_decide_is_403(api, core):
    cid = core.add(from_agent="friday")
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 403 and core.answers == []


def test_decide_reopened_card_is_403(api, core):
    cid = core.add()
    assert _decide(api, core, _decide_body(cid))[0] == 200
    core.rows[cid].update(status="pending", answer=None, option_n=None, answer_surface=None)   # the owner reopened it
    code, body = _decide(api, core, _decide_body(cid, ref="utt-d9", shaw_quote="Ship it after all",
                                                 option_n=1, option_label="Ship it"))
    assert code == 403 and len(core.answers) == 1


def test_decide_reopened_marker_is_403(api, core):
    cid = core.add(reopened_at=_iso(-10))
    code, _ = _decide(api, core, _decide_body(cid))
    assert code == 403 and core.answers == []


def test_decide_option_label_mismatch_is_409(api, core):
    cid = core.add()
    code, body = _decide(api, core, _decide_body(cid, option_label="Ship it"))
    assert code == 409 and core.answers == []
    code, _ = _decide(api, core, _decide_body(cid, option_label=None))
    assert code == 400 and core.answers == []


@pytest.mark.parametrize("n", [0, 4, 9, -1])
def test_decide_option_n_outside_stored_options_is_400(api, core, n):
    cid = core.add()          # Ship it, Hold it, write-in
    code, _ = _decide(api, core, _decide_body(cid, option_n=n, option_label="Hold it"))
    assert code == 400 and core.answers == []


def test_decide_option_n_write_in_needs_text(api, core):
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid, option_n=3, option_label=WRITE_IN))
    assert code == 400 and core.answers == []


@pytest.mark.parametrize("over", [{"answer": "approve"}, {"text": "x"}, {"option_n": None, "option_label": None},
                                  {"option_n": "2"}, {"option_n": True}, {"answer": "maybe", "option_n": None}])
def test_decide_exactly_one_choice_is_400(api, core, over):
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid, **over))
    assert code == 400 and core.answers == []


def test_decide_menu_answer_mismatch_is_400(api, core):
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid, option_n=None, option_label=None, answer="approve"))
    assert code == 400
    cid = core.add(kind=None)
    code, _ = _decide(api, core, _decide_body(cid, ref="utt-k2"))
    assert code == 400 and core.answers == []


@pytest.mark.parametrize("field", ["ref", "utterance_id", "card_id"])
def test_decide_newline_injection_and_required_ids_400(api, core, field):
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid, **{field: "a\nb"}))
    assert code == 400
    b = _decide_body(cid)
    b.pop(field)
    code, _ = _decide(api, core, b)
    assert code == 400 and core.answers == []


def test_decide_quote_reuse_on_second_card_is_409(api, core):
    c1, c2 = core.add(), core.add()
    assert _decide(api, core, _decide_body(c1))[0] == 200
    code, body = _decide(api, core, _decide_body(c2, ref="utt-d2"))
    assert code == 409 and len(core.answers) == 1
    code, _ = _decide(api, core, _decide_body(c2, ref="utt-d3", shaw_quote="hold IT,   not this week"))
    assert code == 409 and len(core.answers) == 1          # case/space-normalised


def test_quote_reuse_across_decide_and_obligation_is_409(api, core):
    cid = core.add()
    row = _friday_row(api, core)
    assert _decide(api, core, _decide_body(cid, shaw_quote="Drop it and hold the card"))[0] == 200
    code, _ = _obl(api, core, _obl_body(row, shaw_quote="Drop it and hold the card", ref="utt-o9"))
    assert code == 409 and ledger.get(row)["status"] != "dropped"
    row2 = _friday_row(api, core, ref="msg_r2", what="book the caterer tasting")
    assert _obl(api, core, _obl_body(row2, shaw_quote="Only this one", ref="utt-o10"))[0] == 200
    cid2 = core.add()
    code, _ = _decide(api, core, _decide_body(cid2, shaw_quote="Only this one", ref="utt-d10"))
    assert code == 409 and len(core.answers) == 1


def test_decide_same_ref_twice_no_second_core_call(api, core):
    cid = core.add()
    b = _decide_body(cid)                   # a retry resends the same request, said_at included
    c1, b1 = _decide(api, core, b)
    gets = len(core.gets)
    c2, b2 = _decide(api, core, dict(b))
    assert c1 == c2 == 200 and b1 == b2 and len(core.answers) == 1 and len(core.gets) == gets


def test_decide_same_ref_survives_restart(api, core, tmp_path):
    cid = core.add()
    b = _decide_body(cid)
    assert _decide(api, core, b)[0] == 200
    p = tmp_path / "peer-state" / "decide-refs.json"
    assert p.exists() and stat.S_IMODE(p.stat().st_mode) == 0o600
    fresh = FakeCore()                                  # nothing in memory survives; the card is gone too
    code, body = api.decide("friday", b, card_getter=fresh.get, card_answerer=fresh.answer, core_probe=fresh.probe)
    assert code == 200 and body["card_id"] == cid and fresh.answers == []


def test_decide_same_ref_different_card_is_409(api, core):
    c1, c2 = core.add(), core.add()
    assert _decide(api, core, _decide_body(c1))[0] == 200
    code, body = _decide(api, core, _decide_body(c2, shaw_quote="Hold that other one"))
    assert code == 409 and len(core.answers) == 1 and body.get("card_id") != c1


def test_decide_same_ref_different_request_is_409(api, core):
    cid = core.add()
    b = _decide_body(cid)
    assert _decide(api, core, b)[0] == 200
    code, body = _decide(api, core, dict(b, option_n=1, option_label="Ship it"))
    assert code == 409 and "answered_as" not in body and len(core.answers) == 1


def test_decide_tap_race_one_wins_409(api, core):
    cid = core.add()
    core.tap_first = True
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 409 and "answered_as" not in body
    assert core.rows[cid]["answer_surface"] == "watch"     # the tap stands


def test_decide_core_refusal_is_403_and_ref_can_retry(api, core):
    cid = core.add()
    core.refuse = True
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 403 and core.rows[cid]["status"] == "pending"
    core.refuse = False
    code, body = _decide(api, core, _decide_body(cid))     # the same ref was not stored as the first result
    assert code == 200 and len(core.answers) == 2
    cid2 = core.add()
    core.refuse = True
    b = _decide_body(cid2, ref="utt-r2", shaw_quote="Hold the second")
    assert _decide(api, core, b)[0] == 403
    core.refuse = False
    code, body = _decide(api, core, b)                     # the identical request retries too
    assert code == 200 and len(core.answers) == 4


def test_decide_core_refusal_ok_but_still_pending_is_403(api, core):
    cid = core.add()
    core.ok_but_pending = True
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 403 and "answered_as" not in body


def test_decide_core_failure_is_never_200(api, core):
    cid = core.add()
    core.fail_after_apply = True
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 502 and code != 200 and "failure" in body["error"]


def test_decide_core_receipt_without_quote_is_502(api, core):
    cid = core.add()
    core.store_quote = False
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 502 and "read back" in body["error"]


def test_decide_core_not_ready_is_503(api, core):
    cid = core.add()
    core.probe_ok = False
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 503 and body == {"error": "voice answers not available yet"} and core.answers == []


def test_decide_audit_has_hash_never_quote_or_summary(api, core, tmp_path):
    cid = core.add(summary=f"Decide by: today · If no answer: wait\n\n{SENTINEL}")
    b = _decide_body(cid, shaw_quote="Hold it, not this week, QUOTE-MARK-55")
    assert _decide(api, core, b)[0] == 200
    raw = (tmp_path / "audit.log").read_text()
    assert "QUOTE-MARK-55" not in raw and SENTINEL not in raw and "not this week" not in raw
    last = _audit_lines(tmp_path)[-1]
    q = b["shaw_quote"]
    assert last["fn"] == "decide" and last["ids"] == [cid] and last["status"] == 200
    assert last["quote_sha256"] == hashlib.sha256(q.encode()).hexdigest()
    assert last["verify_sha256"] == hashlib.sha256(f"{cid}|option:2|{b['said_at']}|{q}".encode()).hexdigest()
    assert last["choice"] == "option:2" and last["said_at"] == b["said_at"]
    assert last["utterance_id"] == "sess-1/utt-7" and last["relayed_by"] == "friday"


def test_decide_non_decider_is_403(api, core, tmp_path):
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid), principal="narrowbot")
    assert code == 403 and core.answers == [] and core.gets == []
    code, _ = _decide(api, core, _decide_body(cid), principal="stranger")
    assert code == 403 and core.answers == []


def test_decide_decider_check_before_rate_counter(api, core, tmp_path):
    _prefill(tmp_path, "narrowbot", "decide", 100)
    cid = core.add()
    code, _ = _decide(api, core, _decide_body(cid), principal="narrowbot")
    assert code == 403


def test_decide_rate_cap_hourly_and_daily(api, core, tmp_path):
    cid = core.add()
    _prefill(tmp_path, "friday", "decide", api.DECIDES_PER_HOUR)
    code, _ = _decide(api, core, _decide_body(cid))
    assert code == 429 and core.gets == []
    (tmp_path / "audit.log").unlink()
    _prefill(tmp_path, "friday", "decide", api.DECIDES_PER_DAY, ts_delta=-7200)
    code, _ = _decide(api, core, _decide_body(cid))
    assert code == 429 and core.answers == []
    assert api.DECIDES_PER_HOUR == 20 and api.DECIDES_PER_DAY == 60


def test_decide_order_input_before_quote_before_404(api, core):
    code, _ = _decide(api, core, _decide_body("apr_nosuch1", ref="a\nb", shaw_quote=""))
    assert code == 400
    code, _ = _decide(api, core, _decide_body("apr_nosuch1", shaw_quote=""))
    assert code == 422


# ---------------------------------------------------------------- live helpers (subprocess faked, never run)

class _Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def test_live_answer_argv(monkeypatch):
    from accountability import peer_api
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env")
        return _Proc(0, json.dumps({"ok": True}))
    monkeypatch.setattr(peer_api.subprocess, "run", run)
    monkeypatch.setenv("TMUX_PANE", "%9")
    ok = peer_api._answer_live("apr_x1", answer="option", option_n="2", answer_text=None, surface="friday_voice",
                               answered_by="operator", quote="Hold it")
    a = seen["argv"]
    assert ok is True and a[2] == "answer"
    for flag, val in (("--id", "apr_x1"), ("--answer", "option"), ("--option-n", "2"),
                      ("--surface", "friday_voice"), ("--answered-by", "operator")):
        assert a[a.index(flag) + 1] == val
    assert "--quote=Hold it" in a                       # free text as --flag=value: a leading '-' stays text
    assert not any(x.startswith("--answer-text") for x in a) and "TMUX_PANE" not in seen["env"]
    monkeypatch.setattr(peer_api.subprocess, "run", lambda argv, **kw: _Proc(1, "{}"))
    assert peer_api._answer_live("apr_x1", answer="approve", surface="friday_voice", answered_by="operator",
                                 quote="q") is False


def test_live_get_is_positional_and_probe_needs_both(monkeypatch):
    from accountability import peer_api
    seen = []
    monkeypatch.setattr(peer_api.subprocess, "run",
                        lambda argv, **kw: seen.append(argv) or _Proc(0, json.dumps({"id": "apr_x1", "status": "pending"})))
    assert peer_api._get_card_live("apr_x1")["id"] == "apr_x1"
    assert seen[-1][2:] == ["get", "apr_x1"]
    monkeypatch.setattr(peer_api.subprocess, "run",
                        lambda argv, **kw: _Proc(1, json.dumps({"error": "not found", "id": "apr_x1"})))
    assert peer_api._get_card_live("apr_x1") is None
    for text, want in (("--quote QUOTE  surface: web|friday_voice", True), ("--surface web|phone", False),
                       ("--quote only", False), ("friday_voice only", False)):
        monkeypatch.setattr(peer_api.subprocess, "run", lambda argv, t=text, **kw: _Proc(0, t))
        assert peer_api._core_ready_live() is want


def test_live_seat_check_reads_the_registry(tmp_path):
    from accountability import peer_api
    p = tmp_path / "registry.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER, tmux_session TEXT,"
                " status TEXT)")
    con.execute("INSERT INTO canonical VALUES ('pm-alpha', 1, 'pm-alpha', 'online')")
    con.commit(); con.close()
    assert peer_api._seat_in_fleet_live("pm-alpha") is True
    assert peer_api._seat_in_fleet_live("pm-nobody") is False


# ============================================================================ obligation_action()

def _friday_row(api, core, ref="msg_r1", what="book the venue walk-through"):
    code, body = api.commission("friday", {
        "person": "Ann Lee", "what": what, "direction": "promised", "kind": "work", "owner_seat": "gm",
        "decide_by": "Tue", "default": "nothing happens", "ref": ref}, card_filer=core.file, card_closer=core.close)
    assert code == 201, body
    return body["id"]


def _intake_row(what="send the pitch deck"):
    return ledger.record(person="Dana Reyes", what=what, direction="promised", source="message",
                         source_ref=f"message:whatsapp:{what[:4]}", excerpt="I'll send it",
                         offer="want an agent to draft the deck?", owning_agent="pm-dana")["id"]


def _obl_body(oid, **over):
    b = {"id": oid, "action": "dropped", "shaw_quote": "Drop the venue one", "said_at": _iso(-5), "ref": "utt-o1",
         "utterance_id": "sess-1/utt-9"}
    b.update(over)
    return b


FLEET = {"pm-alpha", "gm"}


def _obl(api, core, body, principal="friday", seats=FLEET):
    return api.obligation_action(principal, body, card_getter=core.get, card_closer=core.close,
                                 seat_checker=lambda s: s in seats)


@pytest.mark.parametrize("action,fn", [("done", "mark_done"), ("dropped", "mark_dropped")])
def test_obligation_done_and_dropped_through_ledger(api, core, monkeypatch, action, fn):
    oid = _intake_row()
    calls = []
    orig = getattr(ledger, fn)
    monkeypatch.setattr(ledger, fn, lambda o, *a, **k: calls.append(o) or orig(o, *a, **k))
    code, body = _obl(api, core, _obl_body(oid, action=action))
    assert code == 200 and body["id"] == oid and body["status"] == action
    assert calls == [oid] and ledger.get(oid)["status"] == action


def test_obligation_set_by_when_through_update_due(api, core, monkeypatch):
    oid = _intake_row()
    calls = []
    orig = ledger.update_due
    monkeypatch.setattr(ledger, "update_due", lambda o, v, **k: calls.append((o, v, k)) or orig(o, v, **k))
    code, body = _obl(api, core, _obl_body(oid, action="set_by_when", value="2027-01-15",
                                           shaw_quote="Push it to the fifteenth"))
    assert code == 200 and calls == [(oid, "2027-01-15", {"evidence": "by voice via friday"})]
    assert ledger.get(oid)["by_when"] == "2027-01-15"
    con = ledger.connect()
    assert "fifteenth" not in json.dumps([dict(r) for r in con.execute("SELECT * FROM evidence")])
    con.close()


def test_obligation_reassign_sets_owning_agent(api, core):
    oid = _intake_row()
    code, body = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 200 and ledger.get(oid)["owning_agent"] == "pm-alpha"


def test_obligation_reassign_to_non_fleet_seat_is_400(api, core):
    oid = _intake_row()
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-nobody"))
    assert code == 400 and ledger.get(oid)["owning_agent"] == "pm-dana"
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="Not A Seat"))
    assert code == 400


def test_obligation_reassign_with_pending_offer_card_is_409(api, core):
    oid = _intake_row()
    cid = core.add(from_agent="intake-dev")
    ledger.mark_offered(oid, cid)
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 409 and ledger.get(oid)["owning_agent"] == "pm-dana"
    core.rows[cid]["status"] = "answered"
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha", ref="utt-o2",
                                        shaw_quote="Give it to alpha"))
    assert code == 200 and ledger.get(oid)["owning_agent"] == "pm-alpha"


def test_obligation_reassign_is_conditional(api, core, monkeypatch):
    oid = _intake_row()
    real_get = ledger.get

    def racing_get(o, *a, **k):     # the row is finished between our read and the write
        r = real_get(o, *a, **k)
        ledger._set(o, None, status="done")
        return r
    monkeypatch.setattr(ledger, "get", racing_get)
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    monkeypatch.setattr(ledger, "get", real_get)
    assert code == 409 and ledger.get(oid)["owning_agent"] == "pm-dana"


def test_obligation_intake_row_done_closes_only_friday_card(api, core):
    # An intake row that friday's commission carded (friday's evidence on the row AND friday's card): closed.
    oid = _intake_row()
    code, body = api.commission("friday", {
        "person": "Dana Reyes", "what": "send the pitch deck", "direction": "promised", "kind": "work",
        "owner_seat": "pm-dana", "decide_by": "Tue", "default": "nothing happens", "ref": "msg_att"},
        card_filer=core.file, card_closer=core.close)
    row = ledger.get(oid)
    if not row.get("card_id"):            # the attach did not card it (already offered): card it as friday
        cid = core.add(from_agent="friday")
        ledger._set(oid, None, status="offered", card_id=cid)
    mine = ledger.get(oid)["card_id"]
    code, body = _obl(api, core, _obl_body(oid, action="done", shaw_quote="That one is done"))
    assert code == 200 and body.get("card_closed") is True and core.rows[mine]["status"] == "retired"
    # A row someone else carded: done, but its card is left for its author, and the response says so.
    oid2 = _intake_row(what="review the venue contract")
    other = core.add(from_agent="intake-dev")
    ledger.mark_offered(oid2, other)
    code, body = _obl(api, core, _obl_body(oid2, action="done", ref="utt-o2", shaw_quote="Contract is done"))
    assert code == 200 and ledger.get(oid2)["status"] == "done"
    assert core.rows[other]["status"] == "pending" and (other, "friday") not in core.closed
    assert "author" in body.get("note", "") and not body.get("card_closed")


def test_obligation_forged_author_alone_does_not_close(api, core):
    oid = _intake_row()
    forged = core.add(from_agent="friday")     # friday's name on the card, no friday evidence on the row
    ledger.mark_offered(oid, forged)
    code, body = _obl(api, core, _obl_body(oid, action="done"))
    assert code == 200 and core.rows[forged]["status"] == "pending" and core.closed == []


def test_obligation_final_rows_are_409(api, core):
    for i, final in enumerate(("done", "dropped")):
        oid = _intake_row(what=f"final row number {i}")
        ledger._set(oid, None, status=final)
        for j, action in enumerate(("done", "dropped", "set_by_when", "reassign")):
            value = {"set_by_when": "2027-02-01", "reassign": "pm-alpha"}.get(action)
            code, _ = _obl(api, core, _obl_body(oid, action=action, value=value, ref=f"utt-f{i}{j}",
                                                shaw_quote=f"final {i} {j}"))
            assert code == 409 and ledger.get(oid)["status"] == final


@pytest.mark.parametrize("quote", [None, "", "  ", "x" * 501])
def test_obligation_no_quote_is_422(api, core, monkeypatch, quote):
    oid = _intake_row()
    b = _obl_body(oid)
    if quote is None:
        b.pop("shaw_quote")
    else:
        b["shaw_quote"] = quote
    code, _ = _obl(api, core, b)
    assert code == 422 and ledger.get(oid)["status"] != "dropped"


def test_obligation_said_at_window_is_422(api, core):
    oid = _intake_row()
    for i, s in enumerate((_iso(120), _iso(-601), "soon", "2026-12-20T10:00:00", None)):
        code, _ = _obl(api, core, _obl_body(oid, said_at=s, ref=f"utt-w{i}", shaw_quote=f"drop {i}"))
        assert code == 422
    assert ledger.get(oid)["status"] != "dropped"


@pytest.mark.parametrize("over", [{"action": "set_by_when", "value": "next week"},
                                  {"action": "set_by_when", "value": "2027-02-30"},
                                  {"action": "set_by_when"},
                                  {"action": "reassign", "value": "Bad Seat!"},
                                  {"action": "reassign"},
                                  {"action": "done", "value": "pm-alpha"},
                                  {"action": "handed"}, {"id": "obl_nothex"}, {"ref": "a\nb"}, {"ref": ""},
                                  {"utterance_id": ""}])
def test_obligation_bad_seat_date_and_input_is_400(api, core, over):
    oid = _intake_row()
    code, _ = _obl(api, core, _obl_body(oid, **over))
    assert code == 400 and ledger.get(oid)["status"] == "open" and ledger.get(oid)["owning_agent"] == "pm-dana"


def test_obligation_unknown_is_404(api, core):
    code, _ = _obl(api, core, _obl_body("obl_000000000000"))
    assert code == 404


def test_obligation_same_ref_no_second_ledger_call(api, core, monkeypatch):
    oid = _intake_row()
    b = _obl_body(oid, action="set_by_when", value="2027-03-01")
    c1, b1 = _obl(api, core, b)
    calls = []
    monkeypatch.setattr(ledger, "update_due", lambda *a, **k: calls.append(a))
    c2, b2 = _obl(api, core, b)
    assert c1 == c2 == 200 and b1 == b2 and calls == []
    oid2 = _intake_row(what="another row entirely")
    c3, b3 = _obl(api, core, dict(b, id=oid2, shaw_quote="another quote"))
    assert c3 == 409 and calls == [] and b3.get("id") != oid


def test_obligation_non_decider_is_403(api, core):
    oid = _intake_row()
    code, _ = _obl(api, core, _obl_body(oid), principal="narrowbot")
    assert code == 403 and ledger.get(oid)["status"] == "open"


def test_obligation_rate_cap_is_its_own_50(api, core, tmp_path):
    oid = _intake_row()
    _prefill(tmp_path, "friday", "set_status", api.SET_STATUS_PER_DAY - 1)   # not shared with set_status
    assert _obl(api, core, _obl_body(oid, action="set_by_when", value="2027-04-01"))[0] == 200
    _prefill(tmp_path, "friday", "obligation_action", api.OBLIGATION_ACTIONS_PER_DAY)
    code, _ = _obl(api, core, _obl_body(oid, ref="utt-o5", shaw_quote="drop it now"))
    assert code == 429 and ledger.get(oid)["status"] != "dropped"
    assert api.OBLIGATION_ACTIONS_PER_DAY == 50


def test_obligation_audit_hashes_quote(api, core, tmp_path):
    oid = _intake_row()
    b = _obl_body(oid, shaw_quote="Drop the venue one QUOTE-MARK-66")
    assert _obl(api, core, b)[0] == 200
    raw = (tmp_path / "audit.log").read_text()
    assert "QUOTE-MARK-66" not in raw
    last = _audit_lines(tmp_path)[-1]
    assert last["fn"] == "obligation_action" and last["ids"] == [oid]
    assert last["quote_sha256"] == hashlib.sha256(b["shaw_quote"].encode()).hexdigest()
    assert last["relayed_by"] == "friday" and last["utterance_id"] == "sess-1/utt-9"


# ============================================================================ pending_cards (full + narrow)

def _feed():
    return [{"id": "apr_m1", "from_agent": "pm-other", "status": "pending", "created_at": "2026-12-19T10:00:00Z",
             "question": "Which one?", "kind": "menu", "summary": f"Decide by: today · If no answer: wait\n\n{SENTINEL}",
             "options": ["Ship it", "Hold it", WRITE_IN], "risk_level": "low", "evidence": SENTINEL,
             "menu": {"question": "Which one?", "options": [{"n": "1", "label": "Ship it", "input_kind": "direct"},
                                                            {"n": "2", "label": "Hold it", "input_kind": "direct"},
                                                            {"n": "3", "label": WRITE_IN, "input_kind": "free_text"}]}},
            {"id": "apr_p1", "from_agent": "friday", "status": "pending", "created_at": "2026-12-19T11:00:00Z",
             "question": "Go?", "kind": None, "summary": "Decide by: today · If no answer: wait",
             "options": ["approve", "deny", "hold"], "menu": None}]


def test_pending_cards_full_adds_kind_and_option_labels(api):
    code, body = api.pending_cards("friday", cards_reader=_feed)
    assert code == 200
    by = {c["id"]: c for c in body["cards"]}
    assert by["apr_m1"]["kind"] == "menu" and by["apr_m1"]["options"] == ["Ship it", "Hold it", WRITE_IN]
    assert by["apr_p1"]["kind"] is None and by["apr_p1"]["options"] == ["approve", "deny", "hold"]
    allowed = {"id", "from_agent", "question", "created_at", "decide_by", "default", "obligation_id", "summary",
               "truncated", "kind", "options"}
    assert all(set(c) <= allowed for c in body["cards"])
    assert "risk_level" not in json.dumps(body) and "evidence" not in json.dumps(body["cards"])


def test_pending_cards_narrow_unchanged(api, monkeypatch):
    from types import MappingProxyType
    monkeypatch.setattr(api, "READ_PROFILE", MappingProxyType({}))
    code, body = api.pending_cards("friday", cards_reader=_feed)
    assert [c["id"] for c in body["cards"]] == ["apr_p1"]
    assert "kind" not in body["cards"][0] and "options" not in body["cards"][0]


# ============================================================================ review round (6bd40501) + intake-dev

def _menu_set(core, cid, **menu_extra):
    r = core.rows[cid]
    m = json.loads(r["menu"])
    m.update(menu_extra)
    r["menu"] = json.dumps(m)


@pytest.mark.parametrize("variant", ["headless_full", "headless_origin_only", "bridge_permission_only",
                                     "perm_shaped_only"])
def test_decide_permission_cards_are_403(api, core, variant):
    """headless_cards.py (origin headless, bridge {kind: headless, permission: true}, perm_shaped) and a pane
    'Do you want to proceed?' menu (perm_shaped, no bridge): each marker alone is enough."""
    if variant == "perm_shaped_only":
        cid = core.add(from_agent="pm-alpha", labels=("Yes", "Yes, and don't ask again", "No"), write_in=False)
        _menu_set(core, cid, perm_shaped=True)
        b = _decide_body(cid, option_n=2, option_label="Yes, and don't ask again", shaw_quote="Yes and don't ask")
    else:
        cid = core.add(from_agent="pm-alpha", labels=("Allow", "Deny"), write_in=False,
                       origin="headless" if variant.startswith("headless") else None)
        if variant == "headless_full":
            _menu_set(core, cid, perm_shaped=True, bridge={"kind": "headless", "permission": True})
        elif variant == "bridge_permission_only":
            _menu_set(core, cid, bridge={"kind": "attention", "permission": True})
        b = _decide_body(cid, option_n=1, option_label="Allow", shaw_quote="Allow it")
    code, body = _decide(api, core, b)
    assert code == 403 and "permission" in body["error"] and core.answers == []


def test_card_withdrawn_card_is_never_resurrected(api, core):
    """approval_schema.create hands back a RECENT same-op_key card whatever its status: a card we withdrew is
    never reported filed (201) on the retry; the caller is told to use a new ref."""
    flaky = {"n": 0}

    def get(cid):
        flaky["n"] += 1
        if flaky["n"] == 1:
            raise RuntimeError("transient read failure")
        return core.get(cid)
    c1, _ = api.card("friday", _card_body(), card_filer=core.file, card_getter=get, card_closer=core.close)
    cid = list(core.rows)[0]
    assert c1 == 502 and core.rows[cid]["status"] == "retired"
    c2, b2 = api.card("friday", _card_body(), card_filer=core.file, card_getter=get, card_closer=core.close)
    assert c2 == 502 and "new ref" in b2["error"] and len(core.rows) == 1


def test_card_someone_elses_card_is_never_reported_filed(api, core):
    def getter(cid):
        r = core.get(cid)
        r["from_agent"] = "pm-other"
        return r
    code, body = api.card("friday", _card_body(), card_filer=core.file, card_getter=getter, card_closer=core.close)
    assert code == 502 and "new ref" in body["error"] and core.closed == []


@pytest.mark.parametrize("variant", ["Hold it, not this week\u200b", "hold it -- NOT this week!",
                                     "\uff28old it, not this week", "Hold\u00a0it not this week",
                                     "Hold it, not\u2060 this week."])
def test_decide_quote_normalised_for_one_quote_rule(api, core, variant):
    a, b = core.add(), core.add()
    assert _decide(api, core, _decide_body(a, shaw_quote="Hold it, not this week", ref="r1"))[0] == 200
    code, body = _decide(api, core, _decide_body(b, shaw_quote=variant, ref="r2"))
    assert code == 409 and len(core.answers) == 1, (code, body)


def test_decide_free_text_check_uses_the_same_normaliser(api, core):
    cid = core.add()
    b = _decide_body(cid, option_n=None, option_label=None, text="the blue\u200b one",
                     shaw_quote="Tell them: the BLUE one!")
    assert _decide(api, core, b)[0] == 200


def test_decide_state_save_failure_after_answer_is_200_not_500(api, core, monkeypatch, tmp_path):
    cid = core.add()

    def boom(name, data):
        raise OSError("disk full")
    monkeypatch.setattr(api, "_save", boom)
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 200 and body["state_saved"] is False and body["card_id"] == cid
    last = _audit_lines(tmp_path)[-1]
    assert last["fn"] == "decide" and last["status"] == 200 and last["state_saved"] is False


def test_obligation_and_card_state_save_failure_is_not_500(api, core, monkeypatch, tmp_path):
    oid = _intake_row()

    def boom(name, data):
        raise OSError("disk full")
    monkeypatch.setattr(api, "_save", boom)
    code, body = _obl(api, core, _obl_body(oid))
    assert code == 200 and body["state_saved"] is False and ledger.get(oid)["status"] == "dropped"
    assert _audit_lines(tmp_path)[-1]["state_saved"] is False
    code, body = _file(api, core, _card_body())
    assert code == 201 and body["state_saved"] is False
    assert _audit_lines(tmp_path)[-1]["state_saved"] is False


def _race(api, core, bodies):
    import threading
    orig = core.answer

    def slow(card_id, **kw):
        time.sleep(0.3)               # both calls are inside the module at once
        return orig(card_id, **kw)
    results = []

    def run(b):
        results.append(api.decide("friday", b, card_getter=core.get, card_answerer=slow, core_probe=core.probe))
    ts = [threading.Thread(target=run, args=(b,)) for b in bodies]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return sorted(r[0] for r in results)


def test_decide_concurrent_same_quote_two_cards_one_wins(api, core):
    c1, c2 = core.add(), core.add()
    codes = _race(api, core, [_decide_body(c1, ref="utt-t1"), _decide_body(c2, ref="utt-t2")])
    assert codes == [200, 409] and len(core.answers) == 1


def test_decide_concurrent_same_ref_one_core_call(api, core):
    cid = core.add()
    b = _decide_body(cid)
    codes = _race(api, core, [b, dict(b)])
    assert codes == [200, 200] and len(core.answers) == 1


@pytest.mark.parametrize("field,value", [("card_id", "apr_f0001\n")])
def test_decide_trailing_newline_ids_are_400(api, core, field, value):
    core.add()
    code, _ = _decide(api, core, _decide_body("apr_f0001", **{field: value}))
    assert code == 400 and core.gets == [] and core.answers == []


def test_obligation_and_card_trailing_newline_ids_are_400(api, core):
    oid = _intake_row()
    code, _ = _obl(api, core, _obl_body(oid + "\n"))
    assert code == 400
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha\n"))
    assert code == 400 and ledger.get(oid)["owning_agent"] == "pm-dana"
    code, _ = _file(api, core, _card_body(obligation_id=oid + "\n"))
    assert code == 400 and core.filed == []


def test_decide_reads_the_core_quote_field_with_fallback(api, core):
    cid = core.add()
    assert _decide(api, core, _decide_body(cid))[0] == 200
    assert core.rows[cid]["quote"] == "Hold it, not this week" and "answer_quote" not in core.rows[cid]
    cid2 = core.add()
    orig = core.answer

    def old_name(card_id, **kw):
        ok = orig(card_id, **kw)
        core.rows[card_id]["answer_quote"] = core.rows[card_id].pop("quote")
        return ok
    code, _ = api.decide("friday", _decide_body(cid2, ref="utt-q2", shaw_quote="Ship the other"),
                         card_getter=core.get, card_answerer=old_name, core_probe=core.probe)
    assert code == 200


def test_decide_quote_readback_matches_the_cores_one_line_form(api, core):
    """#974 stores the quote as ONE line: whitespace runs become one space and a double quote a single one. A quote
    Shaw said with a double quote or a double space still reads back as his: 200, not a false 502."""
    orig = core.answer

    def core_974(card_id, **kw):
        ok = orig(card_id, **kw)
        q = core.rows[card_id].pop("quote")
        core.rows[card_id]["answer_quote"] = " ".join(q.split()).replace('"', "'")
        return ok
    for i, said in enumerate(('Go with "the short one"', "Hold it,  not this week")):
        cid = core.add()
        code, body = api.decide("friday", _decide_body(cid, ref=f"utt-974-{i}", shaw_quote=said),
                                card_getter=core.get, card_answerer=core_974, core_probe=core.probe)
        assert code == 200, body
    cid = core.add()

    def core_other(card_id, **kw):
        ok = orig(card_id, **kw)
        core.rows[card_id]["quote"] = "something else entirely"
        return ok
    code, body = api.decide("friday", _decide_body(cid, ref="utt-974-x", shaw_quote="Ship the other"),
                            card_getter=core.get, card_answerer=core_other, core_probe=core.probe)
    assert code == 502 and "did not read back" in body["error"]


def test_decide_reopened_from_surface_is_403(api, core):
    cid = core.add(reopened_from_surface="friday_voice")
    code, body = _decide(api, core, _decide_body(cid))
    assert code == 403 and "reopened" in body["error"] and core.answers == []


# ---------------------------------------------------------------- intake-dev A-D

def test_obligation_reassign_handed_is_409(api, core):
    oid = _intake_row()
    ledger.mark_handed(oid)
    code, body = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 409 and body["error"] == "already handed; reassign by tap or ask gm"
    assert ledger.get(oid)["owning_agent"] == "pm-dana"


@pytest.mark.parametrize("status", ["delivered", "reply_offered"])
def test_obligation_reassign_finished_work_is_409(api, core, status):
    oid = _intake_row()
    ledger._set(oid, None, status=status)
    code, body = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 409 and "never re-pointed" in body["error"] and ledger.get(oid)["owning_agent"] == "pm-dana"


@pytest.mark.parametrize("status", ["open", "offered", "declined"])
def test_obligation_reassign_allowed_statuses(api, core, status):
    oid = _intake_row()
    ledger._set(oid, None, status=status)
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 200 and ledger.get(oid)["owning_agent"] == "pm-alpha"


@pytest.mark.parametrize("seat", ["gm", "gm-gen4", "intake-dev", "friday", "friday-bridge", "lineage-daemon",
                                  "orchestraos-builder", "approval-loop", "bg-beat", "questionnaire-loop"])
def test_obligation_reassign_to_infra_seat_is_400(api, core, seat):
    oid = _intake_row()
    code, body = _obl(api, core, _obl_body(oid, action="reassign", value=seat), seats={seat, "pm-alpha"} | FLEET)
    assert code == 400 and body["error"] == "not a working seat" and ledger.get(oid)["owning_agent"] == "pm-dana"


def _reply_offered_row(api, core, author):
    oid = _intake_row()
    offer = core.add(from_agent="intake-dev", status="answered")
    result = core.add(from_agent=author)
    ledger._set(oid, None, status="reply_offered", card_id=offer, result_card_id=result)
    return oid, result


def test_obligation_done_reply_offered_result_card_of_another_author_notes_it(api, core):
    oid, result = _reply_offered_row(api, core, "intake-dev")
    code, body = _obl(api, core, _obl_body(oid, action="done", shaw_quote="It is done"))
    assert code == 200 and ledger.get(oid)["status"] == "done"
    assert body["note"] == "the result card is still on your phone"
    assert core.rows[result]["status"] == "pending" and core.closed == []


def test_obligation_done_reply_offered_friday_result_card_is_closed(api, core):
    oid, result = _reply_offered_row(api, core, "friday")
    con = ledger.connect()                    # friday's own evidence on the row (its commission attached here)
    with con:
        con.execute("INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts, excerpt, added_at)"
                    " VALUES (?, 'friday', 'friday:own-ev', 'Dana Reyes', NULL, ?, '', ?)",
                    (oid, int(time.time()), int(time.time())))
    con.close()
    code, body = _obl(api, core, _obl_body(oid, action="dropped", shaw_quote="Drop that one"))
    assert code == 200 and body.get("result_card_closed") is True and core.rows[result]["status"] == "retired"
    assert "note" not in body


def test_obligation_set_by_when_refused_by_update_due_is_409(api, core, monkeypatch):
    oid = _intake_row()

    def refuse(o, v, **k):        # the row finished after our read: update_due refuses it
        ledger._set(o, None, status="done")
        return False
    monkeypatch.setattr(ledger, "update_due", refuse)
    code, body = _obl(api, core, _obl_body(oid, action="set_by_when", value="2027-05-01"))
    assert code == 409


def test_obligation_set_by_when_same_date_is_200_with_note(api, core):
    oid = _intake_row()
    ledger.update_due(oid, "2027-05-01")
    code, body = _obl(api, core, _obl_body(oid, action="set_by_when", value="2027-05-01"))
    assert code == 200 and body["note"] == "the date was already set"


def test_obligation_reassign_goes_through_ledger_reassign(api, core, monkeypatch):
    """The register owner's helper (#969), conditional on the card friday checked."""
    oid = _intake_row()
    cid = core.add(from_agent="intake-dev", status="answered")
    ledger.mark_offered(oid, cid)
    calls = []
    orig = ledger.reassign
    monkeypatch.setattr(ledger, "reassign", lambda o, s, **k: calls.append((o, s, k)) or orig(o, s, **k))
    code, _ = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 200 and calls == [(oid, "pm-alpha", {"expect_card": cid, "statuses": api.REASSIGN_STATUSES})]
    assert ledger.get(oid)["owning_agent"] == "pm-alpha"


def test_obligation_done_on_a_handed_row_says_who_was_on_it(api, core):
    oid = _intake_row()
    ledger._set(oid, None, status="handed", owning_agent="pm-dana")
    code, body = _obl(api, core, _obl_body(oid, action="done", shaw_quote="Call it finished"))
    assert code == 200 and ledger.get(oid)["status"] == "done"
    assert "pm-dana was already on it" in body["note"]


def test_a_row_handed_between_the_read_and_the_write_is_not_reassigned(api, core, monkeypatch):
    oid = _intake_row()
    orig = ledger.reassign
    def handed_meanwhile(o, s, **k):
        ledger.mark_handed(o)
        return orig(o, s, **k)
    monkeypatch.setattr(ledger, "reassign", handed_meanwhile)
    code, body = _obl(api, core, _obl_body(oid, action="reassign", value="pm-alpha"))
    assert code == 409 and ledger.get(oid)["owning_agent"] != "pm-alpha"
