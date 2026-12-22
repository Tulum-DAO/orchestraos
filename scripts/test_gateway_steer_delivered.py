"""The delivered event: a person's message Claude Code held in its queue (the send answered outcome "delivered-steer")
went into the agent, and every surface's Queued chip goes (gm msg_87f564c9, 2026-12-22: an EVENT on the streams the app
and the web already listen to, never a poll; GET /agent-message-state is the read-only fallback for a reconnect).

  W1  the watcher marks a steered row sent when the transcript shows it leave the queue BY BEING SENT (absorbed mid
      turn, or a dequeue at the turn's end) and the screen no longer draws it; the ring holds {session, message_id, at}
  W2  never on weaker evidence: a remove that is not a delivery, a screen that still draws it (looked at again soon),
      a dialog over the queue, a drawn row that is none of the messages still queued, the same words queued twice, a
      tail that starts mid-queue, a row send-now's keys own, a row older than the watch window
  W3  cheap: a seat whose rows are unchanged is read again only when its transcript gained a queue row
  E1  GET /events carries "delivered" (ids and times, never words), with changed false when only a delivery is news
  A1  GET /agents carries steer_delivered on the seat's row (the API's status-stream event is built from it)
  N1  send-now's own deliveries go on the ring too
  M1  GET /agent-message-state: queued | sent | unknown, read-only, another seat's id is unknown

The harness of test_gateway_send_now (tmux, the detector and the CLI's transcript stubbed).
"""
import asyncio
import json
import os
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

import scripts.watch_gateway as G
from scripts import claude_queue as Q
from scripts import steered_sends as SS
from test_gateway_person_instant import _headers, box  # noqa: F401  (fixture)
from test_gateway_send_now import (  # noqa: F401
    MENU_SCREEN, OTHER, WORDS, _everything_under_tmp, _seat, _send_now, _steered, absorbed, bg_result, deq, enq,
    queued_pane, rem, tool_result, turn_end,
)


@pytest.fixture(autouse=True)
def _fresh_ring(monkeypatch):
    monkeypatch.setattr(G, "_steer_delivered", {"seq": 0, "items": []})
    monkeypatch.setattr(G, "_steer_watch_seen", {})
    monkeypatch.setattr(G, "STEER_WATCH_S", 3600.0)       # the app's own loop never runs inside a test
    monkeypatch.setattr(G, "_resolve_sess_meta", lambda agents: {})


def _ring():
    return [(it["session"], it["message_id"]) for it in G._steer_delivered["items"]]


# ------------------------------------------------------------------ W1: delivered on the transcript + the screen
def test_W1_a_message_absorbed_mid_turn_is_marked_sent_and_announced(box, monkeypatch, tmp_path):
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), tool_result(), rem(WORDS)])
    assert G._steer_watch_tick() == [mid]
    assert SS.get(G.ORCH_DIR, mid)["sent_at"] and _ring() == [("seat", mid)]


def test_W1_a_message_that_became_the_next_turn_is_marked_sent(box, monkeypatch, tmp_path):
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), turn_end(), deq()])
    assert G._steer_watch_tick() == [mid]


def test_W1_only_the_message_that_went_is_marked_and_the_one_still_queued_keeps_its_chip(box, monkeypatch, tmp_path):
    a, b = _steered(WORDS), _steered(OTHER)
    _seat(monkeypatch, tmp_path, queued_pane(OTHER), [enq(WORDS), enq(OTHER), turn_end(), deq()])
    assert G._steer_watch_tick() == [a]
    assert not SS.get(G.ORCH_DIR, b).get("sent_at")


def test_W1_a_mark_that_cannot_be_written_announces_nothing(box, monkeypatch, tmp_path):
    _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), rem(WORDS)])

    def fail(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(SS, "mark_sent", fail)
    assert G._steer_watch_tick() == [] and _ring() == []


# ------------------------------------------------------------------ W2: never on weaker evidence
def test_W2_a_message_pulled_back_to_edit_is_not_sent(box, monkeypatch, tmp_path):
    mid = _steered()
    pulled = {**rem(WORDS), "reason": "edited"}
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), pulled])
    assert G._steer_watch_tick() == [] and not SS.get(G.ORCH_DIR, mid).get("sent_at")


def test_W2_a_screen_still_drawing_it_holds_the_mark_and_is_looked_at_again_soon(box, monkeypatch, tmp_path):
    mid = _steered()
    seat = _seat(monkeypatch, tmp_path, queued_pane(WORDS), [enq(WORDS), rem(WORDS)])
    now = time.time()
    assert G._steer_watch_tick(now=now) == []
    seat.screen = queued_pane(hint=False)                 # the CLI redrew
    assert G._steer_watch_tick(now=now + 1) == [], "not due yet, and no new queue row"
    assert G._steer_watch_tick(now=now + G.STEER_SCREEN_RETRY_S + 0.1) == [mid]


def test_W2_a_dialog_over_the_queue_says_nothing(box, monkeypatch, tmp_path):
    _steered()
    _seat(monkeypatch, tmp_path, MENU_SCREEN, [enq(WORDS), rem(WORDS)])
    assert G._steer_watch_tick() == [] and _ring() == []


def test_W2_a_drawn_row_that_is_none_of_the_queued_messages_says_nothing(box, monkeypatch, tmp_path):
    # a row cut short ("…") cannot say which message it is: the picture is unclear, so nothing is marked
    _steered()
    _seat(monkeypatch, tmp_path, queued_pane("look at the failing…"), [enq(WORDS), rem(WORDS)])
    assert G._steer_watch_tick() == []


def test_W2_a_tail_that_starts_mid_queue_never_reads_a_still_queued_message_as_sent(box, monkeypatch, tmp_path):
    # the dequeue is an older message's (enqueued before the rows read); the screen still draws ours
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane(WORDS), [enq(WORDS), deq()])
    assert G._steer_watch_tick() == [] and not SS.get(G.ORCH_DIR, mid).get("sent_at")


def test_W2_a_queued_row_the_tail_never_saw_makes_the_screen_untrusted(box, monkeypatch, tmp_path):
    # review r1: an older message enqueued before the rows read is still drawn; the tail's dequeue may be its, so
    # "ours went" cannot be told from these rows: nothing is marked
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane("an older message the tail never saw"), [enq(WORDS), deq()])
    assert G._steer_watch_tick() == [] and not SS.get(G.ORCH_DIR, mid).get("sent_at")


def test_W2_a_screen_that_still_cannot_say_is_looked_at_less_often(box, monkeypatch, tmp_path):
    _steered()
    _seat(monkeypatch, tmp_path, MENU_SCREEN, [enq(WORDS), rem(WORDS)])
    looks = []
    real = G._steer_screen_agrees
    monkeypatch.setattr(G, "_steer_screen_agrees", lambda *a: looks.append(1) or real(*a))
    t, gaps = time.time(), []
    G._steer_watch_tick(now=t)
    for _ in range(5):
        gap = G._steer_watch_seen["seat"]["wait"]
        gaps.append(gap)
        assert G._steer_watch_tick(now=t + gap - 0.5) == [] and len(looks) == len(gaps), "not due yet"
        t += gap + 0.1
        G._steer_watch_tick(now=t)
    assert gaps == [5.0, 10.0, 20.0, 40.0, 60.0] and len(looks) == 6


def test_W2_the_same_words_queued_twice_in_the_window_are_left_alone(box, monkeypatch, tmp_path):
    _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), enq(WORDS), rem(WORDS), rem(WORDS)])
    assert G._steer_watch_tick() == []


def test_W2_a_row_whose_send_now_keys_went_is_send_nows_to_settle(box, monkeypatch, tmp_path):
    mid = _steered()
    SS.mark_chorded(G.ORCH_DIR, mid)
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), rem(WORDS)])
    assert G._steer_watch_tick() == []


def test_W2_a_row_older_than_the_watch_window_is_not_looked_for(box, monkeypatch, tmp_path):
    old = time.time() - G.STEER_WATCH_MAX_AGE_S - 5
    SS.record(G.ORCH_DIR, "seat", WORDS, now=old)
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS, old), rem(WORDS, old + 1)])
    assert G._steer_watch_tick() == []


def test_W2_no_transcript_marks_nothing(box, monkeypatch, tmp_path):
    _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), rem(WORDS)])
    monkeypatch.setattr(G, "_seat_transcript_path", lambda sess, meta=None: None)
    assert G._steer_watch_tick() == []


# ------------------------------------------------------------------ W3: cheap
def test_W3_an_unchanged_seat_is_read_again_only_when_a_queue_row_lands(box, monkeypatch, tmp_path):
    mid = _steered()
    seat = _seat(monkeypatch, tmp_path, queued_pane(WORDS), [enq(WORDS)])
    reads = []
    real = Q.read_rows
    monkeypatch.setattr(Q, "read_rows", lambda *a, **k: reads.append(1) or real(*a, **k))
    assert G._steer_watch_tick() == [] and len(reads) == 1
    seat.write([tool_result(), tool_result()])            # the turn runs on: no queue row
    assert G._steer_watch_tick() == [] and len(reads) == 1, "no queue row since the last read: not read again"
    seat.write([rem(WORDS)])
    seat.screen = queued_pane(hint=False)
    assert G._steer_watch_tick() == [mid] and len(reads) == 2


def test_W3_rows_searched_once_are_not_searched_again(box, monkeypatch, tmp_path):
    _steered()
    seat = _seat(monkeypatch, tmp_path, queued_pane(WORDS), [enq(WORDS)])
    G._steer_watch_tick()
    seat.write([tool_result()])
    G._steer_watch_tick()
    assert G._steer_watch_seen["seat"]["end"] == os.path.getsize(seat.path), "the scanned rows are behind the mark"


def test_W3_a_queue_row_during_a_long_retry_wait_is_read_at_once(box, monkeypatch, tmp_path):
    mid = _steered()
    seat = _seat(monkeypatch, tmp_path, MENU_SCREEN, [enq(WORDS), enq(OTHER), rem(WORDS)])
    t = time.time()
    G._steer_watch_tick(now=t)
    assert G._steer_watch_seen["seat"]["retry_at"] > t + 1
    seat.screen = queued_pane(OTHER)
    seat.write([tool_result(), rem(OTHER)])                # a new queue row, long before the retry is due
    seat.screen = queued_pane(hint=False)
    assert G._steer_watch_tick(now=t + 1) == [mid]


def test_W3_a_partial_last_row_is_read_again_once_it_is_whole(box, monkeypatch, tmp_path):
    mid = _steered()
    seat = _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS)])
    line = json.dumps(rem(WORDS))
    with open(seat.path, "a") as fh:
        fh.write(line[:10])                                 # the CLI is mid-write: the type key is not there yet
    assert G._steer_watch_tick() == []
    with open(seat.path, "a") as fh:
        fh.write(line[10:] + "\n")
    assert G._steer_watch_tick() == [mid]


# ------------------------------------------------------------------ E1 / A1: on the streams clients already read
async def _first_event(box):
    async with TestClient(TestServer(G.build_app())) as c:
        r = await c.get("/events", headers=_headers(box))
        line = await asyncio.wait_for(r.content.readline(), 5)
        r.close()
        return json.loads(line.decode()[len("data: "):])


def test_E1_the_events_stream_carries_the_delivery_and_no_words(box, monkeypatch, tmp_path):
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), rem(WORDS)])
    G._steer_watch_tick()
    raw = json.dumps(d := asyncio.run(_first_event(box)))
    assert [(x["session"], x["message_id"]) for x in d["delivered"]] == [("seat", mid)]
    assert WORDS not in raw and "look" not in raw


def test_E1_a_delivery_alone_goes_out_with_changed_false(box, monkeypatch):
    monkeypatch.setattr(G, "_events_digest", lambda store: "a1|x|y|0")
    monkeypatch.setattr(G, "EVENTS_TICK_S", 0.05)

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get("/events", headers=_headers(box))
            first = json.loads((await asyncio.wait_for(r.content.readline(), 5)).decode()[6:])
            await asyncio.wait_for(r.content.readline(), 5)       # the blank line after the frame
            G._steer_delivered_note("seat", ["stq_" + "a" * 16])
            nxt = json.loads((await asyncio.wait_for(r.content.readline(), 5)).decode()[6:])
            r.close()
            return first, nxt
    first, nxt = asyncio.run(go())
    assert first["changed"] is True and "delivered" not in first
    assert nxt["changed"] is False and [x["message_id"] for x in nxt["delivered"]] == ["stq_" + "a" * 16]


def test_E1_a_delivery_older_than_the_show_window_is_not_replayed(box):
    G._steer_delivered_note("seat", ["stq_" + "b" * 16], at=time.time() - G.STEER_DELIVERED_SHOW_S - 1)
    assert "delivered" not in asyncio.run(_first_event(box))


def test_A1_the_agents_row_carries_steer_delivered(box, monkeypatch):
    rows = [{"id": "seat", "tmux_session": "seat", "state": "working"},
            {"id": "gm", "tmux_session": "gm", "state": "idle"}]
    monkeypatch.setattr(G, "_agents_cache", {"data": rows, "at": time.time(), "refreshing": False,
                                             "reg_mtime": G._registry_mtime(), "event_mtime": G._newest_event_mtime()})
    monkeypatch.setattr(G, "overlay_hook_events", lambda rows, *a, **k: rows)
    G._steer_delivered_note("seat", ["stq_" + "c" * 16])

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get("/agents", headers=_headers(box))
            return await r.json()
    body = asyncio.run(go())
    by = {a["tmux_session"]: a for a in body["agents"]}
    assert [x["message_id"] for x in by["seat"]["steer_delivered"]] == ["stq_" + "c" * 16]
    assert "steer_delivered" not in by["gm"] and "steer_delivered" not in rows[0], "the cached row is never edited"


# ------------------------------------------------------------------ N1: send-now's own deliveries
def test_N1_send_now_puts_every_id_that_went_on_the_ring(box, monkeypatch, tmp_path):
    a, b = _steered(WORDS), _steered(OTHER)
    _seat(monkeypatch, tmp_path, queued_pane(WORDS, OTHER), [enq(WORDS), enq(OTHER)],
          on_chord=absorbed(lambda: [bg_result(), rem(WORDS), rem(OTHER)]))
    status, body = _send_now(box, {"session": "seat", "message_id": a})
    assert status == 200 and body["outcome"] == "delivered-now", body
    assert sorted(_ring()) == sorted([("seat", a), ("seat", b)])


def test_N1_a_send_now_that_finds_it_already_gone_announces_it(box, monkeypatch, tmp_path):
    mid = _steered()
    _seat(monkeypatch, tmp_path, queued_pane(), [enq(WORDS), tool_result(), rem(WORDS)])
    assert _send_now(box, {"session": "seat", "message_id": mid})[1]["outcome"] == "already-sent"
    assert _ring() == [("seat", mid)]


def test_N1_an_id_is_announced_once(box):
    G._steer_delivered_note("seat", ["stq_" + "d" * 16])
    G._steer_delivered_note("seat", ["stq_" + "d" * 16])
    assert len(_ring()) == 1


# ------------------------------------------------------------------ M1: the reconnect fallback
def _state(box, session, mid, auth=True):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get("/agent-message-state", params={"session": session, "message_id": mid},
                            headers=_headers(box) if auth else {})
            return r.status, await r.json()
    return asyncio.run(go())


def test_M1_queued_then_sent(box):
    mid = _steered()
    assert _state(box, "seat", mid) == (200, {"ok": True, "session": "seat", "message_id": mid, "state": "queued"})
    SS.mark_sent(G.ORCH_DIR, mid)
    status, body = _state(box, "seat", mid)
    assert status == 200 and body["state"] == "sent" and isinstance(body["sent_at"], float)


def test_M1_another_seats_id_or_an_unknown_one_is_unknown(box):
    mid = _steered(session="gm")
    assert _state(box, "seat", mid)[1]["state"] == "unknown"
    assert _state(box, "seat", "stq_" + "e" * 16)[1]["state"] == "unknown"


def test_M1_it_never_marks_or_reads_a_screen(box, monkeypatch):
    mid = _steered()
    monkeypatch.setattr(G, "_capture_pane", lambda *a, **k: pytest.fail("read a screen"))
    before = open(SS.ledger_path(G.ORCH_DIR)).read()
    _state(box, "seat", mid)
    assert open(SS.ledger_path(G.ORCH_DIR)).read() == before


@pytest.mark.parametrize("session,mid", [("", "stq_" + "f" * 16), ("seat", "msg_123"), ("seat", "")])
def test_M1_a_malformed_request_is_400(box, session, mid):
    assert _state(box, session, mid)[0] == 400


def test_M1_no_token_is_401(box):
    assert _state(box, "seat", "stq_" + "f" * 16, auth=False)[0] == 401


def test_M1_the_route_declares_the_read_scope():
    assert G.ROUTE_SCOPES[("GET", "/agent-message-state")] == "read"


def test_the_words_never_reach_a_log_line(box, monkeypatch, tmp_path, caplog):
    import logging
    _steered()
    _seat(monkeypatch, tmp_path, queued_pane(hint=False), [enq(WORDS), rem(WORDS)])
    with caplog.at_level(logging.DEBUG):
        assert G._steer_watch_tick()
    assert "STEER-DELIVERED" in caplog.text and WORDS not in caplog.text
