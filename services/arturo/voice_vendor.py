"""Runtime voice-vendor preference (spec §4.1).

One JSON file, read PER CALL — never an env var read at boot — so a Settings flip takes effect on
the next conversation with no :5071 restart. Append-only audit log. A vendor is `allowed` only
when its credentials/config are present; set() refuses anything else (no silent fallback).
"""
import json
import os
import threading
import time
from pathlib import Path

import sys
# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402


ORCHESTRA_DIR = Path(os.environ.get("ORCHESTRA_DIR", _data_dir()))
DEFAULT_PATH = ORCHESTRA_DIR / "state/voice-vendor.json"
DEFAULT_LOG = ORCHESTRA_DIR / "state/voice-vendor.log"
DEFAULT_VENDOR = "elevenlabs"
HEALTH_ENV = "ARTURO_VENDOR_HEALTH_FILE"   # default <ORCHESTRA_DIR>/state/arturo/vendor-health.json
PROBE_ENV = "ARTURO_VENDOR_PROBE"          # "0": never probe (tests); a recorded live failure still counts


def health_path():
    """The shared health file, resolved per use (the env of the process that asks)."""
    p = os.environ.get(HEALTH_ENV)
    return Path(p) if p else Path(os.environ.get("ORCHESTRA_DIR") or ORCHESTRA_DIR) / "state/arturo/vendor-health.json"

REQUIRED = {
    "elevenlabs": ["ELEVENLABS_API_KEY"],
    "hume": [],                            # retired by Hume (RETIRED): no keys are read for it
    "openai": ["OPENAI_API_KEY"],          # GPT-Live: the relay speaks it (docs/ARTURO.md "GPT-Live")
}
# A vendor that no longer exists upstream: listed (so an app that has it stored sees why), never selectable, never a
# fallback, never probed. Hume retired its voice (EVI) and Octave TTS APIs on 2026-11-13 (dev.hume.ai/voice/changelog).
RETIRED = {"hume": "Retired by Hume on Nov 13, 2026"}
# The OLD `allowed` / `unavailable` fields stay exactly these two vendors: apps that predate `vendors`
# read them, and how they'd render an id they have never heard of is untested.
LEGACY = ("elevenlabs", "hume")

# Vendor picker display contract (gm msg_1935a92a): plain-English copy served to the apps, so a new
# vendor never needs an app build. Every vendor in REQUIRED has a row; a vendor without its keys is
# listed as unavailable with the reason, never hidden.
VENDOR_COPY = {
    "elevenlabs": {"title": "ElevenLabs", "subtitle": "Natural voice from ElevenLabs"},
    "hume": {"title": "Hume", "subtitle": "Expressive voice from Hume"},
    "openai": {"title": "GPT-Live", "subtitle": "OpenAI's live voice: listens while it talks"},
}


# ---- can the vendor actually serve? (a key that is PRESENT can still be out of credit) ----------------------------
# One id-only file every process shares: the last verdict per vendor, from a live failure a call met (native, relay)
# or from a cheap probe. A verdict is trusted for HEALTH_TTL_S, then asked again. Only credit / quota / key failures
# (and, for Hume / ElevenLabs, an API that answers 404)
# are verdicts; a rate limit or a network blip says nothing (the vendor stays available).
HEALTH_TTL_S = 600.0
# A verdict that says the vendor CANNOT serve is asked again after BAD_VERDICT_TTL_S: credits can land at any moment and
# the picker must follow within a minute (Shaw 2027-01-02: "a server side indication, not a hardwired blocker").
BAD_VERDICT_TTL_S = 60.0
# A Settings read (GET /ptt/vendor) re-asks a bad verdict at once, but at most this often per vendor (no probe storm).
RECHECK_MIN_S = 15.0
PROBE_RETRY_S = 60.0       # a probe that raised (timeout, DNS): no verdict, asked again after this, not on every poll
PROBE_TIMEOUT_S = 2.0   # native healthz waits at most 1.5 s for the check (then no verdict)
PROVIDER = {"openai": "OpenAI", "hume": "Hume", "elevenlabs": "ElevenLabs"}
_CREDIT_CODES = ("insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached", "zero_credits")
_AUTH_CODES = ("invalid_api_key", "account_deactivated")
OPENAI_PROBE_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_PROBE_MODEL = os.environ.get("ARTURO_VENDOR_PROBE_MODEL", "gpt-4o-mini")
# ElevenLabs: a free GET that needs the key. A 404 means the API is not there, so no call can start (2027-01-01:
# api.hume.ai answered 404 on every path while a keys-only check read Hume "available"; Hume had retired it).
ELEVENLABS_PROBE_URL = "https://api.elevenlabs.io/v1/convai/agents?page_size=1"   # calls are ConvAI: convai_read
REACH_PROBED = ("elevenlabs",)


def advisory(reason):
    """An out-of-credit verdict is ADVISORY: the vendor stays selectable with a note, and a call start still reads the
    verdict and falls back per call. Key rejected / unreachable / retired / missing key stay blocking."""
    return bool(reason) and str(reason).endswith(" is out of credit")


def advisory_note(vendor):
    name = PROVIDER.get(vendor, vendor)
    return f"{name} said it was out of credit. You can still pick it; a call falls back to another voice if it still is."


def failure_reason(vendor, status, body):
    """Plain words for a response that means the vendor cannot serve, else "" (ok, rate limit, or anything else)."""
    name = PROVIDER.get(vendor, vendor)
    blob = str(body or "").lower()
    if any(c in blob for c in _CREDIT_CODES) or "out of credit" in blob:
        return f"{name} is out of credit"
    if any(c in blob for c in _AUTH_CODES):
        return f"{name} rejected the key"
    # 401 is the key itself. A 403 (or a 401 about a model) can be the PROBE's model or scope only (a project key kept to
    # the realtime models): it says nothing about calls, so it is no verdict.
    # A reach probe's 401 about a missing permission is the probe's endpoint too (a key scoped to what calls need).
    scoped = vendor in REACH_PROBED and "permission" in blob
    if status == 401 and "model" not in blob and "scope" not in blob and not scoped:
        return f"{name} rejected the key"
    if status == 404 and vendor in REACH_PROBED:
        return f"{name} is unreachable (HTTP 404)"
    return ""


def _http_post(url, headers, body, timeout):
    """Transport seam (tests replace it): POST -> (status, body text)."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(4096).decode("utf-8", "replace")


def _http_get(url, headers, timeout):
    """Transport seam (tests replace it): GET -> (status, body text)."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(4096).decode("utf-8", "replace")


def probe_vendor(vendor, key):
    """OpenAI: one tiny billable request (a listing answers 200 even with no credit, so it proves nothing), one output
    token on the cheapest chat model. ElevenLabs: a free GET with the key (reachability + key only).
    (status, body) or None when this vendor has no probe."""
    if os.environ.get(PROBE_ENV, "1") == "0":
        return None
    if vendor in REACH_PROBED:
        got = _http_get(ELEVENLABS_PROBE_URL, {"xi-api-key": key}, PROBE_TIMEOUT_S)
        # Only a 4xx says anything. A success or a server error is no verdict, and its body is never read: a listing
        # can carry any words (an agent named "out of credit helper" must not disable the vendor).
        return got if 400 <= got[0] < 500 else (got[0], "")
    if vendor != "openai":
        return None
    body = json.dumps({"model": OPENAI_PROBE_MODEL, "messages": [{"role": "user", "content": "."}], "max_tokens": 1})
    return _http_post(OPENAI_PROBE_URL, {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                      body, PROBE_TIMEOUT_S)


def _read_health(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_health(path, vendor, reason, now, source, ttl=None):
    """One vendor's verdict, under a cross-process lock (a probe's "available" never overwrites a failure a call
    recorded between its read and its write), through a per-thread temp file. Never raises."""
    import fcntl
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(f"{path}.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                d = _read_health(path)
                old = d.get(vendor)
                if (source in ("probe", "probe-error") and not reason and isinstance(old, dict) and old.get("reason")
                        and old.get("source") == "call" and isinstance(old.get("at"), (int, float))
                        and old["at"] > now):
                    return                        # a call recorded a failure after this probe started: it stands
                e = {"reason": reason, "at": now, "source": source}
                if ttl is not None:
                    e["ttl"] = ttl
                d[vendor] = e
                tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(d))
                tmp.replace(path)
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
    except OSError:
        pass


def record_failure(vendor, status, body, path=None, now=None):
    """A live call met a failure (native / relay error event or HTTP answer): if it means the vendor cannot serve,
    every process reads it as unavailable for HEALTH_TTL_S. Returns the reason ("" = not a verdict, nothing kept)."""
    reason = failure_reason(vendor, status, body)
    if reason:
        _write_health(path or health_path(), vendor, reason, time.time() if now is None else now, "call")
    return reason


def _secret(k):
    try:
        for line in open(ORCHESTRA_DIR / ".env.secrets"):
            if line.startswith(k + "="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return os.environ.get(k, "")


def _fresh(e, now):
    """A stored verdict still to be trusted: younger than its ttl (HEALTH_TTL_S unless it carries a shorter one)."""
    if not isinstance(e, dict) or not isinstance(e.get("at"), (int, float)):
        return False
    ttl = (e.get("ttl") if isinstance(e.get("ttl"), (int, float))
           else BAD_VERDICT_TTL_S if e.get("reason") else HEALTH_TTL_S)
    return -5.0 <= now - e["at"] < ttl                   # a few seconds of clock skew between processes is fine


class VendorStore:
    def __init__(self, path=DEFAULT_PATH, log_path=DEFAULT_LOG, creds=_secret, health_path=None, prober=None,
                 clock=time.time):
        self.path = Path(path)
        self.log_path = Path(log_path)
        self.creds = creds
        self._lock = threading.Lock()
        # Whether a present key can serve: None = keys only (tests, tools). The live store reads the shared file.
        self.health_path = health_path if callable(health_path) else (Path(health_path) if health_path else None)
        self.prober = prober
        self.clock = clock
        self._probe_lock = threading.Lock()

    def _health(self, vendor, recheck=False):
        """"" or why this vendor cannot serve: a fresh verdict from the shared file, else one probe (one at a time;
        a good verdict is kept for HEALTH_TTL_S, a bad one for BAD_VERDICT_TTL_S, so a call start pays for at most one
        probe). recheck=True (a Settings read) re-asks a fresh BAD verdict now, at most every RECHECK_MIN_S per vendor."""
        if self.health_path is None:
            return ""
        hp = self.health_path() if callable(self.health_path) else self.health_path

        def trusted(e, now):
            if not _fresh(e, now):
                return False
            # A bad verdict at least RECHECK_MIN_S old is asked again for this read. The verdict's own time is the rate
            # limit, so it holds across processes and every poller.
            return not (recheck and e.get("reason") and self.prober is not None and now - e["at"] >= RECHECK_MIN_S)
        e = _read_health(hp).get(vendor)
        if trusted(e, self.clock()):
            return str(e.get("reason") or "")
        if self.prober is None:
            return ""
        # One probe at a time in this process too, and never waited on: a call start on another thread answers from
        # the stored verdict (or none) instead of sitting out that probe.
        if not self._probe_lock.acquire(blocking=False):
            e, now = _read_health(hp).get(vendor), self.clock()
            return str(e.get("reason") or "") if _fresh(e, now) else ""
        try:
            now = self.clock()
            e = _read_health(hp).get(vendor)                         # another thread may have probed meanwhile
            if trusted(e, now):
                return str(e.get("reason") or "")
            # One probe per vendor across ALL processes (relay + native): a non-blocking claim on a shared lock file.
            # Held by another process -> answer from the stored verdict (or none) and start no probe.
            import fcntl
            try:
                Path(hp).parent.mkdir(parents=True, exist_ok=True)
                claim = open(f"{hp}.probe-{vendor}.lock", "a")
            except OSError:                                        # no claim possible: never probe without one
                return str(e.get("reason") or "") if _fresh(e, now) else ""
            try:
                fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                claim.close()
                return str(e.get("reason") or "") if _fresh(e, now) else ""
            try:
                e = _read_health(hp).get(vendor)                     # another process may have just written one
                if trusted(e, now):
                    return str(e.get("reason") or "")
                keys = REQUIRED.get(vendor) or []
                try:
                    got = self.prober(vendor, self.creds(keys[0]) if keys else "")
                except Exception:  # noqa: BLE001 — a network blip is no verdict; asked again in PROBE_RETRY_S
                    _write_health(hp, vendor, "", now, "probe-error", ttl=PROBE_RETRY_S)
                    return ""
                if got is None:
                    return ""
                reason = failure_reason(vendor, *got)
                _write_health(hp, vendor, reason, now, "probe")
                return reason
            finally:
                claim.close()                                        # closing the file releases the flock
        finally:
            self._probe_lock.release()

    def _reason(self, vendor, un=None):
        """THE selectability predicate: "" = set() accepts it. Row `available` and set() both use
        this, so a row can never say selectable and then be refused. An advisory verdict (out of credit) never blocks."""
        if vendor not in REQUIRED:
            return f"unknown vendor {vendor!r}"
        un = self.unavailable() if un is None else un
        r = un.get(vendor, "")
        return "" if advisory(r) else r

    def vendors(self, un=None):
        """Rows to render. When present, a row's `available`/`reason` are authoritative; the old
        `allowed`/`unavailable` fields are for clients that predate `vendors`. Every field is a
        non-null value of its type; an EMPTY or whitespace-only title/subtitle/reason means ABSENT,
        exactly like null (an available row carries reason "", which is not a blocker)."""
        un = self.unavailable() if un is None else un
        out = []
        for vid in REQUIRED:
            copy = VENDOR_COPY.get(vid) or {"title": vid, "subtitle": ""}
            reason = self._reason(vid, un)
            # An advisory verdict rides the SUBTITLE: both apps show it under the option, and iOS disables any row
            # whose reason is non-blank, so `reason` stays "" and the row stays selectable.
            subtitle = advisory_note(vid) if advisory(un.get(vid, "")) else copy["subtitle"]
            out.append({"id": vid, "title": copy["title"], "subtitle": subtitle,
                        "available": not reason, "reason": reason})
        return out

    def _read(self):
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {"vendor": DEFAULT_VENDOR, "changed_at": None, "changed_by": None, "source": "default"}

    def get(self):
        v = self._read().get("vendor")
        return v if v in REQUIRED else DEFAULT_VENDOR

    def unavailable(self, recheck=False):
        out = {}
        for vendor, keys in REQUIRED.items():
            if vendor in RETIRED:
                out[vendor] = RETIRED[vendor]
                continue
            missing = [k for k in keys if not self.creds(k)]
            if missing:
                out[vendor] = "missing " + ", ".join(missing)
            else:
                why = self._health(vendor, recheck=recheck)
                if why:
                    out[vendor] = why
        return out

    def state(self, recheck=False):
        d = self._read()
        un = self.unavailable(recheck=recheck)
        blocking = {v: r for v, r in un.items() if not advisory(r)}      # old clients never grey an advisory verdict
        d["allowed"] = [v for v in LEGACY if v not in blocking]
        d["unavailable"] = {v: r for v, r in blocking.items() if v in LEGACY}
        d["vendors"] = self.vendors(un)
        return d

    def unavailable_reason(self, vendor):
        """Why a vendor can't be used right now, or "" if it's available (empty string so the
        relay's `if reason:` refuse-guard reads it directly). Used by the relay to refuse a
        stale-but-unavailable preference visibly at claim (spec §6 / grain-review S1)."""
        if vendor not in REQUIRED:
            return f"unknown vendor {vendor!r}"
        if vendor in RETIRED:
            return RETIRED[vendor]
        missing = [k for k in REQUIRED[vendor] if not self.creds(k)]
        if missing:
            return "missing " + ", ".join(missing)
        return self._health(vendor)                  # only this vendor: a call start never probes another one

    def set(self, vendor, by="unknown", source="api", device=None):
        if vendor not in REQUIRED:
            raise ValueError(f"unknown vendor {vendor!r}; allowed: {sorted(REQUIRED)}")
        reason = self._reason(vendor)
        if reason:
            raise ValueError(f"vendor {vendor!r} unavailable: {reason}")
        st = {"vendor": vendor, "changed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "changed_by": by, "source": source}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(st))
            tmp.replace(self.path)
            with open(self.log_path, "a") as f:
                f.write(json.dumps({**st, "device": device}) + "\n")   # audit: who, how, which device
        return st


_default = VendorStore(health_path=health_path, prober=probe_vendor)


def get_vendor():
    return _default.get()


def state(recheck=False):
    return _default.state(recheck=recheck)


def unavailable_reason(vendor):
    return _default.unavailable_reason(vendor)


def set_vendor(vendor, by="unknown", source="api", device=None):
    return _default.set(vendor, by=by, source=source, device=device)
