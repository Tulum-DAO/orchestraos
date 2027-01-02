"""Codex live model switch (scripts/agent_model_codex.py).

The stand-in pane draws the two pickers exactly as codex 0.153.4 drew them in the fenced probe
(2026-10-22), and on the effort digit does what codex did: rewrites `model` and
`model_reasoning_effort` in config.toml and logs thread_settings_applied in the rollout.
Every file is under tmp_path.
"""
import json
from pathlib import Path

import pytest

import scripts.agent_model as AM
import scripts.agent_model_codex as C
import scripts.watch_gateway as G
from scripts.test_agent_model import _Req, _body, gw  # noqa: F401  (fixture)
from scripts.test_gateway_scopes import _run

MODELS_SCREEN = """\
› Reply with exactly: ok two
• ok two
  Select Model and Effort
  Access legacy models by running codex -m <model_name> or in your config.toml
  1. gpt-6-astra (default)   Frontier intelligence for the most demanding work.
  2. gpt-5.6-sol             Older generation workhorse model.
  3. gpt-5.6-terra           Older balanced model for straightforward work.
› 4. gpt-5.6-luna (current)  Older fast and efficient model.
  Press enter to confirm or esc to go back
"""

EFFORT_SCREEN = """\
• ok two
  Select Reasoning Level for {model}
  1. Low               Fast responses with lighter reasoning
› 2. Medium (default)  Balances speed and reasoning depth for everyday tasks
  3. High              Greater reasoning depth for complex problems
  4. Extra high        Extra high reasoning depth for complex problems
  5. More reasoning…   Max and Ultra consume usage limits faster
  Press enter to confirm or esc to go back
"""

THREAD = "00000000-0000-7000-8000-000000000460"

CONFIG = '''model = "gpt-5.6-terra"
model_context_window = 872000
model_reasoning_effort = "medium"

[projects."/home/someone/repo"]
trust_level = "trusted"
model = "not-top-level"
'''


class FakeCodex:
    def __init__(self, tmp_path, picker=MODELS_SCREEN, busy=False, applies=None, opens=True, applies_effort=None):
        self.config = tmp_path / "codex" / "config.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(CONFIG)
        self.rollout = tmp_path / f"rollout-2026-10-22T03-30-18-{THREAD}.jsonl"
        self.rollout.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.6-luna", "effort": "low"}}) + "\n"
                                + json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied",
                                              "thread_id": THREAD, "thread_settings": {"model": "gpt-5.6-terra"}}}) + "\n")
        self.picker, self.busy, self.applies, self.opens = picker, busy, applies, opens
        self.applies_effort = applies_effort
        self.thread = THREAD
        self.screen, self.sent, self.keyed, self.chosen = "› Ask Codex to do anything\n", [], [], None
        self.lock = tmp_path / "claude" / "settings.json"

    def send(self, text):
        self.sent.append(text)
        if self.busy:
            return False, {"reason": "busy", "state": "working"}
        if self.opens:
            self.screen = self.picker
        return True, {}

    def keys(self, k):
        self.keyed.append(k)
        if k == "Escape":
            self.screen = "› Ask Codex to do anything\n"
            return
        if "Select Model and Effort" in self.screen:
            row = {m.group(1): m.group(2) for m in map(C._ROW.match, self.screen.splitlines()) if m}
            self.chosen = C.model_id(row[k])
            self.screen = self.effort_screen(row[k])
        elif "Select Reasoning Level" in self.screen:
            effort = {"1": "low", "2": "medium", "3": "high", "4": "xhigh"}[k]
            text = self.config.read_text()
            text = text.replace('model = "gpt-5.6-terra"', f'model = "{self.chosen}"', 1)
            text = text.replace('model_reasoning_effort = "medium"', f'model_reasoning_effort = "{effort}"', 1)
            self.config.write_text(text)
            with open(self.rollout, "a") as f:
                ts = {"model": self.applies or self.chosen}
                if self.applies_effort:
                    ts["reasoning_effort"] = self.applies_effort
                f.write(json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied",
                        "thread_id": self.thread, "thread_settings": ts}}) + "\n")
            self.screen = f"• Model changed to {self.chosen} {effort}\n› Ask Codex to do anything\n"

    def effort_screen(self, label):
        return EFFORT_SCREEN.format(model=self.chosen)

    def capture(self):
        return self.screen

    def run(self, model="gpt-5.6-terra", rollout="default", effort=None):
        return C.switch_live(model=model, effort=effort, config_path=self.config, lock_path=self.lock, send=self.send,
                             keys=self.keys, capture=self.capture,
                             rollout=self.rollout if rollout == "default" else rollout,
                             timeout_s=0, screen_timeout_s=0, sleep=lambda _s: None)


def test_the_picker_is_driven_by_the_rows_on_screen_and_the_default_comes_back(tmp_path):
    c = FakeCodex(tmp_path)
    status, body = c.run("gpt-5.6-terra")
    assert status == 200 and body == {"ok": True, "model": "gpt-5.6-terra", "switching": "switched", "effort": "low"}
    assert c.sent == ["/model"]                 # never "/model <id>": codex sends that to the model
    assert c.keyed == ["3", "1"]                 # terra's row, then the agent's current effort (low)
    assert c.config.read_text() == CONFIG


def test_the_row_number_is_read_not_assumed(tmp_path):
    c = FakeCodex(tmp_path, picker=MODELS_SCREEN.replace("3. gpt-5.6-terra", "9. gpt-5.6-terra"))
    status, _ = c.run("gpt-5.6-terra")
    assert status == 200 and c.keyed[0] == "9"


def test_a_model_the_picker_does_not_list_is_refused_and_the_picker_closed(tmp_path):
    c = FakeCodex(tmp_path)
    status, body = c.run("gpt-5.6-nova")
    assert status == 422 and body["error"] == "not in this agent's model picker"
    assert "gpt-5.6-terra" in body["offered"]
    assert c.keyed == ["Escape"] and c.config.read_text() == CONFIG     # one: a second primes "edit previous"


def test_a_picker_that_never_opens_types_no_digit(tmp_path):
    c = FakeCodex(tmp_path, opens=False)
    status, body = c.run()
    assert status == 502 and body["error"] == "the model picker did not open"
    assert [k for k in c.keyed if k != "Escape"] == []


def test_only_a_thread_settings_line_after_the_send_confirms(tmp_path):
    """The rollout already holds a thread_settings_applied for terra (the old one): it must
    not count. Here codex logs another model, so the switch is not confirmed as terra."""
    c = FakeCodex(tmp_path, applies="gpt-5.6-sol")
    status, body = c.run("gpt-5.6-terra")
    assert status == 502 and body == {"ok": False, "error": "a different model was confirmed", "detail": "gpt-5.6-sol"}
    assert c.config.read_text() == CONFIG


def test_no_rollout_means_nothing_is_typed(tmp_path):
    c = FakeCodex(tmp_path)
    status, body = c.run(rollout=None)
    assert status == 502 and body["error"] == "unconfirmable" and c.sent == [] and c.keyed == []


def test_a_busy_codex_is_409(tmp_path):
    c = FakeCodex(tmp_path, busy=True)
    status, body = c.run()
    assert status == 409 and c.keyed == [] and c.config.read_text() == CONFIG


@pytest.mark.parametrize("current,digit", [("medium", "2"), ("high", "3"), ("xhigh", "4"), (None, "2")])
def test_effort_follows_the_agent_or_the_default_row(current, digit):
    rows = C.effort_rows(EFFORT_SCREEN.format(model="gpt-5.6-terra"), "gpt-5.6-terra")
    assert C.pick_effort(rows, current)[0] == digit


@pytest.mark.parametrize("requested,digit,label", [("low", "1", "low"), ("high", "3", "high"), ("xhigh", "4", "extra high")])
def test_a_requested_effort_wins_over_the_agents_current_one(requested, digit, label):
    rows = C.effort_rows(EFFORT_SCREEN.format(model="gpt-5.6-terra"), "gpt-5.6-terra")
    assert C.pick_effort(rows, "medium", requested) == (digit, label)


def test_a_requested_effort_the_picker_does_not_offer_is_never_swapped_for_another():
    rows = C.effort_rows(EFFORT_SCREEN.format(model="gpt-5.6-terra"), "gpt-5.6-terra")
    del rows["extra high"]
    with pytest.raises(C.EffortNotOffered):
        C.pick_effort(rows, "medium", "xhigh")
    with pytest.raises(C.EffortNotOffered):
        C.pick_effort(rows, "medium", "max")


def test_a_switch_with_an_effort_picks_that_row_and_says_so(tmp_path):
    c = FakeCodex(tmp_path)
    status, body = c.run("gpt-5.6-terra", effort="high")
    assert status == 200 and body["effort"] == "high" and c.keyed == ["3", "3"]
    assert c.config.read_text() == CONFIG


def test_an_effort_only_switch_reopens_the_picker_on_the_same_model(tmp_path):
    c = FakeCodex(tmp_path)
    status, body = c.run("gpt-5.6-luna", effort="xhigh")
    assert status == 200 and c.keyed == ["4", "4"] and body["effort"] == "extra high"


def test_an_effort_the_model_does_not_offer_is_422_and_both_menus_close(tmp_path):
    c = FakeCodex(tmp_path)
    real = c.keys

    def keys(k):
        if k == "Escape" and "Select Reasoning Level" in c.screen:
            c.keyed.append(k)
            c.screen = MODELS_SCREEN
            return
        real(k)
    c.keys = keys
    status, body = c.run("gpt-5.6-terra", effort="max")
    assert status == 422 and body["error"] == "this model does not offer that effort"
    assert "high" in body["offered"]
    assert c.keyed == ["3", "Escape", "Escape"] and c.config.read_text() == CONFIG


def test_an_effort_picker_for_another_model_is_not_ours():
    assert C.effort_rows(EFFORT_SCREEN.format(model="gpt-5.6-sol"), "gpt-5.6-terra") is None


def test_only_the_two_top_level_keys_are_put_back(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(CONFIG)
    before = C.read_keys(p)
    assert before == {"model": ['model = "gpt-5.6-terra"\n'], "model_reasoning_effort": ['model_reasoning_effort = "medium"\n']}
    later = CONFIG.replace('model = "gpt-5.6-terra"', 'model = "gpt-5.6-luna"', 1).replace('"medium"', '"low"', 1)
    later += '\n[projects."/tmp/new"]\ntrust_level = "trusted"\n'          # someone else's new line stays
    p.write_text(later)
    assert C.write_keys(p, before)
    assert p.read_text() == CONFIG + '\n[projects."/tmp/new"]\ntrust_level = "trusted"\n'
    assert 'model = "not-top-level"' in p.read_text()


def test_a_key_that_was_absent_goes_away_and_one_that_vanished_comes_back(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('model = "x"\n[t]\na = 1\n')
    assert C.write_keys(p, {"model_reasoning_effort": ['model_reasoning_effort = "low"\n']})
    assert p.read_text() == 'model_reasoning_effort = "low"\n[t]\na = 1\n'


def test_a_switch_that_died_mid_way_is_restored_by_the_next_one(tmp_path):
    c = FakeCodex(tmp_path)
    before = C.read_keys(c.config)
    c.config.write_text(CONFIG.replace('"gpt-5.6-terra"', '"gpt-6-astra"', 1))
    (c.config.parent / C.JOURNAL_NAME).write_text(json.dumps(before))
    status, _ = c.run("gpt-5.6-sol")
    assert status == 200 and c.config.read_text() == CONFIG
    assert not (c.config.parent / C.JOURNAL_NAME).exists()


def test_the_real_picker_rows_parse():
    assert C.model_rows(MODELS_SCREEN) == {"gpt-6-astra": "1", "gpt-5.6-sol": "2", "gpt-5.6-terra": "3", "gpt-5.6-luna": "4"}
    assert C.model_rows("› Ask Codex to do anything") is None


def test_the_gateway_drives_a_codex_seat_through_the_picker_path(gw, monkeypatch):  # noqa: F811
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("cx", {}, "codex", "gpt-5.6-luna"))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, p, st: [{"id": "gpt-5.6-luna", "title": "L"},
                                                              {"id": "gpt-5.6-terra", "title": "T"}])
    monkeypatch.setattr(G, "_seat_codex_rollout", lambda s, m=None: None)
    called = []
    monkeypatch.setattr(C, "switch_live", lambda **kw: called.append(kw["model"]) or
                        (200, {"ok": True, "model": kw["model"], "switching": "switched", "effort": "low"}))
    r = _run(G.handle_agent_model(_Req("PUT", {"session": "dev", "model": "gpt-5.6-terra"}, actor="app:ios")))
    assert r.status == 200 and _body(r)["switching"] == "switched" and called == ["gpt-5.6-terra"]
    assert gw["live"] == [] and gw["stored"] == [("cx", {"model": "gpt-5.6-terra"})]


def test_an_open_effort_picker_gets_one_escape_per_menu(tmp_path, monkeypatch):
    """Failing on the effort list leaves two menus open: Escape goes back to the model list,
    a second Escape closes it, and no third one lands on the composer."""
    c = FakeCodex(tmp_path)
    real = c.keys

    def keys(k):
        if k == "Escape" and "Select Reasoning Level" in c.screen:
            c.keyed.append(k)
            c.screen = MODELS_SCREEN                 # back one menu
            return
        real(k)
    c.keys = keys

    def no_row(_rows, _current, requested=None):
        raise LookupError("no row")
    monkeypatch.setattr(C, "pick_effort", no_row)
    status, body = c.run("gpt-5.6-terra")
    assert status == 502 and body["error"] == "switch failed"
    assert c.keyed == ["3", "Escape", "Escape"] and "Select" not in c.screen
    assert c.config.read_text() == CONFIG


# --- codex R1 on #460 ------------------------------------------------------------------------

def test_a_picker_that_is_not_at_the_bottom_is_not_open():
    """An old picker still on screen above the composer (it closed) is not a live menu: a digit
    sent then would land in the composer."""
    stale = MODELS_SCREEN + "• Model changed to gpt-5.6-terra low\n› Ask Codex to do anything\n"
    assert C.model_rows(stale) is None and not C.picker_live(stale)
    assert C.effort_rows(EFFORT_SCREEN.format(model="m") + "› Ask Codex\n", "m") is None


def test_a_stale_picker_on_screen_types_no_digit(tmp_path):
    c = FakeCodex(tmp_path, picker=MODELS_SCREEN + "› Ask Codex to do anything\n")
    status, body = c.run()
    assert status == 502 and body["error"] == "the model picker did not open" and c.keyed == []


def test_a_two_digit_row_is_never_typed(tmp_path):
    c = FakeCodex(tmp_path, picker=MODELS_SCREEN.replace("3. gpt-5.6-terra", "12. gpt-5.6-terra"))
    status, body = c.run("gpt-5.6-terra")
    assert status == 422 and body["row"] == "12" and c.keyed == ["Escape"]


def test_a_lost_effort_key_still_closes_the_menus(tmp_path):
    c = FakeCodex(tmp_path)
    real = c.keys

    def keys(k):
        if k == "1" and "Select Reasoning Level" in c.screen:       # the effort key is lost
            c.keyed.append(k)
            return
        if k == "Escape" and "Select Reasoning Level" in c.screen:
            c.keyed.append(k)
            c.screen = MODELS_SCREEN
            return
        real(k)
    c.keys = keys
    status, body = c.run("gpt-5.6-terra")
    assert status == 502 and body["error"] == "unconfirmed"
    assert c.keyed == ["3", "1", "Escape", "Escape"] and not C.picker_live(c.screen)


def test_an_event_for_another_thread_never_confirms(tmp_path):
    c = FakeCodex(tmp_path)
    c.thread = "01a10000-0000-7000-8000-000000000000"      # codex logs the pick under another thread
    status, body = c.run("gpt-5.6-terra")
    assert status == 502 and body["error"] == "unconfirmed"
    assert c.config.read_text() == CONFIG


@pytest.mark.parametrize("text", [
    'model = "gpt-5.6-terra"\r\nmodel_reasoning_effort = "medium"\r\n[t]\r\na = 1\r\n',      # CRLF
    'model_reasoning_effort = "medium"\nmodel = "gpt-5.6-terra"',                           # no final newline
    'model = "a"\nmodel = "b"\nmodel_reasoning_effort = "high"\n',                           # a key twice
    'arr = [\n  [1, 2],\n]\nmodel = "gpt-5.6-terra"\n[t]\nmodel = "inner"\n',               # array of arrays
])
def test_the_restore_is_byte_for_byte(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_bytes(text.encode())
    before = C.read_keys(p)
    changed = text.replace('"gpt-5.6-terra"', '"gpt-5.6-luna"').replace('"medium"', '"low"').replace('"a"', '"z"')
    p.write_bytes(changed.encode())
    assert C.write_keys(p, before)
    assert p.read_bytes() == text.encode()


def test_keys_after_a_multiline_array_are_still_top_level():
    lines = 'arr = [\n  [1, 2],\n]\nmodel = "x"\n[t]\nmodel = "y"\n'.splitlines(keepends=True)
    assert C._top_level_lines(lines) == [True, False, False, True, False, False]


def test_the_codex_locator_prefers_the_seat_record(monkeypatch, tmp_path):
    home = tmp_path / "codex"
    for sid in ("01a10000-0000-7000-8000-000000000001", "01a10000-0000-7000-8000-000000000002"):
        d = home / "sessions" / "2026" / "10" / "22"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"rollout-2026-10-22T00-00-00-{sid}.jsonl").write_text("{}\n")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(G, "_pane_session_ids", lambda s: ["01a10000-0000-7000-8000-000000000001"])
    p = G._seat_codex_rollout("cx", {"session_id": "01a10000-0000-7000-8000-000000000002"})
    assert p.name.endswith("000000000002.jsonl")


def test_an_event_written_before_the_send_does_not_confirm(tmp_path, monkeypatch):
    """A thread_settings_applied for the same model landing between the existence check and the
    send (someone else's pick) is not this switch's confirmation."""
    c = FakeCodex(tmp_path)
    real_lock = AM.host_model_lock

    import contextlib

    @contextlib.contextmanager
    def lock_then_event(path):
        with open(c.rollout, "a") as f:                # lands while we wait for the lock
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied",
                    "thread_id": THREAD, "thread_settings": {"model": "gpt-5.6-terra"}}}) + "\n")
        with real_lock(path):
            yield
    monkeypatch.setattr(AM, "host_model_lock", lock_then_event)
    c.applies = "gpt-5.6-sol"                          # the switch itself logs another model
    status, body = c.run("gpt-5.6-terra")
    assert status == 502 and body["error"] == "a different model was confirmed"



def test_an_applied_event_that_names_another_effort_is_not_a_success(tmp_path):
    c = FakeCodex(tmp_path, applies_effort="medium")
    status, body = c.run("gpt-5.6-terra", effort="high")
    assert status == 502 and body["error"] == "a different effort was confirmed" and body["detail"] == "medium"
    c2 = FakeCodex(tmp_path / "b", applies_effort="high")
    assert c2.run("gpt-5.6-terra", effort="high")[0] == 200


def test_a_codex_switch_also_puts_back_an_effort_switch_that_died(tmp_path):
    import scripts.agent_effort as AE
    c = FakeCodex(tmp_path)
    c.lock.parent.mkdir(parents=True, exist_ok=True)
    settings = {"theme": "dark", "modelSettings": {"claude-opus-5-5": {"effortLevel": "medium"}}}
    c.lock.write_text(json.dumps(settings))
    AE._write_journal(c.lock, AE.read_keys(c.lock))
    c.lock.write_text(json.dumps({"theme": "dark", "modelSettings": {"claude-opus-5-5": {"effortLevel": "low"}}}))
    assert c.run("gpt-5.6-terra")[0] == 200
    assert json.loads(c.lock.read_text()) == settings



@pytest.mark.parametrize("said", ["extra high", "Extra High", "xhigh", "extra_high"])
def test_an_effort_named_in_another_spelling_of_the_same_level_confirms(tmp_path, said):
    c = FakeCodex(tmp_path, applies_effort=said)
    assert c.run("gpt-5.6-terra", effort="xhigh")[0] == 200


def test_an_effort_field_that_cannot_be_read_with_confidence_never_fails_the_switch(tmp_path):
    c = FakeCodex(tmp_path, applies_effort="ultra-ish")
    assert c.run("gpt-5.6-terra", effort="high")[0] == 200


# --- codex 0.180.0: footers, display-name rows, a scrolling list (real captures) ------------------

FIX = Path(__file__).parent / "fixtures" / "codex"
MODELS_0180 = (FIX / "picker_models_0.180.0.pane.txt").read_text()
EFFORT_0180 = (FIX / "picker_effort_0.180.0.pane.txt").read_text()
ADVANCED_0180 = (FIX / "picker_advanced_0.180.0.pane.txt").read_text()
PICKED_0180 = (FIX / "picked_0.180.0.pane.txt").read_text()


class FakeCodex0180(FakeCodex):
    """Draws the pickers as codex 0.180.0 drew them: display names, the new footers, and a
    reasoning title that names the model by its display name."""

    def __init__(self, tmp_path, **kw):
        kw.setdefault("picker", MODELS_0180)
        super().__init__(tmp_path, **kw)

    def effort_screen(self, label):
        label = C._ROW_TAGS.sub("", label).strip()
        return EFFORT_0180.replace("GPT-6.1 Terra", label)


def test_the_0180_model_rows_parse_to_ids():
    assert C.model_rows(MODELS_0180) == {
        "gpt-6.3-astra": "1", "gpt-6.2-astra": "2", "gpt-6.2-sol": "3", "gpt-6.1-terra": "4",
        "gpt-6.1-sol": "5", "gpt-6-astra": "6", "gpt-6-sol": "7", "gpt-6-luna": "8"}


@pytest.mark.parametrize("screen", [MODELS_0180, EFFORT_0180, ADVANCED_0180])
def test_the_0180_footers_mean_a_picker_is_open(screen):
    assert C.picker_live(screen)


def test_a_0180_picker_above_the_composer_is_not_open():
    assert not C.picker_live(MODELS_0180 + PICKED_0180)
    assert C.model_rows(MODELS_0180 + PICKED_0180) is None


def test_the_0180_reasoning_title_names_the_model_by_display_name():
    rows = C.effort_rows(EFFORT_0180, "gpt-6.1-terra")
    assert rows["low"] == "1" and rows["(default)"] == "1"
    assert (rows["medium"], rows["high"], rows["extra high"]) == ("2", "3", "4")
    assert C.effort_rows(EFFORT_0180, "gpt-6.1-sol") is None
    assert C.effort_rows(EFFORT_0180, "gpt-6.1") is None


def test_a_0180_codex_switches_through_the_display_name_picker(tmp_path):
    c = FakeCodex0180(tmp_path)
    status, body = c.run(model="gpt-6.1-terra", effort="high")
    assert status == 200, body
    assert body["model"] == "gpt-6.1-terra" and body["effort"] == "high"
    assert c.keyed[:2] == ["4", "3"]
    assert c.config.read_text() == CONFIG


def test_a_0180_model_below_the_fold_is_refused_and_says_more_rows_exist(tmp_path):
    c = FakeCodex0180(tmp_path)
    status, body = c.run(model="gpt-5.6-luna")
    assert status == 422 and body["more_below"] is True
    assert "gpt-6.1-terra" in body["offered"]
    assert c.keyed == ["Escape"]


def test_an_id_row_still_parses_as_itself():
    assert C.model_id("gpt-5.6-luna (current)") == "gpt-5.6-luna"
    assert C.model_id("GPT-6 Astra (current)") == "gpt-6-astra"
