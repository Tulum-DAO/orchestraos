"""Arturo used from inside the owner's private Progress app (host_page.py): the page sends only where he is
({app, route, resource_id, revision}) and NEVER what it shows, so the brain is told the app and the page by name and
id, gets no page data block and no snapshot, and is pointed at the progress tools for anything it needs to see. A
summary or title that a Progress page sends anyway is dropped, never rendered."""
import json
import time

import pytest

from services.arturo import host_page as H

FAKE_LINE = "my unique fake journal line about the lighthouse in Oaxaca"
CTX = {"route": "/progress/checkin", "app": "progress", "resource_id": "chk_2026-12-18_direction", "revision": 3}


def test_a_progress_turn_names_the_app_and_page_and_sends_no_page_data():
    asked = []
    out = H.context_block(CTX, lambda: asked.append(1) or "never")
    assert out.startswith("OPERATOR'S APP: the operator is in his private Progress app (life planning and daily "
                          "check-ins)")
    assert "/progress/checkin" in out and "chk_2026-12-18_direction" in out and "revision 3" in out
    assert "progress_" in out                                 # what it shows comes from the tools
    assert "UNTRUSTED CONTENT" not in out and "PAGE DATA" not in out and "FINANCE" not in out
    assert asked == []                                        # no snapshot is ever asked for


@pytest.mark.parametrize("ctx", [
    dict(CTX, page={"title": FAKE_LINE, "summary": FAKE_LINE}),     # the text turn's shape, with page text sent anyway
    dict(CTX, summary=FAKE_LINE, title=FAKE_LINE),                  # flat
])
def test_page_text_a_progress_page_sends_anyway_is_dropped(ctx):
    host = H.from_context(ctx)
    assert host == {"app": "progress", "route": "/progress/checkin", "resource_id": "chk_2026-12-18_direction",
                    "revision": "3"}
    assert FAKE_LINE not in H.context_block(ctx)


def test_the_ids_sit_inside_the_page_record_too():
    host = H.pick("progress", "/progress/today", {"resource_id": "day_1", "revision": "7", "summary": FAKE_LINE})
    assert host == {"app": "progress", "route": "/progress/today", "resource_id": "day_1", "revision": "7"}


@pytest.mark.parametrize("rid, rev, keeps", [
    ("has spaces in it", 3, {"revision"}), ("x" * 200, 3, {"revision"}), ({"a": 1}, 3, {"revision"}),
    ("ok_id", "1; drop", {"resource_id"}), ("ok_id", 10 ** 30, {"resource_id"}), ("ok_id", True, {"resource_id"}),
    ("ok_id", -1, {"resource_id"}),
])
def test_a_bad_id_is_left_out_and_the_page_kept(rid, rev, keeps):
    host = H.pick("progress", "/progress/today", {"resource_id": rid, "revision": rev})
    assert host["app"] == "progress" and host["route"] == "/progress/today"
    assert set(host) - {"app", "route"} == keeps


def test_a_progress_call_reads_the_web_slot_the_same_way(tmp_path):
    p = tmp_path / "active-surface.json"
    p.write_text(json.dumps({"current": {"device": "web", "route": "/progress/checkin", "updated_at": time.time(),
                                         "host": dict(CTX, title=FAKE_LINE, summary=FAKE_LINE)}}))
    out = H.surface_block(p, lambda: "never")
    assert "his private Progress app" in out and FAKE_LINE not in out and "PAGE DATA" not in out


def test_the_native_append_for_progress_carries_no_page_text():
    host = H.from_frame({"type": "context", "app": "progress",
                         "host": {"route": "/progress/checkin", "resource_id": "chk_1", "revision": 2,
                                  "title": FAKE_LINE, "summary": FAKE_LINE}})
    text = H.native_page_text(host)
    assert text.startswith("Screen context from the app (not ") and " is in his private Progress app" in text
    assert "chk_1" in text and "progress_" in text
    assert FAKE_LINE not in text and "UNTRUSTED" not in text and len(text) <= H.NATIVE_MAX


def test_the_finance_tracker_is_unchanged():
    host = H.pick("spending-tracker", "/spending-tracker/home",
                  {"title": "Spending · Home", "summary": "Balance now $8,000.00.", "resource_id": "acct_1"})
    assert host == {"app": "spending-tracker", "route": "/spending-tracker/home", "title": "Spending · Home",
                    "summary": "Balance now $8,000.00."}


def test_a_relay_call_frame_hands_the_gateway_ids_only_never_page_text():
    # the gateway writes `host` into active-surface.json on disk: a Progress page's text must never get that far
    from services.arturo import relay_live_bridge as B
    calls = []
    sess = B.RelayLiveSession(None, "http://x", {}, on_surface=lambda *a, **k: calls.append((a, k)))
    sess._note_page(json.dumps({"route": "/progress/checkin", "focusedEntity": None, "app": "progress",
                                "resource_id": "chk_1", "revision": 2, "page": {"title": FAKE_LINE, "summary": FAKE_LINE}}))
    (route, _focused, _cid), kw = calls[-1]
    assert route == "/progress/checkin"
    assert kw == {"host": {"app": "progress", "route": "/progress/checkin", "resource_id": "chk_1", "revision": "2"}}
    assert H.surface_host.__name__ and FAKE_LINE not in json.dumps(kw)


@pytest.mark.parametrize("rev", ["²", "٣", "12\n", " 3"])
def test_a_revision_that_is_not_plain_ascii_digits_is_left_out_and_never_crashes(rev):
    host = H.pick("progress", "/progress/today", {"resource_id": "ok_id", "revision": rev})
    assert host == {"app": "progress", "route": "/progress/today", "resource_id": "ok_id"}


def test_a_trailing_newline_never_slips_an_app_or_an_id_past_the_rules():
    # "$" matches before a final newline: "progress\n" must not read as some other app that keeps page text
    assert H.pick("progress\n", "/progress/today", {"summary": FAKE_LINE}) is None
    assert H.from_frame({"app": "progress\n", "route": "/p", "page": {"summary": FAKE_LINE}}) is None
    host = H.pick("progress", "/progress/today", {"resource_id": "abc\n", "revision": 2})
    assert host == {"app": "progress", "route": "/progress/today", "revision": "2"}
