"""A voice vendor whose key is present but cannot serve (out of credit, over quota, key rejected) is UNAVAILABLE, in
plain words, before a call picks it: the last live failure another process recorded, else a cheap cached probe.
A network blip or a rate limit is not a verdict. Nothing here changes the stored preference."""
import json

from services.arturo import voice_vendor as vv

CREDIT = (429, json.dumps({"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}))
BALANCE = (429, json.dumps({"error": {"code": "credit_balance_exhausted"}}))
RATE = (429, json.dumps({"error": {"code": "rate_limit_exceeded"}}))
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
            return None                                              # as probe_vendor: only OpenAI has a probe
        calls.append((vendor, key))
        a = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(a, Exception):
            raise a
        return a
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "k-" + k,
                       health_path=tmp_path / "vendor-health.json", prober=prober, clock=clock or Clock())
    return s, calls


def test_an_openai_key_out_of_credit_reads_unavailable_in_plain_words(tmp_path):
    s, calls = _store(tmp_path, [CREDIT])
    assert s.unavailable_reason("openai") == "OpenAI is out of credit"
    assert calls == [("openai", "k-OPENAI_API_KEY")]
    assert s.unavailable_reason("openai") == "OpenAI is out of credit" and len(calls) == 1      # cached


def test_credit_balance_exhausted_is_out_of_credit_too(tmp_path):
    s, _ = _store(tmp_path, [BALANCE])
    assert s.unavailable_reason("openai") == "OpenAI is out of credit"


def test_a_rejected_key_reads_unavailable(tmp_path):
    s, _ = _store(tmp_path, [AUTH])
    assert s.unavailable_reason("openai") == "OpenAI rejected the key"


def test_a_working_key_is_available_and_probed_again_only_after_the_cache(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [OK, CREDIT], clock)
    assert s.unavailable_reason("openai") == "" and len(calls) == 1
    clock.t += vv.HEALTH_TTL_S - 1
    assert s.unavailable_reason("openai") == "" and len(calls) == 1
    clock.t += 2
    assert s.unavailable_reason("openai") == "OpenAI is out of credit" and len(calls) == 2


def test_a_rate_limit_or_a_network_blip_is_no_verdict(tmp_path):
    s, _ = _store(tmp_path, [RATE])
    assert s.unavailable_reason("openai") == ""
    s2, _ = _store(tmp_path / "b", [OSError("timed out")])
    (tmp_path / "b").mkdir()
    assert s2.unavailable_reason("openai") == ""


def test_a_live_failure_another_process_recorded_needs_no_probe(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [OK], clock)
    vv.record_failure("openai", 429, "insufficient_quota", path=tmp_path / "vendor-health.json", now=clock())
    assert s.unavailable_reason("openai") == "OpenAI is out of credit" and calls == []
    clock.t += vv.HEALTH_TTL_S + 1                                   # stale: asked again
    assert s.unavailable_reason("openai") == "" and len(calls) == 1


def test_the_picker_rows_and_set_agree_with_the_health_check(tmp_path):
    s, _ = _store(tmp_path, [CREDIT])
    row = next(r for r in s.state()["vendors"] if r["id"] == "openai")
    assert row["available"] is False and row["reason"] == "OpenAI is out of credit"
    try:
        s.set("openai", by="t")
        assert False, "a vendor that cannot serve is not selectable"
    except ValueError as e:
        assert "out of credit" in str(e)


def test_a_health_check_never_changes_the_stored_preference(tmp_path):
    (tmp_path / "v.json").write_text(json.dumps({"vendor": "openai"}))
    s, _ = _store(tmp_path, [CREDIT])
    assert s.unavailable_reason("openai") and s.get() == "openai"
    assert json.loads((tmp_path / "v.json").read_text())["vendor"] == "openai"


def test_vendors_with_no_probe_are_judged_by_their_keys_alone(tmp_path):
    s, calls = _store(tmp_path, [CREDIT])
    assert s.unavailable_reason("hume") == "" and s.unavailable_reason("elevenlabs") == "" and calls == []


def test_a_store_with_no_health_file_never_probes(tmp_path):
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "x")
    assert s.unavailable_reason("openai") == ""                      # tests and tools stay hermetic


def test_the_openai_probe_is_one_tiny_billable_request(monkeypatch):
    monkeypatch.setenv(vv.PROBE_ENV, "1")
    sent = {}

    def fake_post(url, headers, body, timeout):
        sent.update(url=url, headers=headers, body=json.loads(body), timeout=timeout)
        return OK
    monkeypatch.setattr(vv, "_http_post", fake_post)
    assert vv.probe_vendor("openai", "sk-test") == OK
    assert sent["url"].endswith("/v1/chat/completions") and sent["body"]["max_tokens"] == 1
    assert sent["headers"]["Authorization"] == "Bearer sk-test" and sent["timeout"] <= vv.PROBE_TIMEOUT_S


def test_tests_never_probe_and_the_live_store_reads_the_file_the_env_names(tmp_path, monkeypatch):
    assert vv.probe_vendor("openai", "sk") is None                  # conftest: ARTURO_VENDOR_PROBE=0
    hp = tmp_path / "h.json"
    monkeypatch.setenv(vv.HEALTH_ENV, str(hp))
    monkeypatch.setattr(vv._default, "creds", lambda k: "x")
    vv.record_failure("openai", 429, "insufficient_quota")
    assert vv.unavailable_reason("openai") == "OpenAI is out of credit" and json.loads(hp.read_text())["openai"]


def test_a_key_without_access_to_the_probe_model_is_no_verdict(tmp_path):
    # A project key kept to the realtime models gets 403 model_not_found from the chat probe: it still serves calls.
    no_model = (403, json.dumps({"error": {"code": "model_not_found",
                                           "message": "Project p does not have access to model gpt-4o-mini"}}))
    s, _ = _store(tmp_path, [no_model])
    assert s.unavailable_reason("openai") == ""
    assert vv.failure_reason("openai", 403, "{}") == ""                 # a bare 403 says nothing either
    assert vv.failure_reason("openai", 401, "{}") == "OpenAI rejected the key"


def test_a_probe_that_raises_is_asked_again_soon_not_on_every_poll(tmp_path):
    clock = Clock()
    s, calls = _store(tmp_path, [OSError("dns"), CREDIT], clock)
    assert s.unavailable_reason("openai") == "" and len(calls) == 1
    assert s.unavailable_reason("openai") == "" and len(calls) == 1         # no probe storm while it keeps failing
    clock.t += vv.PROBE_RETRY_S + 1
    assert s.unavailable_reason("openai") == "OpenAI is out of credit" and len(calls) == 2


def test_a_probe_error_never_overwrites_a_newer_call_failure(tmp_path):
    hp = tmp_path / "vendor-health.json"
    vv._write_health(hp, "openai", "OpenAI is out of credit", 10.0, "call")
    for source in ("probe", "probe-error"):                   # both started at t=5, before the call's failure
        vv._write_health(hp, "openai", "", 5.0, source, ttl=vv.PROBE_RETRY_S)
    assert json.loads(hp.read_text())["openai"]["reason"] == "OpenAI is out of credit"


# ---- reachability: Hume and ElevenLabs get a free GET probe (gm msg_3bbce67e: api.hume.ai answered 404 everywhere on
# 2027-01-01 while the keys-only check read Hume "available", so the relay fell back onto a dead vendor) ----
GONE = (404, "")


def _reach_store(tmp_path, answers, clock=None):
    calls = []

    def prober(vendor, key):
        calls.append(vendor)
        a = answers[vendor]
        if isinstance(a, Exception):
            raise a
        return a
    s = vv.VendorStore(path=tmp_path / "v.json", log_path=tmp_path / "v.log", creds=lambda k: "k-" + k,
                       health_path=tmp_path / "vendor-health.json", prober=prober, clock=clock or Clock())
    return s, calls


def test_a_vendor_whose_api_answers_404_reads_unreachable_and_is_cached(tmp_path):
    clock = Clock()
    s, calls = _reach_store(tmp_path, {"hume": GONE, "elevenlabs": (200, "{}")}, clock)
    assert s.unavailable_reason("hume") == "Hume is unreachable (HTTP 404)"
    assert s.unavailable_reason("elevenlabs") == ""
    assert s.unavailable_reason("hume") == "Hume is unreachable (HTTP 404)" and calls == ["hume", "elevenlabs"]
    clock.t += vv.HEALTH_TTL_S + 1
    assert s.unavailable_reason("hume") and calls.count("hume") == 2


def test_a_server_error_or_a_network_blip_on_the_reach_probe_is_no_verdict(tmp_path):
    s, _ = _reach_store(tmp_path, {"hume": (503, "upstream"), "elevenlabs": OSError("dns")})
    assert s.unavailable_reason("hume") == "" and s.unavailable_reason("elevenlabs") == ""


def test_an_elevenlabs_key_it_rejects_reads_unavailable(tmp_path):
    s, _ = _reach_store(tmp_path, {"elevenlabs": (401, json.dumps({"detail": {"status": "invalid_api_key"}}))})
    assert s.unavailable_reason("elevenlabs") == "ElevenLabs rejected the key"


def test_an_openai_404_is_still_no_verdict():
    assert vv.failure_reason("openai", 404, "") == ""           # e.g. the probe's model: says nothing about calls


def test_the_reach_probes_are_free_gets_with_the_vendor_key(monkeypatch):
    monkeypatch.setenv(vv.PROBE_ENV, "1")
    monkeypatch.setattr(vv, "_secret", lambda k: {"HUME_CONFIG_ID": "cfg-1"}.get(k, ""))
    sent = []

    def fake_get(url, headers, timeout):
        sent.append((url, headers, timeout))
        return (200, "{}")
    monkeypatch.setattr(vv, "_http_get", fake_get)
    assert vv.probe_vendor("hume", "hk") == (200, "") and vv.probe_vendor("elevenlabs", "ek") == (200, "")  # body dropped
    (hu, hh, ht), (eu, eh, et) = sent
    assert hu == "https://api.hume.ai/v0/evi/configs/cfg-1" and hh == {"X-Hume-Api-Key": "hk"}
    assert eu == "https://api.elevenlabs.io/v1/convai/agents?page_size=1" and eh == {"xi-api-key": "ek"}
    assert ht <= vv.PROBE_TIMEOUT_S and et <= vv.PROBE_TIMEOUT_S
    monkeypatch.setenv(vv.PROBE_ENV, "0")
    assert vv.probe_vendor("hume", "hk") is None and len(sent) == 2   # tests never probe


def test_a_key_scoped_away_from_the_probes_endpoint_is_no_verdict(tmp_path):
    # 2027-01-01: the live ElevenLabs key lacks user_read (401 "missing the permission") yet serves calls.
    scoped = (401, json.dumps({"detail": {"code": "unauthorized", "message":
                                          "The API key you used is missing the permission user_read to execute this operation."}}))
    s, _ = _reach_store(tmp_path, {"elevenlabs": scoped})
    assert s.unavailable_reason("elevenlabs") == ""


def test_a_reach_probes_success_or_server_error_body_is_never_read(monkeypatch, tmp_path):
    # codex r1 on #1054: a 200 listing whose text says "out of credit" (an agent's name) must not disable the vendor.
    monkeypatch.setenv(vv.PROBE_ENV, "1")
    monkeypatch.setattr(vv, "_secret", lambda k: "x")
    for status in (200, 503):
        monkeypatch.setattr(vv, "_http_get", lambda url, headers, timeout, s=status:
                            (s, json.dumps({"agents": [{"name": "out of credit invalid_api_key helper"}]})))
        for vendor in ("hume", "elevenlabs"):
            assert vv.failure_reason(vendor, *vv.probe_vendor(vendor, "k")) == ""


def test_an_openai_401_about_a_permission_still_rejects_the_key():
    body = json.dumps({"error": {"message": "You have insufficient permissions for this operation."}})
    assert vv.failure_reason("openai", 401, body) == "OpenAI rejected the key"
