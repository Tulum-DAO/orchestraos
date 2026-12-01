"""ack_fleet: the provider-agnostic ack-continue layer."""
import os

from . import ack_fleet as A

M = A.ACK_MARKER
BAR = "─" * 60

# Shaped on the real ack-proof-scratch pane (Claude Code 2.1.284, 2026-11-23 21:07Z).
CLAUDE_ACK = "\n".join([
    "❯ Read gm_landed.py and explain, step by step, how it decides which mails become facts.",
    "● I'll read gm_landed.py and walk through how it picks mails to turn into facts",
    "  and how a rollback closes one.",
    "",
    f"  {M}",
    "",
    "✻ Worked for 2s · done 4:07 PM",
    BAR,
    "❯ ",
    BAR,
    "  ⬆ /gsd:update │ Sonnet 5.5 │ ack-proof-scratch",
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
])
CLAUDE_ANSWER_AFTER_ACK = "\n".join([
    "● I'll read gm_landed.py and walk through it.",
    "",
    f"  {M}",
    "● Ran 15 stop hooks (ctrl+o to expand)",
    "  ⎿  Stop hook error: continue",
    "● Short version: it scans the last 90 days of mail to gm.",
    "  Rollbacks close the fact.",
    BAR,
    "❯ ",
    BAR,
    "  ⏵⏵ bypass permissions on",
])
CLAUDE_MARKER_MID = "\n".join([
    f"● Done. I used the line {M} as a test string above.",
    "  Nothing else to report.",
    BAR, "❯ ", BAR,
])
CODEX_ACK = "\n".join([
    "› count the python files under scripts/brain and name the three largest",
    "",
    "• I understood: you want a count plus the three biggest files. I'm listing them now.",
    "",
    f"  {M}",
    "",
    "─ Worked for 3s ──────────────────────────────",
    "",
    "› ",
    "",
    "  ⏎ send   ⇧⏎ newline   ⌃T transcript   ⌃C quit",
])
MENU = "\n".join([
    "● I need to run a command.",
    "  Do you want to proceed?",
    "  ❯ 1. Yes",
    "    2. No",
])


def test_the_marker_alone_on_the_last_reply_line_is_an_ack_for_each_runtime():
    assert A.is_ack(CLAUDE_ACK) and A.is_ack(CODEX_ACK)
    assert A.last_reply_line(CLAUDE_ACK) == M


def test_marker_in_history_or_mid_text_is_not_an_ack():
    assert not A.is_ack(CLAUDE_ANSWER_AFTER_ACK)          # an earlier ack in scrollback, the answer is last
    assert not A.is_ack(CLAUDE_MARKER_MID)


def test_no_composer_on_screen_is_never_an_ack():
    assert not A.is_ack(MENU) and A.reply_rows(MENU) == []
    assert not A.is_ack("")


def test_the_key_names_the_reply_not_the_chrome():
    timer_changed = CLAUDE_ACK.replace("Worked for 2s · done 4:07 PM", "Worked for 9s · done 4:08 PM")
    assert A.reply_key(CLAUDE_ACK) == A.reply_key(timer_changed)
    assert A.reply_key(CLAUDE_ACK) != A.reply_key(CODEX_ACK)


class _Seat:
    def __init__(self, screens, inject_ok=True):
        self.screens = list(screens)
        self.screen = self.screens[0] if self.screens else ""
        self.injected = []
        self.inject_ok = inject_ok

    def capture(self, session):
        return self.screen

    def inject(self, session, text="continue"):
        self.injected.append((session, text))
        return self.inject_ok, {}


def _fleet(seat, tmp_path, seats=None, claude=False):
    return A.AckFleet(capture=seat.capture, inject=seat.inject, log_path=str(tmp_path / "ack.log"), seats=seats,
                      claude=claude)


def test_busy_to_idle_ack_continues_once_on_the_confirm_tick(tmp_path):
    seat = _Seat([CODEX_ACK])
    f = _fleet(seat, tmp_path)
    assert f.observe("cx", "codex", "streaming") is None
    assert f.observe("cx", "codex", "idle") == "pending"
    assert seat.injected == []                             # never on the transition tick itself
    assert f.observe("cx", "codex", "idle") == "fired"
    assert seat.injected == [("cx", "continue")]
    assert f.observe("cx", "codex", "idle") is None        # idle on: nothing more
    assert f.observe("cx", "codex", "computing") is None
    assert f.observe("cx", "codex", "idle") is None        # same reply after a blip: never twice
    assert seat.injected == [("cx", "continue")]
    lines = (tmp_path / "ack.log").read_text().splitlines()
    assert len(lines) == 1 and " seat=cx session=fleet:codex n=1 capped=no" in lines[0]


def test_a_seat_already_busy_again_is_skipped(tmp_path):
    """Claude opted in (ACK_FLEET_CLAUDE=1): the Stop hook continued it first, so by the confirm tick it is working
    and the fleet adds nothing."""
    seat = _Seat([CLAUDE_ACK])
    f = _fleet(seat, tmp_path, claude=True)
    f.observe("cl", "claude", "streaming")
    assert f.observe("cl", "claude", "idle") == "pending"
    assert f.observe("cl", "claude", "streaming") is None  # the hook continued it: busy again
    seat.screen = CLAUDE_ANSWER_AFTER_ACK                   # the ack is in history now, the answer is last
    assert f.observe("cl", "claude", "idle") is None
    assert f.observe("cl", "claude", "idle") is None
    assert seat.injected == []


def test_the_reply_changed_before_the_confirm_tick(tmp_path):
    seat = _Seat([CODEX_ACK])
    f = _fleet(seat, tmp_path)
    f.observe("cx", "codex", "streaming")
    f.observe("cx", "codex", "idle")
    seat.screen = CODEX_ACK.replace("I'm listing them now.", "Listing.")
    assert f.observe("cx", "codex", "idle") is None
    assert seat.injected == []


def test_a_menu_on_the_confirm_tick_refuses(tmp_path):
    seat = _Seat([CODEX_ACK])
    f = _fleet(seat, tmp_path)
    f.observe("cx", "codex", "streaming")
    f.observe("cx", "codex", "idle")
    seat.screen = MENU
    assert f.observe("cx", "codex", "idle") is None and seat.injected == []


def test_cap_twelve_then_latched_until_a_plain_reply(tmp_path):
    """At most ACK_CAP continues in a row. The cap LATCHES: every later marker is refused (logged once), and only a
    reply without the marker opens it again (codex-gm #724 rounds 1-2: the 13th marker reset the count, so the 14th
    was continued with no plain reply in between)."""
    seat = _Seat([CODEX_ACK])
    f = _fleet(seat, tmp_path)

    def marker(tag):
        seat.screen = CODEX_ACK.replace("now.", f"now ({tag}).")
        f.observe("cx", "codex", "streaming")
        f.observe("cx", "codex", "idle")
        return f.observe("cx", "codex", "idle")

    results = [marker(i) for i in range(13)]
    assert results.count("fired") == 12 and results[12] == "capped"
    # Still latched: the 14th and 15th markers deliver nothing.
    assert [marker("again"), marker("again 2")] == ["capped", "capped"]
    assert len(seat.injected) == 12
    log = (tmp_path / "ack.log").read_text().splitlines()
    assert len(log) == 13 and log[-1].endswith("n=12 capped=yes"), "the cap is logged once, not per refused marker"
    # A plain reply opens the latch; the next marker is continued again.
    seat.screen = "• Here is the answer.\n\n› \n"
    f.observe("cx", "codex", "streaming")
    assert f.observe("cx", "codex", "idle") is None and "cx" not in f._n
    assert marker("after plain") == "fired" and len(seat.injected) == 13
    # A new run: 11 more continue, the next caps again and is logged again (its own latch).
    again = [marker(f"run2 {i}") for i in range(12)]
    assert again.count("fired") == 11 and again[-1] == "capped"
    log = (tmp_path / "ack.log").read_text().splitlines()
    assert sum(line.endswith("capped=yes") for line in log) == 2


def test_a_refused_inject_is_not_counted_as_fired(tmp_path):
    seat = _Seat([CODEX_ACK], inject_ok=False)
    f = _fleet(seat, tmp_path)
    f.observe("cx", "codex", "streaming"); f.observe("cx", "codex", "idle")
    assert f.observe("cx", "codex", "idle") is None
    assert not (tmp_path / "ack.log").exists()


def test_observe_never_raises(tmp_path):
    def boom(session):
        raise RuntimeError("tmux gone")
    f = A.AckFleet(capture=boom, inject=lambda s: (True, {}), log_path=str(tmp_path / "x"))
    f.observe("s", "codex", "streaming")
    assert f.observe("s", "codex", "idle") is None


def test_inert_unless_armed():
    assert not A.armed({}) and not A.armed({"ACK_FLEET_ARMED": "0"}) and A.armed({"ACK_FLEET_ARMED": "1"})


def test_a_trial_allowlist_watches_only_its_seats(tmp_path, monkeypatch):
    seat = _Seat([CODEX_ACK])
    f = _fleet(seat, tmp_path, seats=frozenset({"trial-codex"}))
    for s in ("other", "trial-codex"):
        f.observe(s, "codex", "streaming"); f.observe(s, "codex", "idle"); f.observe(s, "codex", "idle")
    assert seat.injected == [("trial-codex", "continue")]
    monkeypatch.setenv("ACK_FLEET_SEATS", " a, b ,")
    assert A.seat_allowlist() == frozenset({"a", "b"})
    monkeypatch.setenv("ACK_FLEET_SEATS", "")
    assert A.seat_allowlist() is None


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status = body, status

    def read(self):
        import json
        return json.dumps(self._b).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_gateway_inject_is_ok_only_when_the_seat_took_the_words():
    seen = []

    def urlopen(req, timeout):
        seen.append(req)
        return _Resp({"ok": True, "delivered": True})
    ok, detail = A.gateway_inject("seat-a", url="http://gw.test", token="t", urlopen=urlopen)
    assert ok and detail["delivered"]
    import json
    req = seen[0]
    assert req.full_url == "http://gw.test/agent-message"
    assert json.loads(req.data) == {"session": "seat-a", "text": "continue", "source": "mail"}
    assert req.get_header("X-actor") == "automation:ack-fleet"
    # the gateway answered but did not deliver (an accepted-but-not-typed body): not fired
    ok, _ = A.gateway_inject("seat-a", url="http://gw.test", token="t",
                             urlopen=lambda req, timeout: _Resp({"ok": True}))
    assert not ok


def test_gateway_inject_never_reaches_a_live_gateway_from_a_test():
    ok, detail = A.gateway_inject("seat-a")       # no stand-in: gateway_deliver refuses under pytest
    assert not ok and detail["status"] == 599


def test_a_claude_seat_is_left_to_its_stop_hook_unless_opted_in(tmp_path, monkeypatch):
    """The Stop hook continues a Claude seat; while its hooks run the pane can show reply + marker + idle composer for
    more than one slow tick, so the fleet layer would send a second continue. Claude is skipped by default."""
    ack = "● done.\n\n⤷ continuing\n\n❯ \n"
    sent = []
    monkeypatch.delenv("ACK_FLEET_CLAUDE", raising=False)
    f = A.AckFleet(capture=lambda s: ack, inject=lambda s: (sent.append(s) or True, {}),
                   log_path=str(tmp_path / "ack.log"), seats=None)
    for status in ("streaming", "idle", "idle"):
        f.observe("c1", "claude", status)
    assert sent == []
    monkeypatch.setenv("ACK_FLEET_CLAUDE", "1")
    f = A.AckFleet(capture=lambda s: ack, inject=lambda s: (sent.append(s) or True, {}),
                   log_path=str(tmp_path / "ack.log"), seats=None)
    for status in ("streaming", "idle", "idle"):
        f.observe("c1", "claude", status)
    assert sent == ["c1"]
