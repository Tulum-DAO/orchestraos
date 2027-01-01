"""The Now tray's ranking ticket (gm msg_9954f6af / msg_0a315fa6 / msg_e2eef78f): money, dated commitments and people
above chores.

  R1  a person row's score is intake's stakes_score mapped onto the tray scale (person_score: linear, the max weight 75
      at the ceiling 100) and nothing else: the stakes key already folds the due date in and owns its ageing, so the
      tray adds no second urgency (ONE URGENCY OWNER, gm msg_e2eef78f).
  R2  every item keeps the place its score won: the card cap's rule order only picks which cards pass the cap, never
      lifts a stuck card above a better-scored one.
  R3  a stuck card with no decide-by, no money/legal weight and no person job behind it (a device chore) is capped at
      urgency 10.
Fixture: the live 2027-01-01 top six, renamed (synthetic people only).
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import away as A  # noqa: E402
from test_away import AWAY, C_NOW, _card_row, _chat, _reply, _stuck_row, data, no_secrets  # noqa: E402,F401
from test_away_person import FakeBriefs, _brief  # noqa: E402

TZ = "America/New_York"
DAY = 86400


@pytest.fixture(autouse=True)
def _fresh():
    A.ranked_cache_clear()
    A._card_chat.clear()
    yield
    A.ranked_cache_clear()
    A._card_chat.clear()


def _due(b, at):
    b["jobs"] = [{"job_id": "job_" + b["person_key"][:3] + "000000001", "deliverable": "d", "owning_agent": None,
                  "state": "needs_owner", "due_at": int(at), "due_why": "client", "row_ids": ["obl_x"], "card_id": None}]
    return b


def _served(cards, briefs, replies=None, agents=None):
    t = A.tray(data_dir(), agents or [{"id": "dev", "state": "idle"}], cards, scan=no_secrets, now=C_NOW, tz=TZ,
               min_away=AWAY, briefs=FakeBriefs(briefs), replies_fn=_chat(replies or []))
    return [(it["id"], it["score"]) for it in t["items"] if it["type"] != "card_fold"]


_DATA = {}


def data_dir():
    return _DATA["d"]


@pytest.fixture(autouse=True)
def _data(data):
    _DATA["d"] = data
    yield


def _today_six():
    # person rows with intake's stakes_score (it already carries each row's due date): a client's invoices due today
    # (63), then two lower rows (36, 34.67); their jobs' due dates differ but must not move the score
    dana = _due(_brief("dana sample", 63.0), C_NOW + 4 * 3600)
    pat = _due(_brief("pat example", 36.0), C_NOW - 6 * DAY)
    lee = _due(_brief("lee placeholder", 104 / 3), C_NOW + 2 * DAY)
    cards = [
        _card_row("apr_b1a2e000_1", created=C_NOW - 3 * 3600,                 # decide-by overdue 9 min
                  summary="Decide by: " + A.iso(C_NOW - 540) + " · If no answer: x"),
        _card_row("apr_b0000404_2", agent="dev", created=C_NOW - 10 * 3600),  # told_you (named in a reply to him)
        _stuck_row("apr_9e570000_3", created=C_NOW - 68 * DAY),               # a device chore the agent waits on
    ]
    replies = [_reply("Build 404 is apr_b0000404_2, on your phone.", 3600)]
    return cards, [dana, pat, lee], replies


def test_todays_six_rank_money_dates_and_people_above_the_chore():
    cards, briefs, replies = _today_six()
    got = _served(cards, briefs, replies)
    assert dict(got) == {"person:dana-sample": 84, "card:apr_b1a2e000_1": 80, "card:apr_b0000404_2": 55,
                         "person:pat-example": 48, "person:lee-placeholder": 46, "card:apr_9e570000_3": 45}
    assert [i for i, _ in got] == ["person:dana-sample", "card:apr_b1a2e000_1", "card:apr_b0000404_2",
                                   "person:pat-example", "person:lee-placeholder", "card:apr_9e570000_3"]
    assert got[0][0] == "person:dana-sample"                                  # the client's invoices first
    assert got[-1][0] == "card:apr_9e570000_3"                                # the chore is last, not first


def test_a_stuck_card_is_never_lifted_above_a_better_score():
    cards, briefs, replies = _today_six()
    got = [i for i, _ in _served(cards, briefs, replies)]
    assert got.index("card:apr_9e570000_3") > got.index("card:apr_b1a2e000_1")
    assert got.index("card:apr_9e570000_3") > got.index("card:apr_b0000404_2")


@pytest.mark.parametrize("extra, full", [
    ({}, False),                                                              # a bare chore: capped
    ({"summary": "Decide by: " + A.iso(C_NOW + 30 * DAY) + " · If no answer: x"}, True),   # a date rides on it
    ({"risk": "high"}, True),                                                 # money or legal weight
    ({"evidence": {"job_id": "job_abcdef123456"}}, True),                     # a person's job
])
def test_a_stuck_chore_is_capped_unless_something_rides_on_it(extra, full):
    card = _stuck_row("apr_9e570000_3", created=C_NOW - 68 * DAY, **extra)
    t = A.tray(data_dir(), [{"id": "dev", "state": "idle"}], [card], scan=no_secrets, now=C_NOW, tz=TZ,
               min_away=AWAY)
    it = next(i for i in t["items"] if i["id"] == "card:apr_9e570000_3")
    assert it["score_parts"]["rule"] == "stuck"
    assert it["score_parts"]["urgency"] == (35 if full else A.STUCK_CHORE_URGENCY)


@pytest.mark.parametrize("raw, want", [
    (0, 0.0), (None, 0.0), (-5, 0.0), ("x", 0.0), (float("nan"), 0.0), ([], 0.0), (True, 0.0), ("45", 0.0),
    (float("inf"), 0.0), (float("-inf"), 0.0), ("inf", 0.0), (37.5, 50.0), (63, 84.0), (75, 100.0), (81, 100.0),
])
def test_person_score_maps_the_stakes_key_onto_the_tray_scale(raw, want):
    assert A.person_score(raw) == pytest.approx(want)


def test_the_max_person_weight_outranks_the_max_card():
    assert A.person_score(A.PERSON_STAKES_MAX) == 100.0
    cards = [_card_row("apr_b1a2e000_1", created=C_NOW - 3 * 3600, risk="high",   # the best card: high risk, overdue
                       summary="Decide by: " + A.iso(C_NOW - 540) + " · If no answer: x")]
    top = next(i for i in A.tray(data_dir(), [], cards, scan=no_secrets, now=C_NOW, tz=TZ, min_away=AWAY)["items"]
               if i["type"] == "card")["score"]
    assert top == 90
    assert A.person_score(68) > top and A.person_score(67) < top


@pytest.mark.parametrize("due", [None, C_NOW - 60 * DAY, C_NOW - 6 * DAY, C_NOW + 3600, C_NOW + 10 * DAY])
def test_a_person_row_adds_no_second_urgency(due):
    b = _brief("dana sample", 48.0) if due is None else _due(_brief("dana sample", 48.0), due)
    it = next(i for i in A.tray(data_dir(), [], [], scan=no_secrets, now=C_NOW, tz=TZ, min_away=AWAY,
                                briefs=FakeBriefs([b]))["items"] if i["id"] == "person:dana-sample")
    assert it["score_parts"]["urgency"] == 0
    assert it["score"] == 64                                                  # 48 x 100/75, whatever the job's date
