"""A re-ingest that fails attribution while every earlier quote survives keeps the call (gm GO msg_ce55cfb8).

12-25: a Pocket folder move re-pulled two recorded calls; the new transcript (new hash, generic "Speaker 0"
labels) failed attribution, nobody was asked (which-voice is first-ingest only) and the daily alarm fired,
although every quote the first ingest recorded was still in the new transcript. Such a re-ingest now keeps
the call's recorded state, logged as kept_on_reingest, and stays off the alarm. One missing quote alarms as
before. All data is synthetic."""
import pytest

from postcall import effects, extract, ledger, pipeline

from . import _calls

DECK = "I'll send you the pricing deck by Friday."
THEIRS = "I'll get you the signed contract tomorrow."
ALARM_AT = 1798822800    # 2027-01-01 17:00Z: past the 08:00 alarm hour in either owner zone


class World(effects.Recorder):
    def __init__(self, register):
        super().__init__()
        self.register_path = register

    def request_answer(self, external_id):
        return ("pending", None)


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")
    _calls.verified(monkeypatch)


@pytest.fixture
def world(tmp_path):
    return World(str(tmp_path / "register" / "obligations.db"))


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


ITEMS = [_calls.item(DECK, agent_takeable=True, agent_work="draft the pricing deck email"),
         _calls.item(THEIRS, owner="participant", deliverable="signed contract", operation="send",
                     action_type="document_send", text="Dana sends the signed contract", timeframe="tomorrow")]


def _unproven(items, content_hash):
    """The re-pulled transcript: same words, but the extractor cannot prove which voice is Shaw."""
    call, _ = _calls.call(items, content_hash=content_hash)
    raw = {"shaw_label": "SPEAKER_00", "shaw_label_evidence": "words nobody said", "items": list(items)}
    return call, (lambda _c, existing=None: extract.Extraction(ok=True, raw=raw))


def _first_ingest(led, world):
    call, ex = _calls.call(ITEMS, content_hash="h1")
    assert pipeline.process(call, ledger=led, extractor=ex, effects=world).status == "recorded"
    return len(led.effects())


def test_every_old_quote_surviving_keeps_the_call_recorded_and_off_the_alarm(led, world):
    n = _first_ingest(led, world)
    call, ex = _unproven(ITEMS, "h2")
    statuses = [pipeline.process(call, ledger=led, extractor=ex, effects=world).status
                for _ in range(ledger.MAX_CALL_ATTEMPTS)]
    # The earlier tries retry as before (a re-pull that adds items gets its chances); the last one keeps it.
    assert statuses == ["failed_retry"] * (ledger.MAX_CALL_ATTEMPTS - 1) + ["kept_on_reingest"]
    row = led.call_row("pocket:c1")
    assert (row["status"], row["content_hash"], row["error_kind"]) == ("recorded", "h2", "kept_on_reingest")
    assert len(led.effects()) == n                                   # nothing new planned
    assert pipeline.process(call, ledger=led, extractor=ex, effects=world).status == "already_processed"
    assert not [l for l in _alarm_lines(led) if "pocket:c1" in l]


def test_a_missing_old_quote_fails_and_alarms_as_before(led, world):
    _first_ingest(led, world)
    call, ex = _unproven(ITEMS[:1], "h2")                            # THEIRS is gone from the new transcript
    for _ in range(ledger.MAX_CALL_ATTEMPTS):
        pipeline.process(call, ledger=led, extractor=ex, effects=world)
    row = led.call_row("pocket:c1")
    assert (row["status"], row["error_kind"]) == ("failed_final", "attribution")
    assert [l for l in _alarm_lines(led) if "pocket:c1" in l]


def test_a_first_ingest_that_fails_attribution_is_unchanged(led, world):
    call, ex = _unproven(ITEMS, "h1")
    assert pipeline.process(call, ledger=led, extractor=ex, effects=world).status == "failed_retry"


def _alarm_lines(led):
    import json
    ids = pipeline.alarm(led, now=ALARM_AT)
    out = []
    for e in led.effects():
        if e["effect_id"] in ids:
            out += json.loads(e["payload_json"]).get("body", "").splitlines()
    return out
