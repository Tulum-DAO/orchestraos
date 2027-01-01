"""Post-call on the shared obligations register (DESIGN_postcall-register-switch.md, gm msg_88b42fe8).

With POSTCALL_CARDS=register a call writes one register row per new item (promised for Shaw's own,
owed for what a participant promised him) through the effect log; cards come only from the
register: one offer per row an agent can act on, one reminder per overdue row. Answers are applied
once. All data is synthetic."""
import os

import pytest

from accountability import ledger as acct
from postcall import effects, ledger, pipeline

from . import _calls

DECK = "I'll send you the pricing deck by Friday."
THEIRS = "I'll get you the signed contract tomorrow."
NOW = 1796200000    # 2026-12-02, mid-morning local: outside quiet hours


class World(effects.Recorder):
    """The test adapter plus answers on filed offer / reminder cards."""

    def __init__(self, register):
        super().__init__()
        self.register_path = register
        self.answers = {}

    def request_answer(self, external_id):
        return self.answers.get(external_id, ("pending", None))

    def send(self, effect):
        # approval.py retire takes only a pending card, which then reads as retired.
        if effect.kind == "retire" and self.request_answer(effect.payload["questionnaire"])[0] == "pending":
            self.answers[effect.payload["questionnaire"]] = ("retired", None)
        return super().send(effect)


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")


@pytest.fixture
def world(tmp_path):
    return World(str(tmp_path / "register" / "obligations.db"))


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


def _two_items(**mine):
    return [_calls.item(DECK, agent_takeable=True, agent_work="draft the pricing deck email", **mine),
            _calls.item(THEIRS, owner="participant", deliverable="signed contract", operation="send",
                        action_type="document_send", text="Dana sends the signed contract",
                        timeframe="tomorrow")]


def _process(led, world, items, monkeypatch, **kw):
    _calls.verified(monkeypatch)
    call, ex = _calls.call(items, **kw)
    return pipeline.process(call, ledger=led, extractor=ex, effects=world)


def _rows(world):
    return acct.open_obligations(path=world.register_path)


def test_a_call_records_register_rows_and_files_no_questionnaire(led, world, monkeypatch):
    res = _process(led, world, _two_items(), monkeypatch)
    assert res.status == "recorded"
    assert {e["kind"] for e in led.effects()} == {"obligation"} and world.sent == []
    rows = {r["direction"]: r for r in _rows(world)}
    assert set(rows) == {"promised", "owed"}
    assert rows["promised"]["person"] == "Dana Reyes"
    assert rows["promised"]["offer"].startswith("want ")
    assert "draft the pricing deck email" in rows["promised"]["offer"]
    assert rows["owed"]["offer"] is None
    ev = acct.evidence(rows["promised"]["id"], path=world.register_path)
    assert ev[0]["source"] == "postcall" and ev[0]["source_ref"].startswith("pocket:c1#src_")
    assert DECK in ev[0]["excerpt"]


def test_an_unverified_item_is_recorded_without_an_offer(led, world, monkeypatch):
    call, ex = _calls.call(_two_items()[:1])          # no verified roster: the item carries ⚠
    pipeline.process(call, ledger=led, extractor=ex, effects=world)
    (row,) = _rows(world)
    assert row["direction"] == "promised" and row["offer"] is None


def test_the_same_call_twice_adds_nothing(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    _process(led, world, _two_items(), monkeypatch)
    _process(led, world, _two_items(), monkeypatch, content_hash="h2")   # re-ingest, same items
    assert len(_rows(world)) == 2


def test_a_later_call_restating_it_attaches_evidence_to_the_same_row(led, world, monkeypatch):
    _process(led, world, _two_items()[:1], monkeypatch)
    _process(led, world, _two_items()[:1], monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    (row,) = _rows(world)
    assert [e["source_ref"].split("#")[0] for e in acct.evidence(row["id"], path=world.register_path)] == \
        ["pocket:c1", "pocket:c2"]
    assert [a["method"] for a in acct.attach_log(row["id"], path=world.register_path)] == ["explicit"]


def test_filing_sends_one_offer_per_row_and_marks_it_offered(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    pipeline.file_register(led, world, now=NOW)
    offers = [e for e in world.sent if e.kind == "offer"]
    assert len(offers) == 1
    promised = next(r for r in _rows(world) if r["direction"] == "promised")
    assert offers[0].effect_id == f"offer:{promised['id']}"
    assert offers[0].payload["options"] == ["Yes", "Not now"]
    assert offers[0].payload["question"].startswith("Dana Reyes: want ")
    assert promised["status"] == "offered" and promised["card_id"] == world.find(offers[0])


def test_an_offer_carries_each_recording_link_once(led, world, monkeypatch):
    """gm 2026-12-13: every post-call card carries its recording's link, in the body (title links are
    not clickable); a row restated on a second call links both recordings, each once."""
    _process(led, world, _two_items()[:1], monkeypatch)
    _process(led, world, _two_items()[:1], monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    pipeline.file_register(led, world, now=NOW)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    s = offer.payload["summary"]
    assert s.count("https://app.heypocket.com/app/recordings/c1") == 1
    assert s.count("https://app.heypocket.com/app/recordings/c2") == 1
    assert s.index("Open the recording") > s.index("What was said:")


def test_quiet_hours_hold_an_offer(led, world, monkeypatch):
    monkeypatch.setattr(ledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")   # 23:00 local
    world.throttled = True
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == []
    promised = next(r for r in _rows(world) if r["direction"] == "promised")
    assert promised["status"] == "open"


def _offered(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    return offer, world.find(offer)


def test_yes_hands_the_work_to_the_seat_once(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    pipeline.apply_register_answers(led, world)
    dispatches = [e for e in world.sent if e.kind == "dispatch"]
    assert len(dispatches) == 1
    oid = offer.payload["obligation"]
    assert dispatches[0].payload["obligation"] == oid
    assert dispatches[0].payload["agent_work"] == "draft the pricing deck email"
    assert acct.get(oid, path=world.register_path)["status"] == "handed"
    assert [e.payload["request"] for e in world.sent if e.kind == "rack"] == [apr]


def test_not_now_declines_and_never_re_cards(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=NOW)
    assert acct.get(offer.payload["obligation"], path=world.register_path)["status"] == "declined"
    assert [e.kind for e in world.sent].count("offer") == 1
    assert [e for e in world.sent if e.kind == "dispatch"] == []


def test_a_write_in_answer_changes_nothing(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 3)
    pipeline.apply_register_answers(led, world)
    assert acct.get(offer.payload["obligation"], path=world.register_path)["status"] == "offered"
    assert [e for e in world.sent if e.kind in ("dispatch", "rack")] == []


def planted_reminder(led, world, oid, *, mark=True, at=NOW + 30 * 86400):
    """An owed row's reminder card filed before gm msg_d65b9593 (no reminder card since): confirmed in the
    ledger, and (mark) the row offered on it as the sweep left it."""
    eff = effects.Effect(f"remind:{oid}", "remind", {"obligation": oid, "question": "still open: x",
                                                      "summary": "s", "options": ["Done", "Still open", "Drop it"]})
    led.plan(eff, call_id=None)
    led._set_effect(eff.effect_id, "confirmed", world.send(eff))    # it went out then; no sweep sends one now
    if mark:
        acct.mark_offered(oid, world.find(eff), path=world.register_path)
        acct.mark_reminded(oid, at, path=world.register_path)
    return eff


def test_done_on_an_old_reminder_card_closes_its_owed_row(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    later = NOW + 30 * 86400
    owed = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")
    rem = planted_reminder(led, world, owed["id"])
    pipeline.file_register(led, world, now=later)
    assert [e.kind for e in world.sent].count("remind") == 1          # only the old one: never a new reminder card
    world.answers[world.find(rem)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert acct.get(owed["id"], path=world.register_path)["status"] == "done"


def test_each_mode_has_its_own_register_and_none_is_the_live_one(live_roots):
    for which in ("shadow", "test"):
        path = effects.adapter_for(which).register_path
        assert os.path.realpath(path).startswith(os.path.realpath(effects.state_dir()))
        assert not any(os.path.realpath(path).startswith(r) for r in live_roots)
    assert not any(os.path.realpath(os.environ["ACCOUNTABILITY_DB"]).startswith(r) for r in live_roots)


def test_the_sweep_records_files_and_reports_no_errors_in_register_mode(tmp_path, monkeypatch, fixture_dir):
    import json
    import shutil

    from postcall import extract, sweep
    state, root = tmp_path / "state", tmp_path / "pocket"
    root.mkdir()
    monkeypatch.setenv("POSTCALL_STATE_DIR", str(state))
    monkeypatch.setenv("POCKET_ROOT", str(root))
    start = 1795996800.0                                     # 2026-11-30 00:00Z
    sweep.ensure_start_ts(effects.ledger_path("test"), start)
    dst = root / "sync"
    shutil.copytree(os.path.join(fixture_dir, "pocket", "two-party-call"), dst)
    meta = json.loads((dst / "meta.json").read_text())
    meta["created_at"] = "2026-11-30T15:00:00Z"
    (dst / "meta.json").write_text(json.dumps(meta))
    for f in ("meta.json", "transcript.md"):
        os.utime(dst / f, (start + 3600, start + 3600))
    with open(os.path.join(fixture_dir, "llm", "two-party-ok.json")) as f:
        raw = json.load(f)
    adapter = effects.Recorder()
    out = sweep.run_once(now=start + 86400, extractor=lambda c, existing=None: extract.Extraction(ok=True, raw=raw),
                         adapter=adapter)
    assert out["errors"] == [] and out["statuses"] == {"recorded": 1}
    kinds = {e["kind"] for e in ledger.Ledger(out["ledger"]).effects()}
    assert "card" not in kinds and "obligation" in kinds
    assert acct.open_obligations(path=adapter.register_path)


def test_backfill_processes_one_named_recording_from_before_start(tmp_path, monkeypatch, fixture_dir):
    import json
    import shutil

    from postcall import extract, sweep
    state, root = tmp_path / "state", tmp_path / "pocket"
    root.mkdir()
    monkeypatch.setenv("POSTCALL_STATE_DIR", str(state))
    monkeypatch.setenv("POCKET_ROOT", str(root))
    start = 1795996800.0
    sweep.ensure_start_ts(effects.ledger_path("test"), start)
    for name in ("old-a", "old-b"):
        dst = root / name
        shutil.copytree(os.path.join(fixture_dir, "pocket", "two-party-call"), dst)
        meta = json.loads((dst / "meta.json").read_text())
        meta["created_at"], meta["recording_id"] = "2026-11-24T15:00:00Z", name    # before start_ts
        (dst / "meta.json").write_text(json.dumps(meta))
    with open(os.path.join(fixture_dir, "llm", "two-party-ok.json")) as f:
        raw = json.load(f)
    ex = lambda c, existing=None: extract.Extraction(ok=True, raw=raw)    # noqa: E731
    assert sweep.run_once(now=start + 86400, extractor=ex, adapter=effects.Recorder())["processed"] == 0
    out = sweep.run_once(now=start + 86400, extractor=ex, adapter=effects.Recorder(), backfill="old-a")
    assert out["processed"] == 1 and out["statuses"] == {"recorded": 1}
    assert sweep.run_once(now=start + 86400, extractor=ex, adapter=effects.Recorder(),
                          backfill="no-such")["status"] == "backfill_missing"


# --- fenced review round 1 (codex out of credits) ---------------------------------------------------

def test_without_the_variable_the_per_call_card_stays(monkeypatch):
    monkeypatch.delenv("POSTCALL_CARDS")
    assert pipeline.register_mode() is False          # go-live sets POSTCALL_CARDS=register in the cron line


def test_a_restatement_of_finished_work_is_never_offered_again(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    acct.mark_done(offer.payload["obligation"], path=world.register_path)
    _process(led, world, _two_items(), monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    pipeline.file_register(led, world, now=NOW)
    assert [e.kind for e in world.sent].count("offer") == 1
    assert [e.kind for e in world.sent].count("dispatch") == 1


def test_yes_dispatches_the_offer_on_the_row_not_an_older_items_work(led, world, monkeypatch):
    # A plain promise (no agent work) makes the row; a later message adds the offer to it.
    first = _calls.item(DECK)
    _process(led, world, [first], monkeypatch)
    (row,) = _rows(world)
    assert row["offer"] is None
    acct.record(person="Dana Reyes", what="Send Dana the pricing deck", direction="promised",
                source="intake:whatsapp", source_ref="wa:1", offer="want gm to draft the deck email?",
                owning_agent="gm", match_id=row["id"], path=world.register_path)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(offer)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["seat"] == "gm" and d.payload["agent_work"] == "want gm to draft the deck email?"
    assert acct.get(row["id"], path=world.register_path)["status"] == "handed"


def test_a_re_transcribed_call_keeps_one_row(led, world, monkeypatch):
    owed = [_calls.item(THEIRS, owner="participant", deliverable="signed contract", operation="send",
                        action_type="document_send", text="Dana sends the signed contract", timeframe="tomorrow")]
    _process(led, world, owed, monkeypatch)
    moved = [dict(owed[0], quote="I will get you the signed contract tomorrow.", counterpart="Dana")]
    _process(led, world, moved, monkeypatch, content_hash="h2")
    assert len(_rows(world)) == 1


def test_a_done_on_a_reminder_is_not_undone_by_a_late_mark(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    later = NOW + 30 * 86400
    owed = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")
    rem = planted_reminder(led, world, owed["id"], mark=False)     # the crash came between confirm and mark
    world.answers[world.find(rem)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=later)
    assert acct.get(rem.payload["obligation"], path=world.register_path)["status"] == "done"


# --- fenced review round 2 ---------------------------------------------------------------------------

def test_yes_on_an_offer_a_linked_restatement_added_dispatches_the_open_item(led, world, monkeypatch):
    _process(led, world, [_calls.item(DECK)], monkeypatch)                         # no agent work: no offer
    _process(led, world, _two_items()[:1], monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    (row,) = _rows(world)
    assert row["offer"]                                                            # the restatement added it
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(offer)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["obligation"] == row["id"]
    assert d.payload["agent_work"] == "draft the pricing deck email"               # the work, not the question
    assert acct.get(row["id"], path=world.register_path)["status"] == "handed"


def test_an_answer_that_cannot_dispatch_is_reported_and_never_stops_the_others(led, world, monkeypatch):
    from postcall.effects import Effect
    _process(led, world, _two_items(), monkeypatch)
    stray = acct.record(person="Ana Ruiz", what="book the venue", direction="promised", source="intake:imessage",
                        source_ref="im:5", offer="want gm to book it?", owning_agent="gm", path=world.register_path)
    led.plan(Effect(f"offer:{stray['id']}", "offer", {"question": "q", "summary": "s", "options": ["Yes", "Not now"],
                                                     "obligation": stray["id"]}), call_id=None)
    pipeline.file_register(led, world, now=NOW)                                    # stray has the lower rowid
    good = next(e for e in world.sent if e.kind == "offer" and e.effect_id != f"offer:{stray['id']}")
    stray_eff = next(e for e in world.sent if e.effect_id == f"offer:{stray['id']}")
    world.answers[world.find(stray_eff)] = ("resumed", 1)                          # applied first, fails
    world.answers[world.find(good)] = ("resumed", 1)
    errors = pipeline.apply_register_answers(led, world)
    assert len(errors) == 1 and stray["id"] in errors[0]
    assert acct.get(stray["id"], path=world.register_path)["status"] == "offered"  # not marked handed
    assert acct.get(good.payload["obligation"], path=world.register_path)["status"] == "handed"


def test_a_re_transcribed_call_never_re_reminds_an_owed_row_marked_done(led, world, monkeypatch):
    owed = [_calls.item(THEIRS, owner="participant", deliverable="signed contract", operation="send",
                        action_type="document_send", text="Dana sends the signed contract", timeframe="tomorrow")]
    _process(led, world, owed, monkeypatch)
    later = NOW + 30 * 86400
    rem = planted_reminder(led, world, _rows(world)[0]["id"])
    world.answers[world.find(rem)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    moved = [dict(owed[0], quote="I will get you the signed contract tomorrow.", counterpart="Dana")]
    _process(led, world, moved, monkeypatch, content_hash="h2")
    pipeline.file_register(led, world, now=later)
    assert [e.kind for e in world.sent].count("remind") == 1
    assert acct.open_obligations(path=world.register_path) == []


def test_a_permanently_failed_earlier_row_does_not_block_a_restatement(led, world, monkeypatch):
    _process(led, world, _two_items()[:1], monkeypatch)
    with led._conn() as c:
        c.execute("UPDATE effects SET state='failed' WHERE kind='obligation'")
    _process(led, world, _two_items()[:1], monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    states = [e["state"] for e in led.effects() if e["kind"] == "obligation"]
    assert states.count("confirmed") == 1
    assert len(_rows(world)) == 1                                                  # it attached by name


def test_a_restatement_retried_after_its_row_closed_records_nothing(led, world, monkeypatch):
    owed = [_calls.item(THEIRS, owner="participant", deliverable="signed contract", operation="send",
                        action_type="document_send", text="Dana sends the signed contract", timeframe="tomorrow")]
    _process(led, world, owed, monkeypatch)
    (row,) = _rows(world)
    real = ledger.Ledger._record_obligation
    monkeypatch.setattr(ledger.Ledger, "_record_obligation",
                        lambda self, reg, p: (_ for _ in ()).throw(RuntimeError("register locked")))
    _process(led, world, owed, monkeypatch, call_id="pocket:c2", when="2026-11-26T19:00:00Z")
    monkeypatch.setattr(ledger.Ledger, "_record_obligation", real)
    acct.mark_done(row["id"], path=world.register_path)                            # answered Done meanwhile
    led._failed_this_run.clear()
    led.run_pending(world)
    pipeline.file_register(led, world, now=NOW + 30 * 86400)
    assert acct.open_obligations(path=world.register_path) == []
    assert [e for e in world.sent if e.kind == "remind"] == []


# --- the row's owner wins; an explicit dismiss drops the row (gm msg_64eb5218) ------------------------

def _offered_row(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    row = next(r for r in _rows(world) if r["direction"] == "promised")
    return offer, row


def test_a_yes_goes_to_the_rows_live_owner_not_the_frozen_seat(led, world, monkeypatch):
    offer, row = _offered_row(led, world, monkeypatch)
    acct._set(row["id"], path=world.register_path, owning_agent="pm-client")
    monkeypatch.setattr(pipeline.seats, "is_live", lambda s: s == "pm-client")
    world.answers[world.find(offer)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["seat"] == "pm-client" and not d.payload.get("route")


def test_an_owner_that_is_not_live_keeps_the_frozen_seat(led, world, monkeypatch):
    offer, row = _offered_row(led, world, monkeypatch)
    frozen = acct.get(row["id"], path=world.register_path)["owning_agent"]
    acct._set(row["id"], path=world.register_path, owning_agent="pm-gone")
    monkeypatch.setattr(pipeline.seats, "is_live", lambda s: False)
    world.answers[world.find(offer)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["seat"] != "pm-gone" and frozen != "pm-gone"


def test_shaws_dismiss_drops_the_row_but_expired_or_retired_do_not(led, world, monkeypatch):
    offer, row = _offered_row(led, world, monkeypatch)
    rid = world.find(offer)
    for status in ("expired", "retired"):
        world.answers[rid] = (status, None)
        pipeline.apply_register_answers(led, world)
        assert acct.get(row["id"], path=world.register_path)["status"] == "offered"
    world.answers[rid] = ("discarded", None)
    pipeline.apply_register_answers(led, world)
    assert acct.get(row["id"], path=world.register_path)["status"] == "dropped"
    assert not [e for e in world.sent if e.kind == "dispatch"]


def test_each_register_row_carries_the_recordings_category(led, world, monkeypatch):
    # gm msg_53488c41: peer_api withholds excerpts from non-call recordings; the stamp is the stored provenance.
    import dataclasses
    _calls.verified(monkeypatch)
    call, ex = _calls.call(_two_items())
    pipeline.process(dataclasses.replace(call, category="call-client"), ledger=led, extractor=ex, effects=world)
    rows = _rows(world)
    assert len(rows) == 2
    for r in rows:
        assert [e["source_category"] for e in acct.evidence(r["id"], path=world.register_path)] == ["call-client"]


def test_an_obligation_planned_before_the_stamp_still_records(led, world, monkeypatch):
    # An effect planned by the old code has no source_category in its payload: it records with NULL.
    import json
    _calls.verified(monkeypatch)
    call, ex = _calls.call(_two_items()[:1])
    real_plan = led.plan

    def old_plan(eff, **kw):
        if eff.kind == "obligation":
            eff = effects.Effect(eff.effect_id, eff.kind,
                                 {k: v for k, v in eff.payload.items() if k != "source_category"})
        return real_plan(eff, **kw)

    monkeypatch.setattr(led, "plan", old_plan)
    pipeline.process(call, ledger=led, extractor=ex, effects=world)
    (row,) = _rows(world)
    assert [e["source_category"] for e in acct.evidence(row["id"], path=world.register_path)] == [None]
    assert all("source_category" not in json.loads(e["payload_json"]) for e in led.effects())


def test_a_recording_pocket_gave_no_category_stamps_null(led, world, monkeypatch):
    # meta.json without a category loads as "uncategorized" (a conversation, so it runs); the stamp keeps
    # Pocket's own answer, none, so peer_api's "none" stays withheld.
    import dataclasses
    _calls.verified(monkeypatch)
    call, ex = _calls.call(_two_items()[:1])
    pipeline.process(dataclasses.replace(call, category="uncategorized"), ledger=led, extractor=ex, effects=world)
    (row,) = _rows(world)
    assert [e["source_category"] for e in acct.evidence(row["id"], path=world.register_path)] == [None]
