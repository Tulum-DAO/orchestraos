"""Live-partials Scribe spend is counted per day across every call, and crossing the daily limit mails ONE alarm line.
The per-conversation 300 s budget caps one call; this catches many calls (or a cap that stopped working) in a day."""
import json
import threading

from services.arturo import partials_ledger as pl
from services.arturo import ptt_stream


DAY1 = 1798761600.0          # 2027-01-01T00:00:00Z
DAY2 = DAY1 + 86_400


class Alarms:
    def __init__(self):
        self.sent = []
        self.done = threading.Event()

    def __call__(self, to, line):
        self.sent.append((to, line))
        self.done.set()


def _ledger(tmp_path, monkeypatch, limit="100", to="gm"):
    path = tmp_path / "partials-scribe.json"
    monkeypatch.setenv(pl.LEDGER_ENV, str(path))
    monkeypatch.setenv(pl.LIMIT_ENV, limit)
    if to is None:
        monkeypatch.delenv(pl.ALARM_TO_ENV, raising=False)
    else:
        monkeypatch.setenv(pl.ALARM_TO_ENV, to)
    return path


def test_adds_up_within_a_day(tmp_path, monkeypatch):
    path = _ledger(tmp_path, monkeypatch)
    alarms = Alarms()
    pl.add(12.0, now=lambda: DAY1 + 10, alarm=alarms, background=False)
    total = pl.add(12.0, now=lambda: DAY1 + 20, alarm=alarms, background=False)
    assert total == 24.0
    row = json.loads(path.read_text())
    assert row["date"] == "2027-01-01" and row["seconds"] == 24.0
    assert alarms.sent == []


def test_a_new_day_starts_at_zero(tmp_path, monkeypatch):
    _ledger(tmp_path, monkeypatch)
    pl.add(50.0, now=lambda: DAY1 + 10, alarm=Alarms(), background=False)
    assert pl.add(5.0, now=lambda: DAY2 + 10, alarm=Alarms(), background=False) == 5.0


def test_crossing_the_limit_alarms_once_per_day(tmp_path, monkeypatch):
    _ledger(tmp_path, monkeypatch, limit="30")
    alarms = Alarms()
    for i in range(6):
        pl.add(12.0, now=lambda: DAY1 + i, alarm=alarms, background=False)
    assert len(alarms.sent) == 1
    to, line = alarms.sent[0]
    assert to == "gm"
    assert "2027-01-01" in line and "30" in line
    pl.add(40.0, now=lambda: DAY2 + 1, alarm=alarms, background=False)
    assert len(alarms.sent) == 2          # the next day can alarm again


def test_no_recipient_counts_but_mails_nobody(tmp_path, monkeypatch):
    path = _ledger(tmp_path, monkeypatch, limit="10", to=None)
    alarms = Alarms()
    pl.add(20.0, now=lambda: DAY1, alarm=alarms, background=False)
    assert alarms.sent == []
    assert json.loads(path.read_text())["seconds"] == 20.0


def test_an_unreadable_ledger_starts_over_instead_of_raising(tmp_path, monkeypatch):
    path = _ledger(tmp_path, monkeypatch)
    path.write_text("{not json")
    assert pl.add(3.0, now=lambda: DAY1, alarm=Alarms(), background=False) == 3.0


def test_a_failing_alarm_never_raises_into_the_audio_path(tmp_path, monkeypatch):
    _ledger(tmp_path, monkeypatch, limit="1")

    def boom(to, line):
        raise RuntimeError("store down")
    assert pl.add(5.0, now=lambda: DAY1, alarm=boom, background=False) == 5.0


def test_the_default_limit_is_3000_seconds(monkeypatch):
    monkeypatch.delenv(pl.LIMIT_ENV, raising=False)
    assert pl.limit_s() == 3000.0


def test_the_engine_reports_each_billed_window():
    billed = []
    e = ptt_stream.PartialsEngine(scribe_fn=lambda pcm: "hi", emit_fn=lambda ev: None, cadence_s=1.0,
                                  bytes_per_s=1000, window_s=2.0, budget_s=1000.0, on_billed=billed.append)
    for _ in range(5):
        e.feed(b"\x00" * 1000)
        e.wait_idle()
    assert billed and all(s <= 2.0 for s in billed)
    assert abs(sum(billed) - e._scribe_seconds_used) < 1e-9


def test_a_failing_on_billed_never_stops_partials():
    emitted = []

    def boom(s):
        raise RuntimeError("disk full")
    e = ptt_stream.PartialsEngine(scribe_fn=lambda pcm: "hi", emit_fn=emitted.append, cadence_s=1.0,
                                  bytes_per_s=1000, window_s=2.0, budget_s=1000.0, on_billed=boom)
    for _ in range(3):
        e.feed(b"\x00" * 1000)
        e.wait_idle()
    assert any(ev.get("type") == "user_partial" for ev in emitted)


def test_the_relay_engine_is_wired_to_the_daily_ledger(monkeypatch):
    from services.arturo import stream_relay as sr
    seen = []
    monkeypatch.setattr(sr.partials_ledger, "submit", lambda s: seen.append(s))
    mgr = sr.RelayManager(socket_factory=lambda *a, **k: None, partials_enabled=True, scribe_fn=lambda pcm: "hi")
    engine = sr._partials_engine(mgr, "c1")
    engine.feed(b"\x00" * int(1.5 * sr.BYTES_PER_S))
    engine.wait_idle()
    assert seen, "a billed partials window must reach partials_ledger.add"


def test_run_sh_mails_gm_by_default_and_empty_turns_it_off():
    import os
    import re
    import subprocess
    run_sh = os.path.join(os.path.dirname(__file__), "run.sh")
    lines = open(run_sh).read().splitlines()
    hits = [l for l in lines if re.match(r"\s*export ARTURO_PARTIALS_ALARM_TO=", l)]
    assert len(hits) == 1

    def value(env):
        return subprocess.run(["bash", "-c", hits[0] + '\nprintf %s "$ARTURO_PARTIALS_ALARM_TO"'], env=env,
                              capture_output=True, text=True, check=True).stdout
    base = {"PATH": os.environ.get("PATH", "")}
    assert value(base) == "gm"
    assert value({**base, "ARTURO_PARTIALS_ALARM_TO": ""}) == ""


def test_a_later_day_already_on_file_is_never_rolled_back(tmp_path, monkeypatch):
    path = _ledger(tmp_path, monkeypatch, limit="10")
    alarms = Alarms()
    pl.add(20.0, now=lambda: DAY2 + 5, alarm=alarms, background=False)          # next day's call, alarmed
    pl.add(3.0, now=lambda: DAY1 + 86_399, alarm=alarms, background=False)      # a late pre-midnight caller
    row = json.loads(path.read_text())
    assert row["date"] == "2027-01-02" and row["alarmed"] is True and row["seconds"] == 20.0
    pl.add(20.0, now=lambda: DAY2 + 9, alarm=alarms, background=False)
    assert len(alarms.sent) == 1


def test_submit_returns_at_once_and_a_worker_counts(tmp_path, monkeypatch):
    path = _ledger(tmp_path, monkeypatch, to=None)
    gate = threading.Event()
    real_add = pl.add

    def slow_add(s, **kw):
        gate.wait(5)
        return real_add(s, **kw)
    monkeypatch.setattr(pl, "add", slow_add)
    import time as _t
    t0 = _t.monotonic()
    pl.submit(4.0)
    assert _t.monotonic() - t0 < 0.05            # the audio path never waits on the file
    gate.set()
    for _ in range(100):
        if path.exists() and json.loads(path.read_text())["seconds"] == 4.0:
            break
        _t.sleep(0.02)
    assert json.loads(path.read_text())["seconds"] == 4.0


def test_submit_uses_the_config_in_force_when_billed_not_when_counted(tmp_path, monkeypatch):
    first = _ledger(tmp_path, monkeypatch, limit="1", to=None)       # billed under this config...
    gate = threading.Event()
    seen = []
    real_add = pl.add

    def slow_add(s, **kw):
        gate.wait(5)
        seen.append(kw)
        return real_add(s, alarm=lambda *a: seen.append(("MAILED", a)), background=False, **kw)
    monkeypatch.setattr(pl, "add", slow_add)
    pl.submit(5.0)
    later = tmp_path / "later.json"
    monkeypatch.setenv(pl.LEDGER_ENV, str(later))                     # ...counted after the config changed
    monkeypatch.setenv(pl.ALARM_TO_ENV, "gm")
    gate.set()
    import time as _t
    for _ in range(100):
        if first.exists():
            break
        _t.sleep(0.02)
    assert json.loads(first.read_text())["seconds"] == 5.0
    assert not later.exists()
    assert not any(isinstance(x, tuple) and x[0] == "MAILED" for x in seen)
