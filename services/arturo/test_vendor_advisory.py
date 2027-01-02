"""RED-first (gm msg_d08e3687, 2027-01-02): a credit/quota verdict is ADVISORY. After credits are added the picker must
not stay greyed on a stale "out of credit": the row stays selectable (available, no blocking reason) and carries the
note in its subtitle, which both apps already show under the option (iOS disables any row with a reason). A call
start still reads the verdict and falls back per call. A bad verdict is asked again after 60 s, and a Settings read
asks again at once (at most every RECHECK_MIN_S per vendor). Key rejected / unreachable / retired stay blocking."""
import importlib.util
import json
import pathlib

from services.arturo import voice_vendor as vv

CREDIT = (429, json.dumps({"error": {"code": "insufficient_quota"}}))
AUTH = (401, json.dumps({"error": {"code": "invalid_api_key"}}))
OK = (200, json.dumps({"choices": [{"message": {"content": "."}}]}))


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def _store(tmp_path, answers, clock=None):
    calls = []

    def prober(vendor, key):
        if vendor != "openai":
            return None
        calls.append(vendor)
        return answers.pop(0) if len(answers) > 1 else answers[0]
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "k",
                       health_path=tmp_path / "vendor-health.json", prober=prober, clock=clock or Clock())
    return s, calls


def _row(st, vid="openai"):
    return next(r for r in st["vendors"] if r["id"] == vid)


def test_an_out_of_credit_vendor_stays_selectable_with_the_note_under_it(tmp_path):
    s, _ = _store(tmp_path, [CREDIT])
    st = s.state()
    row = _row(st)
    assert row["available"] is True and row["reason"] == ""
    assert "out of credit" in row["subtitle"] and "still pick" in row["subtitle"]
    assert "openai" not in st["unavailable"]                     # the legacy map never greys it either
    assert s.set("openai", by="t")["vendor"] == "openai"         # he can switch back the moment credits land


def test_a_call_start_still_sees_the_credit_verdict_and_falls_back(tmp_path):
    s, _ = _store(tmp_path, [CREDIT])
    assert s.unavailable_reason("openai") == "OpenAI is out of credit"


def test_a_rejected_key_still_blocks(tmp_path):
    s, _ = _store(tmp_path, [AUTH])
    row = _row(s.state())
    assert row["available"] is False and row["reason"] == "OpenAI rejected the key"
    try:
        s.set("openai", by="t")
        assert False, "a rejected key is not selectable"
    except ValueError as e:
        assert "rejected the key" in str(e)


def test_an_available_vendor_keeps_its_own_subtitle(tmp_path):
    s, _ = _store(tmp_path, [OK])
    assert _row(s.state())["subtitle"] == vv.VENDOR_COPY["openai"]["subtitle"]


def test_a_bad_verdict_is_asked_again_after_a_minute(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [CREDIT, OK], clock)
    assert s.unavailable_reason("openai") and len(calls) == 1
    clock.t += vv.BAD_VERDICT_TTL_S - 1
    assert s.unavailable_reason("openai") and len(calls) == 1
    clock.t += 2
    assert s.unavailable_reason("openai") == "" and len(calls) == 2
    assert vv.BAD_VERDICT_TTL_S <= 60


def test_a_recorded_call_failure_is_asked_again_after_a_minute_too(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [OK], clock)
    vv.record_failure("openai", 429, "insufficient_quota", path=tmp_path / "vendor-health.json", now=clock())
    assert s.unavailable_reason("openai") and calls == []
    clock.t += vv.BAD_VERDICT_TTL_S + 1
    assert s.unavailable_reason("openai") == "" and len(calls) == 1


def test_a_good_verdict_still_lasts_the_long_ttl(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [OK], clock)
    s.unavailable_reason("openai")
    clock.t += vv.BAD_VERDICT_TTL_S + 1
    s.unavailable_reason("openai")
    assert len(calls) == 1


def test_a_settings_read_asks_a_bad_verdict_again_at_once_but_not_in_a_storm(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [CREDIT, OK], clock)
    assert "out of credit" in _row(s.state())["subtitle"] and len(calls) == 1
    clock.t += vv.RECHECK_MIN_S + 1                                # still inside the 60 s verdict
    assert _row(s.state(recheck=True))["subtitle"] == vv.VENDOR_COPY["openai"]["subtitle"] and len(calls) == 2
    s.state(recheck=True)
    assert len(calls) == 2                                          # a good verdict is never re-asked by a read


def test_rechecks_are_rate_limited_per_vendor(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [CREDIT], clock)
    s.state()
    for _ in range(5):
        s.state(recheck=True)                                       # no time passed: no new probe
    assert len(calls) == 1
    clock.t += vv.RECHECK_MIN_S + 1
    s.state(recheck=True)
    assert len(calls) == 2


def test_the_settings_route_asks_for_a_recheck(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTURO_STREAM_RELAY", "1")
    spec = importlib.util.spec_from_file_location("arturo_proxy_adv", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = []
    monkeypatch.setattr(mod._voice_vendor, "state", lambda **kw: (seen.append(kw), {"vendor": "elevenlabs"})[1])
    r = mod.app.test_client().get("/ptt/vendor", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 200 and seen == [{"recheck": True}]


def test_a_probe_another_process_is_running_is_not_repeated(tmp_path):
    # Cross-process: while another process holds the vendor's probe claim, a read answers from the stored verdict and
    # starts no probe of its own (no storm across the relay and native processes).
    import fcntl
    clock = Clock()
    s, calls = _store(tmp_path, [CREDIT, OK], clock)
    s.state()
    assert len(calls) == 1
    clock.t += vv.RECHECK_MIN_S + 1
    with open(f"{tmp_path / 'vendor-health.json'}.probe-openai.lock", "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)                           # another process is probing openai right now
        row = _row(s.state(recheck=True))
        assert len(calls) == 1 and "out of credit" in row["subtitle"]
    assert _row(s.state(recheck=True))["subtitle"] == vv.VENDOR_COPY["openai"]["subtitle"] and len(calls) == 2


def test_a_missing_health_dir_is_made_before_the_claim_and_an_unopenable_claim_never_probes(tmp_path, monkeypatch):
    clock = Clock()
    calls = []

    def prober(vendor, key):
        calls.append(vendor)
        return CREDIT
    hp = tmp_path / "not-yet" / "vendor-health.json"                   # its directory does not exist yet
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "k",
                       health_path=hp, prober=prober, clock=clock)
    assert s.unavailable_reason("openai") == "OpenAI is out of credit" and len(calls) == 1
    assert (hp.parent / "vendor-health.json.probe-openai.lock").exists()   # the claim was really taken
    clock.t += vv.BAD_VERDICT_TTL_S + 1
    real_open = open

    def no_claim(path, *a, **k):
        if str(path).endswith(".probe-openai.lock"):
            raise OSError("read-only")
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", no_claim)
    s.unavailable_reason("openai")
    assert len(calls) == 1                                            # no claim, no probe


def test_a_probe_another_thread_is_running_never_holds_up_a_call_start(tmp_path):
    # In-process too: while one thread probes, a call start on another thread answers from the stored verdict at once
    # (it never waits out the other thread's probe) and starts no probe of its own.
    import threading
    import time
    clock = Clock()
    started, release, calls = threading.Event(), threading.Event(), []

    def prober(vendor, key):
        calls.append(vendor)
        if len(calls) == 1:
            return CREDIT
        started.set()
        release.wait(5)
        return OK
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "k",
                       health_path=tmp_path / "vendor-health.json", prober=prober, clock=clock)
    assert s.unavailable_reason("openai") == "OpenAI is out of credit"
    clock.t += vv.BAD_VERDICT_TTL_S + 1                                # stale: the next read probes
    t = threading.Thread(target=s.unavailable_reason, args=("openai",))
    t.start()
    try:
        assert started.wait(5)                                          # that thread is mid-probe now
        t0 = time.monotonic()
        s.unavailable_reason("openai")
        assert time.monotonic() - t0 < 0.5 and len(calls) == 2          # no wait, no second probe
    finally:
        release.set()
        t.join(5)
