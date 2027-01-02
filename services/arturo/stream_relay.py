"""v2/(b) socket-holder relay — the server half of the Watch-Arturo live conversation
(ARCHITECTURE-B.md frozen @ sha256 85c97fdee64a; DEC-1788843712854271 CONSENSUS_REACHED;
gm RED-first authorization msg_ad043c03).

The proxy holds EL's Conversational-AI WebSocket per conversation_id (the SAME agent the
phone uses — brain parity via its custom-LLM callback into :5071) and the watch is a thin
audio relay. This module owns: the per-conversation SocketHolder threads, the bounded
registry (REJECT-NEW cap + idle-TTL), the downlink EventBuffer (SSE + long-poll cursor),
uplink backpressure across EL reconnects (reconnecting event, never a silent drop), the
watch surface registry (relay knowledge beats active-surface inference), server-driven
finalize on relay close, our-side replay across EL reconnects (fresh socket = fresh EL
session — probe-corroborated), and the operator-directed option-2 live-partials fork.

INERT unless ARTURO_STREAM_RELAY=1; partials additionally behind ARTURO_STREAM_PARTIALS=1.
Nothing here writes CallJournals — the exactly-one journal per conversation is created by
the EL custom-LLM callback path (chat_completions), a locked gm gate criterion.
"""
import base64
import hmac
import json
import math
import logging
import os
import re
import secrets
import threading
import time
import urllib.request
from pathlib import Path

from services.arturo import hume_audio, openai_live, partials_ledger, ptt_stream, voice_vendor
from services.arturo.voice_vendor import _secret

import sys
# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402


log = logging.getLogger("arturo-stream-relay")

FLAG = "ARTURO_STREAM_RELAY"
PARTIALS_FLAG = "ARTURO_STREAM_PARTIALS"
EL_AGENT_ID = "agent_9001kzmyj4jwe3m8xk2a2s5vn3ac"      # SAME agent as the phone (brain parity)
BYTES_PER_S = 32000                                     # s16le 16k mono
ORCHESTRA_DIR = Path(os.environ.get("ORCHESTRA_DIR", _data_dir()))
HUME_MAX_SESSION_S = 1800        # Hume EVI hard-caps a chat session; we resume proactively
HUME_RESUME_MARGIN_S = 60        # retire+resume this long BEFORE the cap so audio never hard-drops
IDLE_CLOSE_FLAG = "ARTURO_STREAM_IDLE_CLOSE"   # default OFF; only meaningful under STREAM_RELAY=1
IDLE_CLOSE_S_DEFAULT = 45.0      # DECIDED: protects the operator's 20-30s thinking pauses; env-tunable
VAD_RMS_FLOOR_DEFAULT = 500.0    # speech-vs-room-noise threshold (int16 RMS); tune on-wrist
MUTE_RMS_FLOOR = 30.0            # below this = gated zero-fill / dead mic, resets the soft window
SOFT_REOPEN_S_DEFAULT = 1.5      # I2 deafness guard: sustained above-mute audio reopens


SPEAKING_FLAG = "ARTURO_STREAM_SPEAKING"       # default OFF => downlink byte-identical
# speaking-end debounce; ctor- and env-tunable. 400 flapped on real Hume pacing (ios
# msg_cb3a8769: inter-chunk gaps ~1s => 94 true edges in 6 min); 1500 covers it — a ~1.5s
# trailing 'speaking' is the right trade for an echo gate (over-hold beats flap).
SPEAK_IDLE_MS = int(os.environ.get("ARTURO_SPEAK_IDLE_MS", "1500"))
# Env-overridable (gm msg_913187bd): tunable mid-incident + bite-provable without code edits.
FRAMED_STORM_STREAK = int(os.environ.get("ARTURO_FRAMED_STORM_STREAK", "3"))
                                               # consecutive in-grace framed deaths => cooldown
FRAMELESS_GRACE_S = float(os.environ.get("ARTURO_FRAMELESS_GRACE_S", "2.0"))
                                               # a socket dying frameless inside this window
                                               # counts as a CONNECT FAILURE (storm-breaker)
# A repeat/superset Hume user-final is the SAME utterance while Arturo has not started a turn since the previous
# final (gm msg_1fb3f0ee). The old fixed 6 s window split slow re-finals (19/82 measured were >6 s) into two
# bubbles, and absorbed the operator's quick "yes" to Arturo's question as a duplicate. The boundary is Arturo's turn.
UPLINK_TAP_FLAG = "ARTURO_UPLINK_TAP"          # diagnostic: raw uplink capture, default OFF
UPLINK_TAP_MAX_BYTES = 10 * 1024 * 1024        # per-conversation cap (~5.5 min of 16k s16le)


PRIVATE_HOOK = None          # the proxy's own registry check (cid -> bool), set by arturo-proxy; the marker is shared


def relay_private(conversation_id):
    """A call that is private (private_scope.py): this process's registry, or the id-only marker another process
    (the gateway on a private app's frame, the native server) wrote. Checked at most once a second per call; once
    private, always private. A failed check reads as private (fail closed: words dropped, never written)."""
    now = time.monotonic()
    hit = _TAP_CHECKED.get(conversation_id)
    if hit is not None and (hit[1] or now - hit[0] < 1.0):
        return hit[1]
    try:
        from services.arturo import private_scope as _ps
        private = bool((PRIVATE_HOOK is not None and PRIVATE_HOOK(str(conversation_id)))
                       or _ps.call_marked([str(conversation_id), _ps.journal_id(conversation_id)]))
    except Exception:  # noqa: BLE001 - never break the uplink
        private = True
    _TAP_CHECKED[conversation_id] = (now, private)
    return private


def said(conversation_id, text, n=60):
    """What a log line may show of words said on a call: the first n characters, or nothing on a private call."""
    if relay_private(conversation_id):
        return "[private]"
    return repr((text or "")[:n])


def _private_tap_block(conversation_id):
    private = relay_private(conversation_id)
    if private:
        drop_uplink_tap(conversation_id)
    return private


_TAP_CHECKED = {}


def _uplink_tap(conversation_id, pcm):
    """Diagnostic tap (ios msg_58d8b8af): append the raw uplink PCM exactly as it arrived —
    vendor-independent, BEFORE any gating — to state/uplink-tap/<cid>.pcm so a wrist-audio
    problem (silence holes from a client gate flap vs low level) is diagnosable server-side
    and the identical bytes are replayable. NEVER raises: a tap failure is invisible."""
    try:
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(conversation_id))[:120]
        d = ORCHESTRA_DIR / "state" / "uplink-tap"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{safe}.pcm"
        if p.exists() and p.stat().st_size >= UPLINK_TAP_MAX_BYTES:
            return
        with open(p, "ab") as f:
            f.write(pcm)
    except Exception:
        pass


def _tap_path(conversation_id):
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(conversation_id))[:120]
    return ORCHESTRA_DIR / "state" / "uplink-tap" / f"{safe}.pcm"


def drop_uplink_tap(conversation_id):
    """A call that turned private (private_scope.py): its raw audio goes, and no more is kept."""
    _NO_TAP.add(str(conversation_id))
    try:
        _tap_path(conversation_id).unlink(missing_ok=True)
    except OSError:
        pass


_NO_TAP = set()                                  # conversations whose uplink is never tapped (private calls)


def idle_close_enabled():
    return os.environ.get(IDLE_CLOSE_FLAG, "") == "1"


def speaking_enabled():
    return os.environ.get(SPEAKING_FLAG, "") == "1"


def agent_text_enabled():
    # Hume reply-text streaming to the watch (ios msg_0864f940, contract (a) msg_57c21e6c).
    # Default OFF: pre-218 clients would STACK rows on the partial emissions, so the flag
    # arms only at the coordinated respawn after ios's watch>=218-on-wrist word + gm gate.
    return os.environ.get("ARTURO_STREAM_AGENT_TEXT", "") == "1"


def _rms(pcm):
    """int16 RMS of an uplink chunk (server-VAD reopen gate)."""
    import numpy as np
    n = len(pcm) // 2 * 2
    if n == 0:
        return 0.0
    x = np.frombuffer(pcm[:n], "<i2").astype(np.float32)
    return float(np.sqrt(np.mean(x * x)))


def enabled():
    return os.environ.get(FLAG, "") == "1"


def partials_enabled():
    return os.environ.get(PARTIALS_FLAG, "") == "1"


def _el_api_key():
    try:
        for line in open(ORCHESTRA_DIR / ".env.secrets"):
            if line.startswith("ELEVENLABS_API_KEY="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return os.environ.get("ELEVENLABS_API_KEY", "")


def _el_sock(ws):
    """Wrap a websocket-client connection, SURFACING the close code+reason in the raised
    exception (ios msg_2c5d8d9c: EL was closing 3000 [quota_exceeded] and the bare
    ConnectionClosed hid it — the storm's cause was invisible until a manual probe)."""
    import websocket

    class _Sock:
        def send(self, payload):
            ws.send(payload)

        def recv(self):
            op, data = ws.recv_data(control_frame=False)
            if op == websocket.ABNF.OPCODE_CLOSE:
                payload = getattr(data, "data", data) or b""
                code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 0
                reason = payload[2:].decode("utf-8", "replace") if len(payload) > 2 else ""
                try:
                    ws.close()
                except Exception:
                    pass
                raise RuntimeError(f"el socket closed: code {code} {reason}".strip())
            return data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else data

        def close(self):
            try:
                ws.close()
            except Exception:
                pass
    return _Sock()


def _default_socket_factory(conversation_id):
    """Real EL Conv-AI socket (probe-verified wire format: {'user_audio_chunk': b64} up;
    typed events down; ping requires pong)."""
    import websocket  # websocket-client: sync, thread-friendly
    key = _el_api_key()
    signed = _el_signed_url(key)
    # The signed URL carries its own signature: the key header rides only the plain fallback. No redirect is
    # followed on either dial (websocket-client would replay the headers to wherever it points, even ws://).
    url, header = ((signed, {}) if signed else
                   (f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id={EL_AGENT_ID}", {"xi-api-key": key}))
    ws = websocket.create_connection(url, header=header, timeout=30, redirect_limit=0)
    status = ws.getstatus() if hasattr(ws, "getstatus") else 101
    if status != 101:                    # a 30x with redirects off still "connects": only an upgrade is a session
        try:
            ws.close()
        finally:
            raise ConnectionError(f"el socket handshake status {status} (not an upgrade)")
    ws.settimeout(None)   # same latent read-timeout class as hume (EL's ~20s pings mask it)
    init = _el_client_data(conversation_id)
    if init is not None:
        ws.send(json.dumps(init))
    return _el_sock(ws)


def _el_client_data(conversation_id):
    """ARTURO_RELAY_CLM_ID=1: hand ElevenLabs OUR call id at session start. EL's custom-LLM callbacks carry
    no conversation id of their own (see sole_live), so this is what lets each callback name its call: EL
    passes custom_llm_extra_body to the custom LLM as `elevenlabs_extra_body` (the agent must allow the
    custom_llm_extra_body override). The agent is open to any client, so the id travels with a per-call
    token only this process mints; the proxy believes the id only with it (RelayManager.verify_clm).
    Off by default: nothing new is sent."""
    if os.environ.get("ARTURO_RELAY_CLM_ID", "0") != "1" or not conversation_id:
        return None
    token = clm_token_for(str(conversation_id))
    if token is None:                    # not a call this relay created, or already ended: name nothing
        return None
    return {"type": "conversation_initiation_client_data",
            "custom_llm_extra_body": {"conversation_id": str(conversation_id), "call_token": token}}


# One random token per relay call (our call id -> token), minted when RelayManager CREATES the call (the
# gateway-authenticated first chunk, under the relay lock), only READ when an EL socket opens, so a reconnect
# reuses it and a socket that completes after end() finds none; dropped at end(). No expiry and no eviction: a
# live call never loses its token, and the table lives exactly as long as the relay's own call records.
_CLM_TOKENS = {}
_CLM_LOCK = threading.Lock()


def mint_clm_token(conversation_id):
    with _CLM_LOCK:
        tok = _CLM_TOKENS[conversation_id] = secrets.token_urlsafe(24)
        return tok


def clm_token_for(conversation_id):
    with _CLM_LOCK:
        return _CLM_TOKENS.get(conversation_id)


def clm_token_ok(conversation_id, token):
    if not conversation_id or not isinstance(token, str) or not token or not token.isascii():
        return False
    with _CLM_LOCK:
        mine = _CLM_TOKENS.get(conversation_id)
    return mine is not None and hmac.compare_digest(mine, token)


def drop_clm_token(conversation_id):
    with _CLM_LOCK:
        _CLM_TOKENS.pop(conversation_id, None)
_EL_SIGNED_PREFIX = "wss://api.elevenlabs.io/v1/convai/conversation?"


_EL_SIGNED_DEADLINE_S = 10.0
_EL_SIGNED_INFLIGHT = threading.BoundedSemaphore(2)   # abandoned slow fetches can never pile up threads


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):   # the key header must never follow a redirect anywhere
        return None


def _el_signed_url(key):
    """A per-session signed URL, so the agent can require auth (platform auth on refuses a plain agent_id socket
    even with the key header). The fetch never follows a redirect (the key header would go with it) and has ONE
    overall deadline (a slow-drip reply cannot hold the call). None on any failure or a URL that is not
    ElevenLabs': the caller then dials the plain URL + key header, which works only while the agent is open."""
    import urllib.parse
    import urllib.request
    box = {}

    if not _EL_SIGNED_INFLIGHT.acquire(blocking=False):
        log.warning("EL signed URL: earlier fetches still stuck; dialing the plain URL")
        return None

    def fetch():
        try:
            req = urllib.request.Request(
                "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url?"
                + urllib.parse.urlencode({"agent_id": EL_AGENT_ID}), headers={"xi-api-key": key})
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(req, timeout=_EL_SIGNED_DEADLINE_S) as r:
                if getattr(r, "status", 200) != 200:
                    raise OSError(f"HTTP {getattr(r, 'status', '?')}")
                box["url"] = json.loads(r.read(65536).decode("utf-8")).get("signed_url")
        except Exception as e:  # noqa: BLE001
            box["err"] = type(e).__name__
        finally:
            _EL_SIGNED_INFLIGHT.release()

    t = threading.Thread(target=fetch, name="el-signed-url", daemon=True)
    try:
        t.start()
    except Exception as e:  # noqa: BLE001 - e.g. "can't start new thread"
        _EL_SIGNED_INFLIGHT.release()
        log.warning(f"EL signed URL: worker did not start ({type(e).__name__}); dialing the plain URL")
        return None
    t.join(_EL_SIGNED_DEADLINE_S)
    if t.is_alive() or "err" in box:
        log.warning(f"EL signed URL fetch failed ({box.get('err', 'deadline')}); dialing the plain URL")
        return None
    url = box.get("url")
    if not isinstance(url, str) or not url.startswith(_EL_SIGNED_PREFIX):
        log.warning("EL signed URL not an ElevenLabs conversation URL; dialing the plain URL")
        return None
    return url


def hume_socket_factory(conversation_id, resumed_chat_group_id=None, agent=None):
    """Real Hume EVI socket (spec §4.2). verbose_transcription=true is what makes Hume emit
    interim user_message frames (our native-partials replacement for the Scribe fork).
    HUME_CONFIG_VERSION comes from .env.secrets — pinned, never hardcoded."""
    import urllib.parse
    import websocket
    params = {
        "config_id": _secret("HUME_CONFIG_ID"),
        "config_version": _secret("HUME_CONFIG_VERSION"),
        "verbose_transcription": "true",
    }
    if resumed_chat_group_id:
        params["resumed_chat_group_id"] = resumed_chat_group_id
    ws = websocket.create_connection(
        "wss://api.hume.ai/v0/evi/chat?" + urllib.parse.urlencode(params),
        header={"X-Hume-Api-Key": _secret("HUME_API_KEY")}, timeout=30)
    # timeout=30 is the HANDSHAKE guard ONLY — it doubles as the socket READ timeout, and
    # Hume sends NO frames while the user is quiet (no pings), so a blocking recv() raised
    # WebSocketTimeoutException every 30s and the reader retired into a fresh chat (the
    # 33.6s/30.1s chat lifetimes on the operator's call — ios msg_fd94e988). Clear it after connect.
    ws.settimeout(None)
    # session_settings MUST be the FIRST uplink frame (on-wrist RED msg_b6ec3388, proven 4
    # ways): without the audio declaration Hume never treats our 16k PCM as speech (deaf
    # after greeting); custom_session_id keys the CLM callback to OUR cid (T8 attribution);
    # language_model_api_key is the CLM bearer (401 without it).
    settings = {
        "type": "session_settings",
        "audio": {"encoding": "linear16", "sample_rate": 16000, "channels": 1},
        "custom_session_id": conversation_id,
        "language_model_api_key": _secret("CUSTOM_LLM_BEARER"),
    }
    # the operator's voice picker (contract msg_f5b57c9d): the runtime voice pref rides
    # session_settings.voice_id per connect — no config re-pin, no restart per pick.
    # Absent pref => the pinned config's default voice governs.
    from services.arturo import voice_choice as _voice_choice
    _vid = None
    if agent:
        try:
            _vid = _voice_choice.get_voice("hume", agent)  # the agent's own voice, else the install's
        except ValueError:
            _vid = None
    _vid = _vid or _voice_choice.get_voice("hume")         # Arturo's own calls: the install's voice, as before
    if _vid:
        settings["voice_id"] = _vid
    ws.send(json.dumps(settings))

    class _Sock:
        def send(self, payload):
            ws.send(payload)
        def recv(self):
            return ws.recv()
        def close(self):
            try:
                ws.close()
            except Exception:
                pass
    return _Sock()


# --- GPT-Live ("openai"; docs/ARTURO.md "GPT-Live") ---
OPENAI_REPLY_MIN_S = 1.5      # Arturo speaking this long before a barge-in = he was replying, not greeting
OPENAI_USER_QUIET_S = 0.8     # the caller silent this long = their interrupting line has ended
OPENAI_HOLD_QUIET_S = 0.5     # after a barge-in, Arturo's audio is held until the caller has been quiet this long
OPENAI_OVERLAP_MAX_WORDS = 6  # Arturo speaking while the caller talks: a backchannel ("mm-hmm", "oh, okay") plays...
OPENAI_OVERLAP_MAX_S = 3.0    # ...up to this much SPEECH (pauses and the span's tail not counted); past it he is
                              # talking over them, and is cut
OPENAI_CALLER_TALKING_S = 0.4 # caller speech energy this recent...
OPENAI_CALLER_WORDS_S = 1.5   # ...and their words this recent = they are mid-line
OPENAI_TEXT_LEAD_S = 0.8      # his words arrive up to this far ahead of their audio
OPENAI_USER_TURN_GAP_S = 0.3  # the caller silent this long when Arturo starts = their turn has ended
OPENAI_SPEAK_GAP_S = 1.2       # the caller quiet this long before Arturo volunteers anything (never over them)
OPENAI_SPEAK_WAIT_S = 20.0     # how long a volunteered line waits for a pause before it is said anyway
OPENAI_CALL_CAP_S = openai_live.CALL_CAP_S          # per-call cap (gm: 20 min); the daily cap is voice_usage
OPENAI_CALL_WARN_S = openai_live.CALL_WARN_S
AGENT_CALL_TOUCH_S = 10.0      # an agent call's live marker is refreshed this often (agent_call.CALL_MARK_TOUCH_S)
OPENAI_SPAN_TAIL_S = 0.8        # seconds of non-speech AUDIO (not wall clock) that close an Arturo speech span
# Agent calls (services/arturo/agent_call.py): the agent's own session answers EVERY line and GPT-Live is
# only its voice. GPT-Live answered every turn itself instead of delegating, so the relay decides: each caller line goes
# to the agent once the caller is quiet, and a GPT-Live utterance is heard only when it is the greeting or reads out the
# next sentence the agent sent (its words open with that sentence's). Everything else it says is muted at the source.
AGENT_CHAT_POLL_S = 0.3       # voice mode: how often the agent's own chat is read for what to mirror into the call
AGENT_FORCE_QUIET_S = 0.8      # the caller quiet this long = their line is over: it goes to the agent
AGENT_MATCH_WORDS = 3          # the words of an utterance compared with the agent's next sentence
AGENT_LEAD_WORDS = 2           # a read-out may open with this many words of its own ("Okay, so ...")
AGENT_SHORT_WORDS = 4          # a sentence shorter than this ("One sec.") must open the utterance, and be recent:
AGENT_SHORT_FRESH_S = 15.0     # GPT-Live's own "Sure, let me check..." must never pass for the agent's ack
AGENT_LEAD_FILLERS = frozenset({"okay", "ok", "so", "sure", "alright", "right", "well", "um", "uh", "yeah", "yes",
                                "and", "now", "here's", "here", "oh"})   # the only words a read-out may open with
AGENT_HOLD_MAX_S = 0.6         # its audio held this long while that is decided (the words lead the audio by ~0.2 s)
AGENT_SAID_TTL_S = 90.0        # an agent sentence never read out is forgotten after this
_WORD_RE = re.compile(r"[a-z0-9']+")


def _words(text):
    return _WORD_RE.findall((text or "").lower().replace("\u2019", "'"))


def _sentences(text):
    return [p for p in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if p.strip()]


def _opens_with(words, target, n):
    """The utterance's first words are the sentence's (one slip in three allowed: the voice may say "One second" for
    "One sec")."""
    a, b = words[:n], target[:n]
    if len(a) < len(b):
        return False
    hits = sum(1 for x, y in zip(a, b) if x == y)
    return hits >= len(b) - (1 if len(b) >= 3 else 0)
SUPERSEDE_VENDORS = ("hume", "openai")              # vendors whose CLM requests feed SUPERSEDE / ASYNC-HOLD
# A NEW conversation whose chosen vendor cannot serve (no credit, key rejected, refused live, over its cap) runs on the
# next one that can, for THIS call only: the stored preference is never changed. One spoken line says so (Hume), the
# app gets a vendor_fallback event, and a miss row is filed. (Hume is not in it: Hume retired its voice API, 2026-11-13.)
FALLBACK_ORDER = ("elevenlabs",)
MISSES_ENV = "ARTURO_MISSES_FILE"                    # default <ORCHESTRA_DIR>/state/arturo-misses.jsonl (native's too)
FALLBACK_SAY_FOR_S = 20.0


from services.arturo.call_journal import is_probe_call  # noqa: E402 — a tagged test claim: its miss rows say probe


def _record_vendor_miss(cid, chosen, used, why):
    path = Path(os.environ.get(MISSES_ENV) or Path(os.environ.get("ORCHESTRA_DIR") or ORCHESTRA_DIR)
                / "state" / "arturo-misses.jsonl")
    row = {"ts": time.time(), "call_id": str(cid), "ask": "", "what_ran": [], "outcome": "vendor_fallback",
           "why": f"{chosen} unavailable ({why}); this call used {used}", "fix_owner": None, "filed_by": "relay"}
    if is_probe_call(cid):
        row["probe"] = True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning(f"relay {cid}: vendor-fallback miss row not written: {type(e).__name__}")
_ACK_RE = re.compile(r"\b(i'?m on it|on it|done|sent|i'?ve (sent|started|messaged|checked|done))\b", re.I)


def _encode_uplink(vendor, pcm):
    """One place that knows each vendor's uplink audio frame."""
    if vendor == "openai":
        return openai_live.encode_uplink(pcm)
    b64 = base64.b64encode(pcm).decode()
    if vendor == "hume":
        return json.dumps({"type": "audio_input", "data": b64})
    return json.dumps({"user_audio_chunk": b64})


def _default_scribe(pcm):
    """Option-2 partials transcription: EL scribe_v1 over the growing turn buffer (raw PCM is
    wrapped in a minimal WAV header so scribe detects the format)."""
    import struct
    import importlib.util
    hdr = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
           struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16) +
           b"data" + struct.pack("<I", len(pcm)))
    spec = importlib.util.spec_from_file_location(
        "arturo_proxy_scribe", str(Path(__file__).parent / "arturo-proxy.py"))
    # NOTE: we deliberately do NOT import the proxy here (heavy). The scribe HTTP call is
    # inlined with the same shape as _ptt_stt_elevenlabs to stay import-light.
    import uuid
    import urllib.request
    import urllib.error
    key = _el_api_key()
    boundary = "----arturo-partial-" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"model_id\"\r\n\r\nscribe_v1\r\n".encode()
            + (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"turn.wav\"\r\n"
               f"Content-Type: audio/wav\r\n\r\n").encode() + hdr + pcm + b"\r\n"
            + f"--{boundary}--\r\n".encode())
    req = urllib.request.Request("https://api.elevenlabs.io/v1/speech-to-text", data=body,
                                 headers={"xi-api-key": key,
                                          "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return (json.loads(r.read()).get("text") or "").strip()


class _Holder:
    """One live conversation: EL socket + reader thread + reconnect + partials fork."""

    def __init__(self, conversation_id, manager, vendor="elevenlabs", agent=None):
        self.cid = conversation_id
        self.m = manager
        self.vendor = vendor
        self.agent = agent            # the agent the call is with (its own voice); None: Arturo's own call
        # The agent's OWN session takes this call's turns (services/arturo/agent_call.py): GPT-Live, an agent, its
        # switch on and the seat streaming. Decided once, at the call's first chunk; off: the call runs as before.
        # agent_voice (the default "voice" mode): GPT-Live answers AS the agent, naturally, with its recent
        # conversation; delegated turns go to our CLM as on Arturo's calls, and work is commissioned into the agent's
        # session from there. agent_mode is the "forced" mode only. Neither: Arturo's own call.
        self.agent_mode = False
        self.agent_voice = False
        ac = getattr(manager, "agent_calls", None)
        if agent and vendor == "openai" and ac is not None:
            try:
                if ac.enabled(agent):
                    forced = getattr(ac, "mode", lambda _a: "forced")(agent) == "forced"
                    self.agent_mode, self.agent_voice = forced, not forced
            except Exception as e:  # noqa: BLE001 — an unreadable switch: the call runs as before
                log.warning(f"relay {conversation_id}: agent-call switch unreadable for {agent}: {e!r}")
        self._call_touched = 0.0
        if self.agent_mode or self.agent_voice:
            ac.mark_call(agent, conversation_id)   # its supervisor neither rotates nor restarts while it is live
        # voice mode: the agent's recent conversation, read and scrubbed ONCE (a reconnect reuses it; it goes to OpenAI)
        self._agent_context = ""
        self._chat_watch = None       # voice mode: the agent's own chat mirrored into the call (_agent_chat_watch)
        self._voice_turns = {}        # voice mode: requests said on the call and handed to the session (key -> count)
        if self.agent_voice:
            try:
                self._agent_context = manager.scrub(ac.voice_context(agent) or "")
            except Exception as e:  # noqa: BLE001 — the call runs without it
                log.warning(f"relay {conversation_id}: agent context unreadable for {agent}: {e!r}")
        self.sock = None
        self.gate = ptt_stream.UplinkGate()
        self.turn_pcm = ptt_stream.TurnPcmBuffer()
        self._down = hume_audio.Downsampler()   # downlink FIR: state carries across audio_output chunks
        # GPT-Live state (vendor "openai")
        self._oa_user = ""            # user words since the last turn boundary (input_transcript deltas)
        self._oa_out = ""             # Arturo's words in the current speech span (output_transcript deltas)
        self._oa_out_started = False
        self._oa_span_open = False    # an Arturo SPEECH span is open (energy, never frame arrival)
        self._oa_quiet_s = 0.0        # non-speech audio seconds since the last speech frame
        self._oa_barged = False
        self._oa_hold = False         # False | "talkover" (his run-on after a barge-in: dropped) | "paused" (it stopped)
        self._oa_hold_quiet = 0.0     # non-speech seconds of the held run-on: a pause ends it
        self._oa_over = None          # an utterance he began while the caller talks: {"audio_s"}, capped
        self._oa_held = []            # (arrived, words) held back with the run-on: shown if their audio plays
        self._uplink_speech_ts = 0.0  # last speech-energy uplink frame (energy only; transcripts lag)
        self._oa_hist = []            # this call's turns, sent to our CLM on each delegation
        self._oa_answer = None        # the latest delegated answer sent and not yet heard in full
        self._oa_early = None         # (line, turn): the caller's line shown final when Arturo began replying
        self._oa_spans = 0            # Arturo speech spans so far: the first is the greeting
        self._oa_echo_pending = 0     # spoken read-outs sent (speak()) whose span has not started yet
        self._oa_span_echo = False    # this span reads out something the thread already holds: not a new line
        # Agent calls: which GPT-Live utterance is heard (AGENT_* above). None: between utterances; "pending": its first
        # words are being compared (its events held); "agent": heard (normal path); "muted": dropped at the source.
        self._oa_gate = None
        self._oa_gate_ev = []         # the held utterance's events, in order
        self._oa_gate_t0 = 0.0
        self._oa_gate_quiet = 0.0     # a muted utterance's non-speech audio so far (its end, like a span's tail)
        self._oa_said = []            # the agent's sentences sent and not yet read out: [(sent_at, words)]
        self._oa_heard_caller = False
        self._oa_force_timer = None
        self._oa_warned = False
        self._oa_capped = False
        self.oa_nondelegated = 0
        self.partials = None
        # The Scribe partials fork is EL-only: Hume ships native interim user_messages
        # (verbose_transcription), so the O(T^2) re-STT fork stays forced OFF for hume.
        if manager.partials_enabled and vendor == "elevenlabs":
            self.partials = _partials_engine(manager, self.cid)
        self._lock = threading.Lock()
        self._closed = False
        self._reconnecting = False
        self._turn_no = 1         # advances per vendor final; matches the partials engine's counter
        self._last_connect_fail = 0.0   # feed-path handshake cooldown (rate-limit self-defense)
        self._connected_at = 0.0  # storm-breaker: when the current socket connected
        self._got_frame = False   # storm-breaker: did the current socket deliver ANY frame
        self._fast_death_streak = 0  # consecutive socket_down deaths inside the grace window
        self._frameless_fail = False    # last death was open-then-frameless: cooldown gates
                                        # the RECONNECT path too (else 2-3 connects/s storm)
        self._credit_alerted = False    # one visible credit beat per outage, not per retry
        self._agent_output_seen = False  # hume: gates barge_in (greeting-clip guard)
        self._last_final_norm = ""       # hume: the previous user-final, for repeat/superset re-finals
        self._last_final_ts = 0.0
        self._last_final_agent_turn = 0  # hume: Arturo's turn counter when that final arrived
        self._rev = 0             # hume: interim revision counter within the current turn
        self._agent_buf = []      # hume: assistant_message segments awaiting assistant_end
        self._span_t0 = None      # AUDIO-SPAN (gm msg_f0356ea9): first audio_output of the turn
        self._span_pcm = 0        # 16k mono int16 bytes forwarded this turn -> playback seconds
        # VOICE-RESULTS gates (gm msg_b0b4228c): when did the operator last make speech, until when is
        # Arturo's forwarded audio still playing, and is a reply to his last final still due.
        self._last_user_ts = 0.0
        self._play_until = 0.0
        self._awaiting_reply = False
        self._last_agent_audio_ts = 0.0   # SUPERSEDE truth check: did the operator actually hear a reply
        self._rec = None          # HUME-RECOVERY: latest streamed reply awaiting proof Hume spoke it
        self._rec_lock = threading.Lock()
        self._req_q = {}          # SUPERSEDE: CLM request t0 -> normalized user text (recent only)
        self._latest_req = None   # (t0, normalized text, Arturo audio ts when noted) of the newest request
        # TURN-LATENCY (ios-watch-dev msg_b22a71d8, log-only): the operator's final at the relay ->
        # Arturo's first reply text / first reply audio. This, not generate(), is what he hears.
        self._final_at = None
        self._final_text_logged = False
        self.poll_lags = []       # POLL-LAG: oldest-event age per audio-carrying poll
        self._agent_turn = 0      # hume: assistant-turn counter for streamed agent_response
        self.ar_partials = 0      # by-effect proof (ios msg_3a5b4d4b): counted at end()
        self.ar_finals = 0
        self.chat_group_id = None  # hume: learned from chat_metadata; keys proactive resume
        self._gen = 0             # bumps on every socket retirement; stale timers check it
        self._timers = []         # armed threading.Timers; cancelled on retire/close
        self._idle_closed = False  # last retirement was reconnect=False (user-driven reopen only)
        self._last_activity = time.time()   # C2: user final / agent_response / every audio chunk
        self._soft_s = 0.0        # I2: accumulated sustained above-mute (sub-speech) seconds
        # agent_speaking state machine (spec @642abdd9): its OWN lock+gen, separate from the
        # socket-lifecycle _gen — a socket retirement must not disturb a speaking span and
        # vice versa. Timer.cancel() is a no-op once a callback began, so the GEN TOKEN is
        # the real guard: every state change bumps _speak_gen; a stale fired-while-blocked
        # timer sees its captured gen != current and no-ops.
        self._speaking = False
        self._speak_timer = None
        self._speak_gen = 0
        self._speak_lock = threading.Lock()

    # -- lifecycle --
    def ensure_socket(self, from_reconnect=False):
        with self._lock:
            if self.sock is not None or self._closed:
                return self.sock is not None
            # Cooldown on the feed path: a holder whose last handshake failed must not
            # re-attempt on every uplink chunk (that pins EL's per-key 429 window open). The
            # _reconnect loop has its own exponential backoff and bypasses this — EXCEPT after
            # an open-then-FRAMELESS death (ios msg_59d6dcd5: EL sockets opened then died
            # before any frame; that "successful" connect bypassed the cooldown entirely and
            # the reconnect chain stormed 2-3/s). A frameless death gates BOTH paths.
            if (self._last_connect_fail
                    and time.time() - self._last_connect_fail < self.m.connect_cooldown_s
                    and (not from_reconnect or self._frameless_fail)):
                return False
        try:
            who = {"agent": self.agent} if self.agent else {}     # Arturo's own calls: as before
            if self.vendor == "hume":
                s = self.m.factories["hume"](self.cid, resumed_chat_group_id=self.chat_group_id, **who)
            elif self.vendor == "openai":
                mode = ({"agent_mode": True} if self.agent_mode
                        else {"agent_voice": True, "agent_context": self._agent_context} if self.agent_voice else {})
                s = self.m.factories["openai"](self.cid, **who, **mode)
            else:
                s = self.m.socket_factory(self.cid)
        except Exception as e:
            with self._lock:
                self._last_connect_fail = time.time()
            log.error(f"relay {self.cid}: socket connect failed: {e}")
            return False
        with self._lock:
            if self._closed:
                try:
                    s.close()
                except Exception:
                    pass
                return False
            self.sock = s
            self._last_connect_fail = 0.0        # clean connect resets the cooldown
            self._idle_closed = False
            self._connected_at = time.time()     # storm-breaker bookkeeping per socket
            self._got_frame = False
            self._agent_output_seen = False      # fresh session: greeting-clip guard re-arms
        threading.Thread(target=self._reader, args=(s,), daemon=True,
                         name=f"relay-reader-{self.cid[:8]}").start()
        if self.agent_voice:
            with self._lock:
                first, self._chat_watch = self._chat_watch is None, self._chat_watch or "starting"
            if first:                                   # once per call, whatever reconnects or races follow
                self._start_chat_watch()
        # B2 (deep-review blocker): the resume timer is armed OUTSIDE the holder lock — arming
        # under it deadlocks the very first hume connect (_arm_timer takes the lock itself).
        if self.vendor == "hume" and self.m.hume_session_s:
            self._arm_timer(max(self.m.hume_session_s - HUME_RESUME_MARGIN_S, 0.05),
                            self._proactive_resume)
        if self.m.idle_close:
            self._touch_activity()
            self._arm_timer(self.m.idle_close_s, self._idle_watch)
        return True

    def _touch_activity(self):
        self._last_activity = time.time()

    def _idle_watch(self):
        """Gen-guarded idle watcher (spec C3 via _arm_timer/_fire): re-arms while activity is
        fresh; on a true idle fire, retires WITHOUT reconnect via the single lifecycle owner —
        the conversation (holder/surface/registry slot) stays alive, only the socket cycles."""
        with self._lock:
            if self._closed or self.sock is None:
                return
            remaining = self.m.idle_close_s - (time.time() - self._last_activity)
        if remaining > 0:
            self._arm_timer(remaining, self._idle_watch)
            return
        self.m.prune_el_ids(self.cid)     # I3: this cycle's EL ids are historical after the close
        self._retire_socket("idle", reconnect=False)
        self.m.buffer.put(self.cid, {"type": "el_idle_closed"})   # low-key, NOT 'reconnecting'

    # -- timers (all gen-guarded; Timer.cancel() is a no-op once a callback began, so the
    #    generation check in _fire is the real guard, cancel() is just an optimization) --
    def _arm_timer(self, delay_s, fn):
        with self._lock:
            if self._closed:
                return
            gen = self._gen
            t = threading.Timer(delay_s, self._fire, args=(gen, fn))
            t.daemon = True
            self._timers.append(t)
        t.start()

    def _fire(self, gen, fn):
        with self._lock:
            if gen != self._gen or self._closed:
                return
        fn()

    def _cancel_timers(self):
        with self._lock:
            timers, self._timers = self._timers, []
        for t in timers:
            try:
                t.cancel()
            except Exception:
                pass

    def _retire_socket(self, reason, *, reconnect, detail=None):
        """THE single socket-lifecycle owner: reconnect-on-death, idle-close, agent_speaking,
        proactive resume and connect-cooldown ALL funnel here. Nothing else may touch self.sock.
        reconnect=False retires WITHOUT respawn — only a fresh uplink chunk reopens."""
        self._cancel_timers()
        self.m.mark_needs_replay(self.cid)    # fresh vendor session owed our-side replay from NOW
        spawn = False
        with self._lock:
            self._gen += 1                    # invalidate every in-flight timer callback
            s, self.sock = self.sock, None
            self._idle_closed = not reconnect
            # Storm-breaker: an open-then-frameless DEATH within the grace window = a connect
            # failure in disguise — trip the cooldown and gate the reconnect chain too. ONLY
            # for the socket_down failure path: deliberate retirements (idle-close, proactive
            # resume, agent_speaking) legitimately retire young frameless sockets and their
            # reopens must never be cooldown-blocked.
            credit_beat = False
            fast_death = (reason == "socket_down" and s is not None
                          and self._connected_at
                          and time.time() - self._connected_at < FRAMELESS_GRACE_S)
            if fast_death:
                self._fast_death_streak += 1
                # Trip on the FIRST frameless death (a connect failure in disguise), or on a
                # STREAK of framed instant deaths (ios msg_33a85910: Hume sent an I0100 error
                # FRAME before dropping each socket, so _got_frame exempted every death and
                # the reconnect chain looped ~1/s — frames don't make a 1s-lifetime loop healthy).
                if not self._got_frame or self._fast_death_streak >= FRAMED_STORM_STREAK:
                    self._last_connect_fail = time.time()
                    self._frameless_fail = True
                    # credit-class close (EL 3000 [quota_exceeded]): surface ONE visible beat per
                    # outage instead of a silent bounded storm (ios msg_2c5d8d9c).
                    if (detail and ("quota_exceeded" in detail or "code 3000" in detail)
                            and not self._credit_alerted):
                        self._credit_alerted = True
                        credit_beat = True
            elif reason == "socket_down":
                self._fast_death_streak = 0      # lived past the grace window: not a storm
            if reconnect and not self._closed and not self._reconnecting:
                self._reconnecting = True
                spawn = True
        if credit_beat:
            _msg = f"{self.vendor}: out of credits — add credits or switch vendor"
            self.m.record_vendor_refusal(self.vendor, _msg)
            self.m.buffer.put(self.cid, {"type": "vendor_unavailable", "message": _msg})
        if self.vendor in ("hume", "openai"):
            self._flush_agent_buf()           # never strand a half-coalesced assistant turn
        if s:
            try:
                s.close()
            except Exception:
                pass
        log.info(f"relay {self.cid}: socket retired ({reason}, reconnect={reconnect}"
                 + (f", cause={detail}" if detail else "") + ")")
        if spawn:
            threading.Thread(target=self._reconnect, daemon=True,
                             name=f"relay-reconn-{self.cid[:8]}").start()

    def _proactive_resume(self):
        # hume session-cap resume: retire+reconnect BEFORE Hume hard-drops the chat; the fresh
        # socket resumes the same chat_group_id (context carries over server-side at Hume).
        self._retire_socket("session_cap_resume", reconnect=True)

    # -- HUME-RECOVERY (gm msg_8ce087b5) --
    RECOVERY_WAIT_S = 2.5        # after our stream ended, before we call a reply dropped
    RECOVERY_QUIET_S = 2.5       # the operator silent at least this long
    RECOVERY_MAX_AGE_S = 20.0    # older than this (from the request) -> drop, never speak

    @staticmethod
    def _norm_q(text):
        text = re.sub(r"\{[^}]*\}", " ", text or "")          # Hume prosody tags vary per retry
        return " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())

    def note_request(self, request_t0, user_text):
        """SUPERSEDE (gm msg_2c161950 (ii)): a CLM request began. Hume merges a growing
        utterance into one turn and re-asks as its finals grow; a reply to an EARLIER, DIFFERENT
        request is then stale and must never be recovered. An identical re-ask (normalized,
        prosody stripped) is a retry, not a supersede: ANSWERED-REPEAT may still re-speak it."""
        q = self._norm_q(user_text)
        with self._rec_lock:
            self._req_q[request_t0] = q
            for t in sorted(self._req_q)[:-8]:
                del self._req_q[t]
            if self._latest_req is None or request_t0 >= self._latest_req[0]:
                self._latest_req = (request_t0, q, self._last_agent_audio_ts)
            r = self._rec
            if r and not r["done"] and self._superseded_locked(r["t0"]):
                r["done"] = True
                log.info(f"relay {self.cid}: HUME-RECOVERY superseded pending reply ({len(r['text'])} chars): "
                         f"a newer, different request began")

    def _superseded_locked(self, request_t0):
        """A newer request with DIFFERENT text began with NO Arturo audio since request_t0. Hume
        merges a growing utterance into one turn only while it has not spoken in between; once
        Arturo's audio played, the newer request is a new turn (a follow-up), not a supersede."""
        q, lr = self._req_q.get(request_t0), self._latest_req
        return (q is not None and lr is not None and lr[0] > request_t0 and lr[1] != q
                and lr[2] < request_t0)

    def superseded_since(self, request_t0):
        """True once a newer CLM request with DIFFERENT user text began on this call."""
        with self._rec_lock:
            return self._superseded_locked(request_t0)

    def note_reply(self, text, request_t0, streamed_at):
        """The proxy streamed `text` for a CLM request that began at request_t0. Replaces any
        earlier pending reply: only the LATEST is ever recovered. A reply whose request was
        already superseded by a newer, different one is not held at all."""
        with self._rec_lock:
            if self._superseded_locked(request_t0):
                log.info(f"relay {self.cid}: HUME-RECOVERY superseded late reply ({len(text)} chars): "
                         f"a newer, different request began before it streamed")
                return
            self._rec = {"text": text, "t0": request_t0, "streamed": streamed_at, "done": False}
        t = threading.Timer(self.RECOVERY_WAIT_S + 0.1, self._recovery_timer)
        t.daemon = True
        t.start()

    def _recovery_timer(self):
        try:
            r = self.recovery_check()
        except Exception as e:
            log.error(f"relay {self.cid}: recovery check failed: {e!r}")
            return
        if r in ("wait", "user-speaking"):
            t = threading.Timer(1.0, self._recovery_timer)
            t.daemon = True
            t.start()

    def claim_respeak(self, path, now=None):
        """ONE re-speak per reply across BOTH paths (gm msg_c07a2389). Returns the latest streamed
        reply's text if it may be re-spoken by `path` NOW, claiming it; else None. Never when
        Hume already spoke it (Arturo audio since the request), never past the 20 s window."""
        now = time.time() if now is None else now
        with self._rec_lock:
            r = self._rec
            if not r or r["done"]:
                return None
            if self._last_agent_audio_ts >= r["t0"]:
                r["done"] = True
                return None
            if now - r["t0"] > self.RECOVERY_MAX_AGE_S:
                return None
            r["done"] = True
            r["claimed_by"] = path
            return r["text"]

    def recovery_check(self, now=None):
        """'none' | 'wait' | 'user-speaking' | 'spoken-by-hume' | 'stale' | 'gone' | 'recovered'."""
        now = time.time() if now is None else now
        with self._rec_lock:
            r = self._rec
            if not r or r["done"]:
                return "none"
            if self._last_agent_audio_ts >= r["t0"]:
                r["done"] = True
                return "spoken-by-hume"
            if now - r["t0"] > self.RECOVERY_MAX_AGE_S:
                r["done"] = True
                log.info(f"relay {self.cid}: HUME-RECOVERY dropped stale reply ({len(r['text'])} chars, "
                         f"{now - r['t0']:.1f}s old)")
                return "stale"
            if now - r["streamed"] < self.RECOVERY_WAIT_S:
                return "wait"
            if now - self._last_user_ts < self.RECOVERY_QUIET_S:
                return "user-speaking"
            if self._closed or self.sock is None:
                r["done"] = True
                return "gone"
            r["done"] = True
            r["claimed_by"] = "recovery"
            text, waited = r["text"], now - r["streamed"]
        if self.speak_text(text, now):
            log.warning(f"relay {self.cid}: HUME-RECOVERY re-sent the dropped reply as assistant_input "
                        f"({len(text)} chars, {waited:.1f}s after our stream ended with no Arturo audio)")
            return "recovered"
        return "gone"

    def speak_gate(self, now, user_quiet_s, margin_s, reply_wait_s=15.0):
        """VOICE-RESULTS (gm msg_b0b4228c): '' when Arturo may speak an unsolicited result
        now, else the reason to wait. Never over the operator, never over Arturo, never in the gap
        between the operator's final and Arturo's reply to it."""
        if self._closed or self.sock is None or self.vendor != "hume":
            return "no-socket"
        if now - self._last_user_ts < user_quiet_s:
            return "user-speaking"
        if self._awaiting_reply and now - self._last_user_ts < reply_wait_s:
            return "reply-due"
        if self._speaking or self._agent_buf or now < self._play_until + margin_s:
            return "agent-speaking"
        return ""

    def speak_text(self, text, now):
        """Send Hume an assistant_input (spoken verbatim, no CLM round, added to Hume's
        history). Reserves the playback window up front so a second result cannot be
        released before this one's audio has even arrived."""
        try:
            self.sock.send(json.dumps({"type": "assistant_input", "text": text}))
        except Exception as e:
            log.warning(f"relay {self.cid}: assistant_input send failed: {e!r}")
            return False
        self._play_until = max(self._play_until, now) + max(2.0, len(text.split()) / 2.5)
        log.info(f"relay {self.cid}: VOICE-RESULT spoken ({len(text)} chars)")
        return True

    def _log_audio_span(self, event, **extra):
        """AUDIO-SPAN (gm msg_f0356ea9, ios-watch-dev mute hypothesis): log-only. The watch
        plays a reply from roughly span start for audio_s seconds; assistant_end only says
        Hume stopped SENDING. Resets the span so each agent turn logs once."""
        t0, pcm = self._span_t0, self._span_pcm
        self._span_t0, self._span_pcm = None, 0
        start = f"{t0:.3f}" if t0 else "-"
        more = "".join(f" {k}={v}" for k, v in extra.items())
        log.info(f"relay {self.cid}: AUDIO-SPAN {event} agent_turn={self._agent_turn} "
                 f"start={start} end={time.time():.3f} audio_s={pcm / 32000:.2f}{more}")

    def _flush_agent_buf(self):
        with self._lock:
            segs, self._agent_buf = self._agent_buf, []
            turn = self._agent_turn
        text = " ".join(x.strip() for x in segs if x and x.strip()).strip()
        if text:
            self.m.replay_log(self.cid).add("agent", text)
            if self.m.agent_text_enabled:
                # contract (a): the flush IS the turn's partial:false final (assistant_end,
                # forwarded interruption, and retire-flush all funnel here)
                self.ar_finals += 1
                ev = {"type": "agent_response", "text": text, "agent_turn": turn, "partial": False}
            else:
                ev = {"type": "agent_response", "text": text}
            if getattr(self, "_oa_span_echo", False):
                ev["echo"] = True
            self.m.buffer.put(self.cid, ev)

    def touch_call(self):
        """While the call runs, its marker stays fresh (the supervisor treats one older than 90 s as gone)."""
        if not (self.agent_mode or self.agent_voice):
            return
        now = time.time()
        if now - self._call_touched >= AGENT_CALL_TOUCH_S:
            self._call_touched = now
            try:
                self.m.agent_calls.touch_call(self.agent)
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        if self.agent_mode or self.agent_voice:
            if self.agent_mode:
                self._oa_cancel_force()
            try:
                self.m.agent_calls.clear_call(self.agent, self.cid)
            except Exception:  # noqa: BLE001
                pass
        self._cancel_timers()
        # speaking teardown: NO speaking:false on close (finalize owns end-of-call; the
        # client treats end/410 as implicitly not-speaking) — but bump the gen so a
        # fired-while-blocked stale timer can never emit after close.
        with self._speak_lock:
            self._speaking = False
            self._speak_gen += 1
            t, self._speak_timer = self._speak_timer, None
        if t:
            try:
                t.cancel()
            except Exception:
                pass
        with self._lock:
            self._gen += 1
            self._closed = True
            s, self.sock = self.sock, None
        if s:
            try:
                s.close()
            except Exception:
                pass

    # -- uplink --
    def feed(self, pcm):
        if self.m.idle_close:
            if self._idle_closed:
                # C1: while idle-closed, ONLY speech-level energy (or I2 sustained soft speech)
                # reopens — mute-silence / room noise stays closed, silently (no beat).
                if not self._reopen_gate(pcm):
                    return
                with self._lock:
                    self._idle_closed = False
                self._soft_s = 0.0
                self._touch_activity()
                self.m.buffer.put(self.cid, {"type": "el_idle_resumed"})   # SILENT-class beat
            elif _rms(pcm) >= self.m.vad_rms_floor:
                self._touch_activity()     # speech uplink keeps the idle timer fresh
        if _rms(pcm) >= self.m.vad_rms_floor:
            self._last_user_ts = time.time()   # VOICE-RESULTS: speech-level uplink
            self._uplink_speech_ts = self._last_user_ts
        self.turn_pcm.append(pcm)
        if self.partials and not self._idle_closed:   # I1: no Scribe billing on idle audio
            self.partials.feed(pcm)
        if not self.ensure_socket():
            self._buffer_outage(pcm)
            return
        frame = _encode_uplink(self.vendor, pcm)
        sock = self.sock
        try:
            sock.send(frame)
        except Exception:
            with self._lock:
                current = self.sock
            if current is sock:
                self._on_socket_down()
            elif current is not None:
                # the socket died and was REPLACED while this send was failing: the failure belongs to the
                # dead socket, never to its replacement (soak 2026-10-10: one drop became two reconnects)
                try:
                    current.send(frame)
                    return
                except Exception:
                    pass                 # the replacement's own reader owns its death
            self._buffer_outage(pcm)

    # -- agent_speaking boundary (spec @642abdd9; only when manager.speaking_enabled) --
    def _speak_event(self, speaking):
        self.m.buffer.put(self.cid, {"type": "agent_speaking", "speaking": speaking,
                                     "epoch_ms": int(time.time() * 1000)})

    def _speak_on_audio(self):
        """audio chunk: open the span on the first chunk; (re)arm the idle timer on every
        chunk, bumping the gen so ONLY the latest-armed timer can ever close the span."""
        with self._speak_lock:
            if not self._speaking:
                self._speaking = True
                self._speak_gen += 1
                self._speak_event(True)             # at most once per span (edge only)
            self._speak_gen += 1
            g = self._speak_gen
            old = self._speak_timer
            t = threading.Timer(self.m.speak_idle_ms / 1000.0, self._speak_idle_fire, args=(g,))
            t.daemon = True
            self._speak_timer = t
        if old:
            try:
                old.cancel()                        # best-effort; the gen token is the guard
            except Exception:
                pass
        t.start()

    def _speak_idle_fire(self, g):
        with self._speak_lock:
            if g != self._speak_gen or not self._speaking:
                return                              # stale/superseded timer: no-op
            self._speaking = False
            self._speak_gen += 1
            self._speak_event(False)

    def _speak_off(self):
        """interruption / user-final / turn boundary: close the span NOW (if open)."""
        with self._speak_lock:
            t, self._speak_timer = self._speak_timer, None
            self._speak_gen += 1                    # invalidates any pending/blocked timer
            was = self._speaking
            self._speaking = False
            if was:
                self._speak_event(False)
        if t:
            try:
                t.cancel()
            except Exception:
                pass

    def _reopen_gate(self, pcm):
        """Server-VAD reopen decision while idle-closed (spec: speech-vs-noise, NOT non-zero)."""
        rms = _rms(pcm)
        if rms >= self.m.vad_rms_floor:
            return True                  # speech (a tap's resumed feed lands here too)
        if rms > MUTE_RMS_FLOOR:
            self._soft_s += len(pcm) / BYTES_PER_S
            return self._soft_s >= self.m.soft_reopen_s   # I2: soft speech can't deafen
        self._soft_s = 0.0               # gated zero-fill resets the sustained window
        return False

    def _buffer_outage(self, pcm):
        if self.gate.buffer(pcm):        # once per outage: surface it, never silently drop
            self.m.buffer.put(self.cid, {"type": "reconnecting"})

    def _on_socket_down(self, detail=None):
        # the vendor session died under us: retire-with-reconnect via the ONE lifecycle owner
        # (our-side replay is owed from THIS moment — _retire_socket marks it).
        self._retire_socket("socket_down", reconnect=True, detail=detail)

    def _reconnect(self):
        try:
            for attempt in range(5):
                if self.ensure_socket(from_reconnect=True):
                    self.m.mark_needs_replay(self.cid)     # fresh EL session: our-side replay owed
                    for chunk in self.gate.drain():
                        try:
                            self.sock.send(_encode_uplink(self.vendor, chunk))
                        except Exception:
                            break
                    self.m.buffer.put(self.cid, {"type": "reconnected"})
                    return
                time.sleep(min(0.5 * (2 ** attempt), 4))
            log.error(f"relay {self.cid}: reconnect gave up")
        finally:
            with self._lock:
                self._reconnecting = False

    # -- downlink --
    def _reader(self, sock):
        while True:
            try:
                raw = sock.recv()
                if not self._got_frame:
                    self._got_frame = True           # healthy session: not a frameless death
                    self._frameless_fail = False
                    self._credit_alerted = False     # outage over: next outage may beat again
                    self.m.clear_vendor_refusal(self.vendor)   # vendor proved alive
            except Exception as e:
                if type(e).__name__ == "WebSocketTimeoutException":
                    continue    # read-timeout = vendor silence, NEVER death (msg_fd94e988)
                with self._lock:
                    dead_current = self.sock is sock
                if dead_current and not self._closed:
                    # NEVER retire silently — the operator's first hume call had 2 causeless
                    # socket_downs (ios msg_137baa61); the cause travels to the retire path
                    # so a credit-class close can surface visibly.
                    log.warning(f"relay {self.cid}: reader recv failed: {e!r}")
                    self._on_socket_down(detail=repr(e))
                return
            try:
                d = json.loads(raw)
            except Exception:
                continue
            try:
                self._dispatch(d, sock)
            except Exception as e:
                # a dispatch bug must never silently kill the reader — that leaves a
                # deaf-alive socket with NO socket_down at all. Log and keep reading.
                log.error(f"relay {self.cid}: dispatch failed on {d.get('type')!r}: {e!r}")

    def _dispatch(self, d, sock):
        if self.vendor == "hume":
            self._dispatch_hume(d, sock)
        elif self.vendor == "openai":
            self._dispatch_openai(d, sock)
        else:
            self._dispatch_el(d, sock)

    def _dispatch_hume(self, d, sock):
        """Hume EVI downlink (spec §4.2). Tools NEVER run here — the CLM path owns them; a
        socket-side tool_call gets a visible tool_error. Hume needs no ping/pong."""
        t = d.get("type", "")
        self.m.registry.touch(self.cid)
        if t == "ping":
            return
        if t == "chat_metadata":
            gid = d.get("chat_group_id") or ""
            if gid:
                self.chat_group_id = gid          # keys resumed_chat_group_id on proactive resume
            self.m.buffer.put(self.cid, {"type": t})
            return
        if t == "user_message":
            if d.get("from_text"):
                return                            # our own injected text echoed back — not speech
            self._last_user_ts = time.time()      # VOICE-RESULTS: the operator is (or just was) talking
            if not d.get("interim"):
                self._awaiting_reply = True
                self._final_at = time.time()      # TURN-LATENCY: (re)start on each final
                self._final_text_logged = False
            text = ((d.get("message") or {}).get("content") or "").strip()
            if d.get("interim"):
                with self._lock:
                    self._rev += 1
                    rev, turn = self._rev, self._turn_no
                self.m.buffer.put(self.cid, {"type": "user_partial", "text": text,
                                             "turn": turn, "revision": rev})
                return
            # Hume emits MULTIPLE interim:false finals per utterance as growing supersets
            # (ios msg_7293955c): within the window, a duplicate/subset re-final is absorbed
            # (no new turn) and a superset REPLACES the same turn (client re-renders it).
            if self.m.speaking_enabled:
                self._speak_off()                 # turn boundary (mirrors EL user_transcript)
            norm = " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())
            now = time.time()
            prev = self._last_final_norm
            with self._lock:
                agent_turn = self._agent_turn
            # same utterance <=> Arturo has not started a turn since the previous final (no clock)
            same_utterance = bool(prev) and agent_turn == self._last_final_agent_turn
            self._touch_activity()       # C2
            if same_utterance and norm and (norm == prev or prev.startswith(norm + " ")):
                self._last_final_ts = now
                return                   # duplicate/subset re-final: absorbed
            if same_utterance and norm.startswith(prev + " "):
                self._last_final_norm, self._last_final_ts = norm, now
                if text:
                    self.m.replay_log(self.cid).add("user", text)
                with self._lock:
                    turn = max(self._turn_no - 1, 1)     # SAME turn: replacement, not a new one
                self.m.buffer.put(self.cid, {"type": "user_transcript", "text": text, "turn": turn})
                return
            self._last_final_norm, self._last_final_ts = norm, now
            self._last_final_agent_turn = agent_turn
            if text:
                self.m.replay_log(self.cid).add("user", text)
            with self._lock:
                turn = self._turn_no
                self._turn_no += 1
                self._rev = 0
            self.turn_pcm.end_turn()
            self.m.buffer.put(self.cid, {"type": "user_transcript", "text": text, "turn": turn})
            return
        if t == "assistant_message":
            if d.get("from_text"):
                return
            # NOTE: text does NOT unlock barge_in — assistant_message precedes Hume's
            # spurious silence-interruption on real calls (v1 keyed on it and barge_in still
            # hit the wire before the greeting, ios msg_b8f46733). Audio-forwarded only.
            if self._final_at is not None and not self._final_text_logged:
                self._final_text_logged = True
                log.info(f"relay {self.cid}: TURN-LATENCY final->first_text="
                         f"{time.time() - self._final_at:.2f}s")
            with self._lock:
                if not self._agent_buf:
                    self._agent_turn += 1     # a fresh assistant turn opens on its 1st segment
                self._agent_buf.append(((d.get("message") or {}).get("content") or ""))
                segs = list(self._agent_buf)
                turn = self._agent_turn
            if self.m.agent_text_enabled:
                # ios msg_0864f940: stream the CUMULATIVE turn text per segment so the watch
                # renders Arturo's reply while he speaks; agent_turn lets the client replace
                # the row in place. replay_log/journal stay end-only (_flush_agent_buf).
                text = " ".join(x.strip() for x in segs if x and x.strip()).strip()
                if text:
                    self.ar_partials += 1
                    self.m.buffer.put(self.cid, {"type": "agent_response", "text": text,
                                                 "agent_turn": turn, "partial": True})
            return
        if t == "assistant_end":
            self._touch_activity()                # C2
            self._log_audio_span("assistant_end")
            self._awaiting_reply = False
            self._flush_agent_buf()               # coalesce the segments into ONE agent_response
            self.m.buffer.put(self.cid, {"type": "assistant_end"})
            return
        if t == "audio_output":
            self._touch_activity()                # C2: never idle-close mid-agent-speech
            self._agent_output_seen = True
            if self.m.speaking_enabled:
                self._speak_on_audio()            # wave-5: hume path speaks too (echo gate)
            try:
                pcm = self._down.feed(base64.b64decode(d.get("data") or ""))
            except Exception:
                pcm = b""
            if pcm:
                if self._span_t0 is None:
                    self._span_t0 = time.time()
                if self._final_at is not None:
                    log.info(f"relay {self.cid}: TURN-LATENCY final->first_audio="
                             f"{self._span_t0 - self._final_at:.2f}s")
                    self._final_at = None
                # AUDIBLE-LATENCY (gm audit 2026-10-09 #6): Hume's CLM request reaching us -> the first
                # reply audio, both on this box's clock. TURN-LATENCY reads ~0 because Hume sends the
                # user final together with the reply; this is the server-side span the operator waits through
                # (minus Hume's end-of-turn wait and the device leg). Once per streamed reply.
                with self._rec_lock:
                    _r = self._rec
                    if _r and not _r.get("audible_logged") and self._span_t0 >= _r["t0"]:
                        _r["audible_logged"] = True
                        log.info(f"relay {self.cid}: AUDIBLE-LATENCY request->first_audio="
                                 f"{self._span_t0 - _r['t0']:.2f}s")
                self._span_pcm += len(pcm)
                self._play_until = max(self._play_until, time.time()) + len(pcm) / BYTES_PER_S
                self._last_agent_audio_ts = time.time()
                self.m.buffer.put(self.cid, {"type": "audio",
                                             "audio": base64.b64encode(pcm).decode()})
            return
        if t == "user_interruption":
            self._log_audio_span("user_interruption", forwarded=self._agent_output_seen)
            # Greeting-clip guard (ios msg_59d6dcd5): Hume fires user_interruption on the
            # first silence chunks WHILE generating the greeting; forwarding barge_in then
            # makes the watch flush playback and clip it. Only forward once THIS socket has
            # actually produced agent output — a real mid-speech interruption always has.
            if not self._agent_output_seen:
                return
            if self.m.speaking_enabled:
                self._speak_off()                 # speaking:false lands BEFORE barge_in
            if self.m.agent_text_enabled:
                self._flush_agent_buf()           # contract (a): final lands BEFORE barge_in
            self.m.buffer.put(self.cid, {"type": "barge_in"})
            return
        if t == "tool_call":
            try:
                sock.send(json.dumps({"type": "tool_error",
                                      "tool_call_id": d.get("tool_call_id"),
                                      "error": "tools_run_on_clm_path",
                                      "content": "Tools are handled by the custom language model path."}))
            except Exception:
                pass
            return
        if t == "error":
            # ios msg_bf132099: Hume E0300 zero_credits arrived as a bare passthrough the
            # watch ignores — greeting then silence. Credit/auth-class errors get the SAME
            # one-shot visible beat as an EL 3000 close + the claim-time refusal cache.
            code = str(d.get("code") or "")
            slug = str(d.get("slug") or "")
            msg = str(d.get("message") or "")
            blob = f"{code} {slug} {msg}".lower()
            log.warning(f"relay {self.cid}: hume error event: {code} {slug} {msg[:120]}")
            if "credit" in blob or code == "E0300":
                _msg = ("hume: out of credits — add credits at platform.hume.ai/billing "
                        "or switch vendor")
                self.m.record_vendor_refusal(self.vendor, _msg)
                voice_vendor.record_failure("hume", 0, "out of credit")
                if not self._credit_alerted:
                    self._credit_alerted = True
                    self.m.buffer.put(self.cid, {"type": "vendor_unavailable", "message": _msg})
                return
            self.m.buffer.put(self.cid, {"type": t})
            return
        self.m.buffer.put(self.cid, {"type": t or "unknown"})

    # -- GPT-Live downlink (measured event shapes: docs/ARTURO.md "GPT-Live") --
    def _dispatch_openai(self, d, sock):
        """GPT-Live is the VOICE: substantive turns are delegated to OUR CLM (m.openai_delegate), so tools and
        the allowlist never run here. Output audio is continuous; only SPEECH (energy) frames, plus the short
        quiet tail inside a span, are forwarded and count as Arturo speaking (gm condition 1)."""
        t = d.get("type", "")
        self.m.registry.touch(self.cid)
        now = time.time()
        if self.agent_mode and t in ("session.output_audio.delta", "session.output_transcript.delta"):
            if self._oa_agent_gate(d, t, now, sock):
                return
        if t == "session.output_audio.delta":
            try:
                pcm = base64.b64decode(d.get("delta") or "")
            except Exception:
                pcm = b""
            if not pcm:
                return
            if self._oa_floor(now) == "talkover":
                # the answer they cut off, running on over them: never played. A pause in it ends it, and
                # what he says after that is something new (a backchannel while they talk, or his reply).
                if openai_live.is_speech(pcm):
                    self._oa_hold_quiet = 0.0
                    self._oa_held = []            # the words so far went with this dropped audio
                else:
                    self._oa_hold_quiet += len(pcm) / BYTES_PER_S
                    if self._oa_hold_quiet >= OPENAI_SPAN_TAIL_S:
                        self._oa_hold = "paused"
                        self._oa_held = []            # that run-on is over: its words were never heard
                        if self._oa_span_open:
                            self._oa_end_span()
                return
            if self._oa_held and openai_live.is_speech(pcm):
                self._oa_restore_held(now)        # the hold lifted mid-utterance: its words play now, so show them
            if openai_live.is_speech(pcm):
                self._oa_quiet_s = 0.0
                forward = True
            elif self._oa_span_open:
                self._oa_quiet_s += len(pcm) / BYTES_PER_S
                forward = self._oa_quiet_s < OPENAI_SPAN_TAIL_S
            else:
                forward = False
            if not forward:
                if self._oa_span_open:
                    self._oa_end_span()
                return
            if not self._oa_span_open:
                self._oa_span_open = True
                self._oa_barged = False
                self._oa_spans += 1
                if self._oa_hold == "paused" or self._oa_caller_talking(now):
                    self._oa_over = {"audio_s": 0.0}  # he starts while they talk: fine if it is short
                    self._oa_split_user_line()        # their line breaks at it, on screen and in the thread
                else:
                    self._oa_claim_echo()
                    self._oa_show_user_final(now)
            if self._oa_over is not None:
                if openai_live.is_speech(pcm):
                    self._oa_over["audio_s"] += len(pcm) / BYTES_PER_S
                if (self._oa_over["audio_s"] > OPENAI_OVERLAP_MAX_S
                        or len(self._oa_out.split()) > OPENAI_OVERLAP_MAX_WORDS):
                    self._oa_cut_overlap(now)
                    return
            self._touch_activity()
            self._agent_output_seen = True
            if self.m.speaking_enabled:
                self._speak_on_audio()
            if self._span_t0 is None:
                self._span_t0 = now
                if self._final_at is not None:
                    log.info(f"relay {self.cid}: TURN-LATENCY final->first_audio={now - self._final_at:.2f}s")
                    self._final_at = None
            self._span_pcm += len(pcm)
            self._play_until = max(self._play_until, now) + len(pcm) / BYTES_PER_S
            self._last_agent_audio_ts = now
            self.m.buffer.put(self.cid, {"type": "audio", "audio": base64.b64encode(pcm).decode()})
            return
        if t == "session.output_transcript.delta":
            delta = d.get("delta") or ""
            if self._oa_floor(now) == "talkover":
                # the words of that run-on are not shown, unless the hold lifts before their audio plays
                # ("Go ahead, I'm here" showed only "I'm here.", 2026-10-24)
                self._oa_held = (self._oa_held + [(now, delta)])[-40:]
                return
            with self._lock:
                fresh = not self._oa_out_started
                if fresh:
                    self._oa_out_started = True
                    self._agent_turn += 1
            if fresh and not self._oa_span_open:
                self._oa_claim_echo()             # his words lead his audio by ~0.2 s
            with self._lock:
                self._oa_out += delta
                text, turn = self._oa_out.strip(), self._agent_turn
            if fresh:
                # his words start ~0.2 s before his audio, and after a barge-in his reply can run on in one span
                self._oa_show_user_final(now)
            if self.m.agent_text_enabled and text:
                self.ar_partials += 1
                ev = {"type": "agent_response", "text": text, "agent_turn": turn, "partial": True}
                if self._oa_span_echo:
                    ev["echo"] = True
                self.m.buffer.put(self.cid, ev)
            return
        if t == "session.input_transcript.delta":
            delta = d.get("delta") or ""
            self._last_user_ts = now
            self._touch_activity()
            if delta.strip() and self._oa_span_open and not self._oa_barged and self._oa_over is None:
                self._oa_barge_in()               # (talking over his short backchannel is not cutting him off)
            with self._lock:
                self._oa_user += delta
                self._oa_user_last = now
                self._rev += 1
                text, turn, rev = self._oa_user.strip(), self._turn_no, self._rev
            if text:
                self.m.buffer.put(self.cid, {"type": "user_partial", "text": text, "turn": turn, "revision": rev})
                if self.agent_mode:
                    self._oa_heard_caller = True
                    self._oa_arm_force()
            return
        if t == "session.delegation.created":
            did = (d.get("delegation") or {}).get("id")
            if self.agent_mode:
                self._oa_cancel_force()
            with self._lock:
                empty = self.agent_mode and not self._oa_user.strip() and not self._oa_early
                if not empty:
                    q, self._oa_user = self._oa_user.strip(), ""
                    early, self._oa_early = self._oa_early, None
            if empty:
                # GPT-Live delegating a line the relay already gave the agent (AGENT-FORCED): never a second turn
                log.info(f"relay {self.cid}: AGENT-DELEG-EMPTY {did}: the line already went to the agent")
                return
            with self._lock:
                if early:
                    # shown final when Arturo began (a filler before delegating): same line, same turn
                    q, turn = (f"{early[0]} {q}".strip() if q else early[0]), early[1]
                else:
                    turn = self._turn_no
                    self._turn_no += 1
                self._rev = 0
                msgs = list(self._oa_hist) + [{"role": "user", "content": q}]
                self._oa_hist.append({"role": "user", "content": q})
            self._final_at = now
            self._awaiting_reply = True
            if q and not early:
                self.m.replay_log(self.cid).add("user", q)
                self.m.buffer.put(self.cid, {"type": "user_transcript", "text": q, "turn": turn})
            threading.Thread(target=self._oa_delegate, args=(sock, did, q, msgs), daemon=True,
                             name=f"openai-deleg-{self.cid[:8]}").start()
            return
        if t == "session.usage.updated":
            secs = float((d.get("usage") or {}).get("seconds") or 0)
            if secs >= OPENAI_CALL_WARN_S and not self._oa_warned:
                self._oa_warned = True
                log.info(f"relay {self.cid}: OPENAI-CAP warning at {secs:.0f}s")
                self.m.buffer.put(self.cid, {"type": "agent_response", "notice": True,
                                             "text": "One minute left on this GPT-Live call."})
            if secs >= OPENAI_CALL_CAP_S and not self._oa_capped:
                self._oa_capped = True
                log.warning(f"relay {self.cid}: OPENAI-CAP reached at {secs:.0f}s: closing the session")
                try:
                    sock.send(json.dumps({"type": "session.close"}))
                except Exception:
                    pass
                self.m.buffer.put(self.cid, {"type": "vendor_unavailable",
                                             "message": "GPT-Live call limit reached: call again to continue."})
            return
        if t == "session.closed":
            log.info(f"relay {self.cid}: OPENAI session closed reason={d.get('reason')} "
                     f"usage_s={(d.get('usage') or {}).get('seconds')}")
            return
        if t == "error":
            err = d.get("error") or {}
            code = str(err.get("code") or "")
            log.warning(f"relay {self.cid}: openai error event: {code} {str(err.get('message') or '')[:160]}")
            if code in ("insufficient_quota", "invalid_api_key", "billing_hard_limit_reached"):
                _msg = f"openai: {code.replace('_', ' ')}: switch vendor in Settings"
                self.m.record_vendor_refusal(self.vendor, _msg)
                voice_vendor.record_failure("openai", 0, code)     # every process: the next call is refused up front
                if not self._credit_alerted:
                    self._credit_alerted = True
                    self.m.buffer.put(self.cid, {"type": "vendor_unavailable", "message": _msg})
            return
        # session.started / session.commentary.appended / session.updated: nothing for the app

    def _oa_end_span(self):
        """An Arturo speech span ended (0.8 s of non-speech audio): finalize the reply text."""
        span_t0 = self._span_t0
        self._oa_span_open = False
        self._oa_quiet_s = 0.0
        if self.agent_mode:
            self._oa_gate = None                       # the next utterance is decided afresh (every exit below)
        over, self._oa_over = self._oa_over, None
        self._log_audio_span("assistant_end")
        with self._lock:
            text, self._oa_out, self._oa_out_started = self._oa_out.strip(), "", False
            user_pending, ans = self._oa_user.strip(), self._oa_answer
        if over is not None:
            # a backchannel while they talk ("mm-hmm"): its own line between the two halves of theirs (the
            # operator, 2026-10-24: "I do want those interruptions to break up my sentence on screen")
            if text:
                with self._lock:
                    self._agent_buf = [text]
                    self._oa_hist.append({"role": "assistant", "content": text})
                self._flush_agent_buf()
                self._oa_journal("arturo", text, delegated=False)
            self.m.buffer.put(self.cid, {"type": "assistant_end"})
            return
        if text and _ACK_RE.search(text):
            log.info(f"relay {self.cid}: OPENAI-ACK {said(self.cid, text, 80)}")
        if self.agent_mode:
            # the agent's words were read out: those sentences are done. The caller's line is never committed here
            # (it would be logged as answered without the agent); the force timer gives it to the agent.
            self._oa_said_consume(text)
            self._oa_gate = None
            if text:
                with self._lock:
                    self._agent_buf = [text]
                self._flush_agent_buf()
            self._awaiting_reply = False
            self._oa_span_echo = False
            self.m.buffer.put(self.cid, {"type": "assistant_end"})
            return
        with self._lock:
            early, self._oa_early = self._oa_early, None
        if early:
            # shown final when this reply began; its journal + history wait for the reply's own text
            self._oa_commit_user(early[0], "" if self._oa_barged else text, shown=True)
        elif text and user_pending and not self._oa_barged:
            # answered WITHOUT delegating (gm condition 5): journaled with a flag and counted.
            self._oa_commit_user(user_pending, text)
        elif user_pending and self._oa_barged:
            # After a barge-in the pending words are the caller's NEW line. GPT-Live can keep talking through it
            # (it re-spoke a whole answer over the caller), so when this span ends, a line they have
            # finished is committed before his continuation; one still being spoken ends on its own.
            last_word = getattr(self, "_oa_user_last", None)
            if last_word is not None and time.time() - last_word >= OPENAI_USER_QUIET_S:
                self._oa_commit_user(user_pending, "")
        if ans and span_t0 and span_t0 >= ans["sent_at"]:
            self._oa_answer = None                     # its answer was spoken in full
        if text:
            with self._lock:
                self._agent_buf = [text]
            self._flush_agent_buf()
        self._awaiting_reply = False
        self._oa_span_echo = False
        self.m.buffer.put(self.cid, {"type": "assistant_end"})

    # -- voice mode: the agent's own chat during the call (agent_call.ChatMirror) --
    def _start_chat_watch(self):
        ac = self.m.agent_calls
        try:
            tail = ac.EventTail(ac.events_path(self.agent))       # from where the log stands now: only what's new
            mirror = ac.ChatMirror(ac.display_name(self.agent), agent=self.agent)
            typed = ac.EventTail(ac.typed_path(self.agent)) if hasattr(ac, "typed_path") else None
        except Exception as e:  # noqa: BLE001 — the call runs without the mirror
            log.warning(f"relay {self.cid}: agent chat mirror unavailable for {self.agent}: {e!r}")
            return
        # The agent's own reactions in its chat (`orchestra react`), told to the voice as silent notes (spec "Voice calls").
        reactions = None
        if hasattr(ac, "ReactionTail"):
            try:
                reactions = ac.ReactionTail(self.agent)
            except Exception as e:  # noqa: BLE001 — the call runs without them
                log.warning(f"relay {self.cid}: reactions unavailable for {self.agent}: {e!r}")
        self._chat_watch = threading.Thread(target=self._agent_chat_watch, args=(tail, mirror, typed),
                                            kwargs={"reactions": reactions}, daemon=True,
                                            name=f"agent-chat-{self.cid[:8]}")
        self._chat_watch.start()

    def _agent_chat_watch(self, tail, mirror, typed=None, poll_s=None, reactions=None):
        """What the operator types in the agent's chat reaches GPT-Live as context the moment it is sent (typed.jsonl,
        from the API), or else when the agent's session takes it; what the agent answers there (to that, or to work
        commissioned on the call) GPT-Live says as its own words. One worker, so lines keep their order."""
        pending: list = []          # lines not yet delivered (the socket was down mid-reconnect): retried, in order
        heard: dict = {}            # typed text -> [sends not yet echoed, last send] (the session's echo is not noted again)
        while not self._closed:
            try:
                now = time.time()
                for rec in (typed.read() if typed is not None else []):
                    text = " ".join(str(rec.get("text") or "").split())
                    if text:
                        h = heard.setdefault(text, [0, now])
                        h[0], h[1] = h[0] + 1, now
                        pending.append(("note", self.m.agent_calls.typed_note(mirror.name, text), text))
                for k in [k for k, h in heard.items() if now - h[1] > 600]:
                    del heard[k]
                for ch in (reactions.read() if reactions is not None else []):
                    pending.extend(mirror.reaction(ch))     # ("note", ...): _oa_note below, never spoken
                for act in mirror.feed(tail.read()):
                    said = (" ".join(act[1].split()) if act[0] == "done" else
                            " ".join(act[3].split()) if act[0] == "say" and len(act) > 3 else
                            " ".join(act[2].split()) if act[0] == "note" and len(act) > 2 else None)
                    with self._lock:
                        for k in [k for k, c in self._voice_turns.items() if now - c[1] > 600]:
                            del self._voice_turns[k]            # a turn whose end never came: not held forever
                        mine = said is not None and said in self._voice_turns
                    if act[0] == "done":
                        if mine:
                            self._voice_turn_done(said)         # this call's own request has ended
                        continue
                    if mine:
                        continue                                # spoken as it streamed (_oa_agent_turn)
                    key = " ".join(act[2].split()) if act[0] == "note" and len(act) > 2 else None
                    if key is not None and key in heard:
                        heard[key][0] -= 1                  # the session's echo of a message told on send
                        if heard[key][0] <= 0:
                            del heard[key]
                        continue
                    pending.append(act)
                while pending and not self._closed:
                    act = pending[0]
                    ok = (self._oa_note(act[1]) if act[0] == "note"
                          else self.oa_speak(act[1], note=act[2], echo=True))
                    if not ok:
                        break                       # kept; tried again next round
                    pending.pop(0)
                    if act[0] == "say":
                        log.info(f"relay {self.cid}: AGENT-CHAT-SAID {len(act[1])} chars")
            except Exception as e:  # noqa: BLE001 — never the call
                log.warning(f"relay {self.cid}: agent chat mirror failed: {e!r}")
            time.sleep(AGENT_CHAT_POLL_S if poll_s is None else poll_s)
        if reactions is not None:
            try:
                reactions.close()
            except Exception:  # noqa: BLE001
                pass
        if pending:
            log.info(f"relay {self.cid}: AGENT-CHAT {len(pending)} line(s) undelivered at the call's end (in the chat)")

    def _voice_turn_done(self, key):
        with self._lock:
            c = self._voice_turns.get(key)
            if c is not None:
                c[0] -= 1
                if c[0] <= 0:
                    del self._voice_turns[key]

    def _oa_note(self, note):
        """Background context GPT-Live keeps but does not read out (session.thinking.append)."""
        sock = self.sock
        if sock is None or self._closed or not note:
            return False
        try:
            sock.send(json.dumps({"type": "session.thinking.append", "delegation_id": None,
                                  "content": self.m.scrub(note)[:openai_live.COMMENTARY_MAX_CHARS]}))
        except Exception as e:  # noqa: BLE001
            log.warning(f"relay {self.cid}: openai note failed: {e!r}")
            return False
        log.info(f"relay {self.cid}: AGENT-CHAT-NOTE {len(note)} chars")
        return True

    # -- Arturo speaking without being asked (a typed turn's reply, a result that landed) --
    def _oa_claim_echo(self):
        with self._lock:
            if self._oa_echo_pending and not self._oa_span_echo:
                self._oa_echo_pending -= 1
                self._oa_span_echo = True

    def _oa_caller_busy(self, now):
        """Someone is talking, or a question is being answered: anything Arturo volunteers waits."""
        with self._lock:
            user_talking = bool(self._oa_user.strip()) or (now - (self._last_user_ts or 0)) < OPENAI_SPEAK_GAP_S
        return user_talking or self._oa_span_open or self._awaiting_reply

    def oa_speak(self, say, note=None, echo=True, wait_s=None, clock=time.time, sleep=time.sleep):
        """Say `say` on this call at the next pause, never over the caller. `note` goes in first as background
        context GPT-Live keeps but does not read out (session.thinking.append), e.g. "The operator TYPED: ...",
        so it answers as a follow-up to what landed, never as if the caller had said it. `echo`: the thread
        already holds this reply as text, so its spoken span is tagged and not shown or archived twice.
        Blocking (a worker thread's job). Returns True once sent."""
        deadline = clock() + (OPENAI_SPEAK_WAIT_S if wait_s is None else wait_s)
        while self._oa_caller_busy(clock()) and clock() < deadline and not self._closed:
            sleep(0.2)
        sock = self.sock
        if sock is None or self._closed:
            return False
        frames = []
        say, note = self.m.scrub(say), self.m.scrub(note) if note else note
        if note:
            frames.append(json.dumps({"type": "session.thinking.append", "delegation_id": None,
                                      "content": note[:openai_live.COMMENTARY_MAX_CHARS]}))
        frames += openai_live.commentary_frames(None, say)
        if echo:
            with self._lock:
                self._oa_echo_pending += 1
        try:
            for f in frames:
                sock.send(f)
        except Exception as e:  # noqa: BLE001 — the socket died; its own recovery runs elsewhere
            log.warning(f"relay {self.cid}: openai speak failed: {e!r}")
            with self._lock:
                self._oa_echo_pending = max(0, self._oa_echo_pending - (1 if echo else 0))
            return False
        with self._lock:
            self._oa_hist.append({"role": "assistant", "content": say})
        log.info(f"relay {self.cid}: OPENAI-SPEAK {len(say)} chars (note={bool(note)}, echo={echo})")
        return True

    def _oa_show_user_final(self, now):
        """Arturo began replying and the caller had gone quiet: their turn is over, so their line is shown
        final NOW, not when his reply ends (a user report: both lines went final together). The
        journal and history wait for his reply (end span), or a delegation takes the line as its question."""
        with self._lock:
            pending, last = self._oa_user.strip(), getattr(self, "_oa_user_last", None)
            if not pending or last is None or self._oa_early:
                return
            # GPT-Live replies only once it judges their turn over, and their last words arrive with his first:
            # no quiet gap is asked of a reply. Two cases do ask it: the greeting (first span), which can start
            # mid-sentence, and talk after a barge-in, where he may just keep going over them.
            greeting = self._oa_spans == 0 or (self._oa_spans == 1 and self._oa_span_open)
            if (greeting or self._oa_barged) and now - last < OPENAI_USER_TURN_GAP_S:
                return
            self._oa_user = ""
            turn = self._turn_no
            self._turn_no += 1
            self._rev = 0
            self._oa_early = (pending, turn)
        self.m.replay_log(self.cid).add("user", pending)
        self.m.buffer.put(self.cid, {"type": "user_transcript", "text": pending, "turn": turn})

    def _oa_commit_user(self, user_pending, reply, shown=False):
        """The caller's line, final, as its own turn: a turn GPT-Live answered itself (a greeting, small
        talk). Without the client event, the live caption was cleared and never committed. `shown`: the
        client already has it (_oa_show_user_final), so only the journal and history are written."""
        self.oa_nondelegated += 1
        log.info(f"relay {self.cid}: OPENAI-NONDELEGATED user={said(self.cid, user_pending)} reply={said(self.cid, reply)}")
        with self._lock:
            if not shown:
                self._oa_user = ""
            self._oa_hist.append({"role": "user", "content": user_pending})
            if reply:
                self._oa_hist.append({"role": "assistant", "content": reply})
            turn = self._turn_no
            if not shown:
                self._turn_no += 1
                self._rev = 0
        if not shown:
            self.m.replay_log(self.cid).add("user", user_pending)
            self.m.buffer.put(self.cid, {"type": "user_transcript", "text": user_pending, "turn": turn})
        self._oa_journal("user", user_pending, delegated=False)
        if reply:
            self._oa_journal("arturo", reply, delegated=False)

    def _oa_floor(self, now):
        """After a barge-in, GPT-Live can keep talking through the caller (it re-spoke a whole answer over the
        operator, 2026-10-23; "why are you still talking?", 2026-10-24). Until the caller has been quiet
        OPENAI_HOLD_QUIET_S: "talkover" while that run-on lasts (dropped), "paused" once it stopped (what he
        says next may overlap them, briefly: the operator wants "mm-hmm", "okay", interjections). False after."""
        hold = self._oa_hold
        if hold and now - (getattr(self, "_oa_user_last", None) or 0.0) >= OPENAI_HOLD_QUIET_S:
            self._oa_hold = hold = False
        return hold

    def _oa_restore_held(self, now):
        """Held-back words whose audio is now playing go back in front of his line: those that arrived after the
        last dropped speech (whose audio had not come yet), within OPENAI_TEXT_LEAD_S of this audio."""
        held, self._oa_held = self._oa_held, []
        lead = "".join(d for ts, d in held if now - ts <= OPENAI_TEXT_LEAD_S)
        if not lead.strip():
            return
        with self._lock:
            if not self._oa_out_started:
                self._oa_out_started = True
                self._agent_turn += 1
            self._oa_out = lead + self._oa_out
            text, turn = self._oa_out.strip(), self._agent_turn
        if self.m.agent_text_enabled and text:
            self.m.buffer.put(self.cid, {"type": "agent_response", "text": text, "agent_turn": turn, "partial": True})

    def _oa_caller_talking(self, now):
        """Mid-line: speech energy on the uplink just now AND their words still arriving (energy alone could be
        the room, or his own voice from a speaker)."""
        last_words = getattr(self, "_oa_user_last", None) or 0.0
        return (now - self._uplink_speech_ts < OPENAI_CALLER_TALKING_S and now - last_words < OPENAI_CALLER_WORDS_S
                and bool(self._oa_user.strip()))

    def _oa_split_user_line(self):
        """He cut in with a backchannel: what they said so far is a line of its own, and their next words a new one."""
        if self.agent_mode:
            return                                     # an agent call: their line goes to the agent whole
        with self._lock:
            pending = self._oa_user.strip()
        if pending and not self._oa_early:
            self._oa_commit_user(pending, "")

    def flush_at_end(self):
        """The call is ending: words still on screen as live captions become lines, never lost (2026-10-24: the
        operator's last sentence vanished when the call ended)."""
        if self.vendor != "openai":
            return
        self._oa_cancel_force()                        # the last line is committed here, once, never also forced
        try:
            if self._oa_span_open:
                self._oa_end_span()
            with self._lock:
                pending, early = self._oa_user.strip(), self._oa_early
            if early and not pending:
                self._oa_commit_user(early[0], "", shown=True)
                self._oa_early = None
            elif pending:
                if early:
                    pending = f"{early[0]} {pending}"
                    self._oa_early = None
                self._oa_commit_user(pending, "")
        except Exception as e:  # noqa: BLE001 — an end must never fail on this
            log.warning(f"relay {self.cid}: flush at end failed: {e!r}")

    def _oa_cut_overlap(self, now):
        """What he began while the caller talks ran past a backchannel: he is talking over them. Cut it where
        they stopped hearing it, flush what is queued on the page, and drop the rest of it."""
        span_t0, span_pcm = self._span_t0, self._span_pcm
        with self._lock:
            text, self._oa_out, self._oa_out_started = self._oa_out.strip(), "", False
        self._oa_over, self._oa_held = None, []
        self._oa_hold, self._oa_hold_quiet = "talkover", 0.0
        if self.agent_mode:
            self._oa_gate = None
        log.info(f"relay {self.cid}: OPENAI-OVERLAP cut (talking over the caller) {said(self.cid, text)}")
        if text:
            text = heard_part(text, span_t0, span_pcm, now)
            if self.m.surface(self.cid) == "web":
                text = text.rstrip(" ,.;:!?-\u2014") + "--"
            with self._lock:
                self._agent_buf = [text]
            self._flush_agent_buf()
        self.m.buffer.put(self.cid, {"type": "barge_in"})

    def _oa_barge_in(self):
        """User speech during Arturo's speech: synthesize barge_in (GPT-Live sends no interruption event).
        An answer cut off mid-speech is posted to the transcript, never silently lost (gm condition 3)."""
        self._oa_barged = True
        self._oa_hold, self._oa_hold_quiet = "talkover", 0.0   # his run-on is dropped (_oa_floor)
        if self.agent_mode:
            self._oa_gate = None
        self._oa_over, self._oa_held = None, []
        span_t0, span_pcm, now = self._span_t0, self._span_pcm, time.time()
        self._log_audio_span("user_interruption", forwarded=True)
        if self.m.speaking_enabled:
            self._speak_off()
        with self._lock:
            text, self._oa_out, self._oa_out_started = self._oa_out.strip(), "", False
            ans = self._oa_answer
            answered = "" if self.agent_mode else self._oa_user.strip()   # agent call: the line goes to the agent
            last_word = getattr(self, "_oa_user_last", None)
            early = None
            if not self.agent_mode:
                early, self._oa_early = self._oa_early, None
        if early:
            # already shown final when he began: journal it with what he got out; new words start fresh
            self._oa_commit_user(early[0], text, shown=True)
            answered = ""
        # Their pending words were the line Arturo was ANSWERING only when they ended before he started and he
        # had been talking a while; a greeting that starts mid-sentence and yields at once is not an answer, and
        # their sentence goes on as one line (test_user_first_words_are_never_lost_and_a_greeting_yields_to_them).
        replying = (span_t0 is not None and last_word is not None and last_word < span_t0
                    and now - span_t0 >= OPENAI_REPLY_MIN_S)
        if answered and replying:
            # the line Arturo was answering when cut off: it ends HERE, or the interruption is appended to it
            self._oa_commit_user(answered, text)
        # The dashboard shows where Arturo was cut off ("--" at the last word) and nothing more;
        # other surfaces keep the full-answer post. The call journal keeps the full answer either way.
        web = self.m.surface(self.cid) == "web"
        if text:
            # His words run ahead of what was HEARD (audio arrives faster than it plays): cut at the heard point.
            text = heard_part(text, span_t0, span_pcm, now)
            if web:
                text = text.rstrip(" ,.;:!?-\u2014") + "--"
            with self._lock:
                self._agent_buf = [text]
            self._flush_agent_buf()
        self.m.buffer.put(self.cid, {"type": "barge_in"})
        if ans and self._last_agent_audio_ts >= ans["sent_at"]:
            self._oa_answer = None
            log.info(f"relay {self.cid}: OPENAI-INTERRUPTED answer for {said(self.cid, ans['q'])}"
                     + (" (cut-off marked, not posted: web)" if web else " posted to transcript"))
            if not web:
                self.m.buffer.put(self.cid, {"type": "agent_response", "interrupted": True, "partial": False,
                                             "text": f"(You cut in before I finished) {ans['answer']}"})
            self._oa_journal("arturo", ans["answer"], delegated=True, interrupted=True)

    # -- Agent calls: the relay, not GPT-Live, decides who answers (AGENT_* above) --
    def _oa_said_push(self, text):
        now = time.time()
        with self._lock:
            self._oa_said = [x for x in self._oa_said if now - x[0] < AGENT_SAID_TTL_S]
            self._oa_said += [(now, w) for w in (_words(p) for p in _sentences(text)) if w]

    def _oa_said_consume(self, text):
        """The sentences this read-out covered are done (it may read several in one utterance)."""
        words = _words(text)
        with self._lock:
            while self._oa_said:
                target = self._oa_said[0][1][:AGENT_MATCH_WORDS]
                n = len(target)
                if any(words[i:i + n] == target for i in range(max(0, len(words) - n + 1))):
                    self._oa_said.pop(0)
                else:
                    break

    def _oa_match(self, words, anywhere=False, now=None):
        """(index of the queued agent sentence these words read out, the word it starts at), or None. A sentence of
        AGENT_SHORT_WORDS or more may open at word 0-AGENT_LEAD_WORDS (or anywhere, `anywhere`); a shorter one only at
        word 0 and only if sent in the last AGENT_SHORT_FRESH_S. The whole queue is searched: a sentence skipped or cut
        off never blocks the next."""
        now = time.time() if now is None else now
        for i, (sent_at, target) in enumerate(self._oa_said):
            n = min(AGENT_MATCH_WORDS, len(target))
            if len(target) < AGENT_SHORT_WORDS:
                if now - sent_at > AGENT_SHORT_FRESH_S:
                    continue
                last = 0
            else:
                last = len(words) - n if anywhere else min(AGENT_LEAD_WORDS, len(words) - n)
            for off in range(0, max(-1, last) + 1):
                if off and not anywhere and not all(w in AGENT_LEAD_FILLERS for w in words[:off]):
                    break
                if _opens_with(words[off:], target, n):
                    return i, off
        return None

    def _oa_could_match(self, words):
        """Too few words yet to tell, and what there is could still open a queued sentence (after filler lead-in words,
        one slip in three allowed). Anything else is GPT-Live's own and is muted at once."""
        for _, target in self._oa_said:
            n = min(AGENT_MATCH_WORDS, len(target))
            for off in range(0, (0 if len(target) < AGENT_SHORT_WORDS else AGENT_LEAD_WORDS) + 1):
                if off and (off > len(words) or not all(w in AGENT_LEAD_FILLERS for w in words[:off])):
                    break
                rest = words[off:]
                if len(rest) >= n:
                    continue
                slips = sum(1 for x, y in zip(rest, target) if x != y)
                if slips <= (1 if n >= 3 else 0):
                    return True
        return False

    def _oa_gate_decide(self, words, now, timed_out=False):
        """For a pending utterance: "agent" (its words read out a queued agent sentence; that sentence and the ones
        before it are done), "muted", "provisional" (held past AGENT_HOLD_MAX_S with no telling words yet, while the
        agent sent a sentence in the last 10 s: played, and decided again as its words arrive), or None (wait)."""
        with self._lock:
            self._oa_said = [x for x in self._oa_said if now - x[0] < AGENT_SAID_TTL_S]
            if not self._oa_said:
                return "muted"
            hit = self._oa_match(words, now=now)
            if hit is not None:
                del self._oa_said[:hit[0] + 1]
                return "agent"
            if self._oa_could_match(words):
                if not timed_out:
                    return None
                recent = now - self._oa_said[-1][0] < 10.0
                log.info(f"relay {self.cid}: AGENT-PROVISIONAL words={len(words)} "
                         f"{'played until its words decide' if recent else 'muted (nothing sent recently)'}")
                return "provisional" if recent else "muted"
            return "muted"

    def _oa_gate_words(self):
        return _words("".join(e.get("delta") or "" for e in self._oa_gate_ev
                              if e.get("type") == "session.output_transcript.delta"))

    def _oa_agent_gate(self, d, t, now, sock):
        """Agent calls only. True: the event was held or dropped here; False: the normal path handles it (heard)."""
        audio = t == "session.output_audio.delta"
        speech = False
        if audio:
            try:
                speech = openai_live.is_speech(base64.b64decode(d.get("delta") or ""))
            except Exception:  # noqa: BLE001
                speech = False
        gate = self._oa_gate
        if gate is None:
            if audio and not speech:
                return False                           # quiet between utterances: the normal path ignores it
            if not audio and not (d.get("delta") or "").strip():
                return False
            if self._oa_spans == 0 and not self._oa_heard_caller:
                self._oa_gate = "agent"                # the greeting, before the caller has said anything
                return False
            gate = self._oa_gate = "pending"
            self._oa_gate_ev, self._oa_gate_t0, self._oa_gate_quiet = [], now, 0.0
        if gate == "agent":
            return False
        if gate == "provisional":
            # its audio plays; its words are held until they decide it: a read-out is shown and stays heard,
            # anything else is muted from here and none of its words are shown
            if not audio:
                self._oa_gate_ev.append(d)
                decision = self._oa_gate_decide(self._oa_gate_words(), now)
                if decision == "agent":
                    held, self._oa_gate_ev = self._oa_gate_ev, []
                    self._oa_gate = "agent"
                    for e in held:
                        self._dispatch_openai(e, sock)
                elif decision == "muted":
                    self._oa_mute(self._oa_gate_ev)
                    log.info(f"relay {self.cid}: AGENT-MUTED (after a provisional start)")
                return True
            return False
        if gate == "pending":
            self._oa_gate_ev.append(d)
            words = self._oa_gate_words()
            decision = self._oa_gate_decide(words, now, timed_out=now - self._oa_gate_t0 >= AGENT_HOLD_MAX_S)
            if decision is None:
                return True
            if decision in ("agent", "provisional"):
                # what was held plays now, in order, through this gate again (a provisional one re-reads its words)
                held, self._oa_gate_ev = self._oa_gate_ev, []
                self._oa_gate = decision
                for e in held:
                    self._dispatch_openai(e, sock)
                return True
            self._oa_mute([e for e in self._oa_gate_ev if e.get("type") == "session.output_transcript.delta"])
            log.info(f"relay {self.cid}: AGENT-MUTED GPT-Live's own words {said(self.cid, ' '.join(words))}")
            return True
        # muted: dropped. Its words are still read: a queued agent sentence starting inside it switches it to heard
        if not audio:
            prev = "".join(e.get("delta") or "" for e in self._oa_gate_ev
                           if e.get("type") == "session.output_transcript.delta")
            self._oa_gate_ev.append(d)
            with self._lock:
                hit = self._oa_match(self._oa_gate_words(), anywhere=True, now=now)
                if hit is not None:
                    del self._oa_said[:hit[0] + 1]
            if hit is not None:
                self._oa_gate, self._oa_gate_ev = "agent", []
                # the shown line starts where the agent's sentence does: the words before this delta, from there
                starts = [mo.start() for mo in _WORD_RE.finditer((prev + (d.get("delta") or "")).lower().replace("\u2019", "'"))]
                at = starts[hit[1]] if hit[1] < len(starts) else len(prev)
                with self._lock:
                    self._oa_out, self._oa_out_started = (prev[at:] if at < len(prev) else ""), False
                if at > len(prev):
                    d["delta"] = " " + (d.get("delta") or "")[at - len(prev):]   # it starts inside this fragment
                log.info(f"relay {self.cid}: AGENT-UNMUTED: the agent's sentence began inside a muted utterance")
                return False
            return True
        if speech:
            self._oa_gate_quiet = 0.0
        else:
            self._oa_gate_quiet += len(base64.b64decode(d.get("delta") or "")) / BYTES_PER_S
            if self._oa_gate_quiet >= OPENAI_SPAN_TAIL_S:
                self._oa_gate, self._oa_gate_quiet, self._oa_gate_ev = None, 0.0, []
        return True

    def _oa_close_span_silently(self):
        """An utterance turned out to be GPT-Live's own while a span is open: the span ends with nothing of it shown,
        journaled or counted as read out, so the call is not left 'speaking' (the next span starts clean)."""
        with self._lock:
            self._oa_out, self._oa_out_started = "", False
        if self._oa_span_open:
            self._oa_end_span()

    def _oa_mute(self, keep):
        self._oa_close_span_silently()                 # resets the gate: set muted after it
        self._oa_gate, self._oa_gate_ev, self._oa_gate_quiet = "muted", keep, 0.0
        self._oa_spans += 1

    def _oa_cancel_force(self):
        with self._lock:
            t, self._oa_force_timer = self._oa_force_timer, None
        if t:
            t.cancel()

    def _oa_arm_force(self):
        """(Re)start the wait for the caller's quiet: AGENT_FORCE_QUIET_S after their last word, the line goes."""
        if not self.agent_mode or self._closed:
            return
        t = threading.Timer(AGENT_FORCE_QUIET_S, self._oa_force_fire)
        t.daemon = True
        with self._lock:
            old, self._oa_force_timer = self._oa_force_timer, t
        if old:
            old.cancel()
        t.start()

    def _oa_force_fire(self):
        """The caller's line is over: it goes to the agent's session (the same turn a delegation would run). Taken under
        the lock, so a delegation of the same words finds nothing (AGENT-DELEG-EMPTY), and the line goes once."""
        if self._closed:
            return
        now = time.time()
        with self._lock:
            last = getattr(self, "_oa_user_last", None) or 0.0
            if self._oa_user.strip() and now - last < AGENT_FORCE_QUIET_S - 0.05:
                rearm, q = True, ""
            else:
                rearm = False
                pending, early = self._oa_user.strip(), self._oa_early
                self._oa_user, self._oa_early = "", None
                if early:
                    q, turn = (f"{early[0]} {pending}".strip() if pending else early[0]), early[1]
                else:
                    q, turn = pending, self._turn_no
                    if q:
                        self._turn_no += 1
                self._rev = 0
                if q:
                    self._oa_hist.append({"role": "user", "content": q})
        if rearm:
            self._oa_arm_force()
            return
        if not q:
            return
        if not early:
            self.m.replay_log(self.cid).add("user", q)
            self.m.buffer.put(self.cid, {"type": "user_transcript", "text": q, "turn": turn})
        log.info(f"relay {self.cid}: AGENT-FORCED {said(self.cid, q)}")
        threading.Thread(target=self._oa_agent_turn, args=(self.sock, None, q), daemon=True,
                         name=f"agent-turn-{self.cid[:8]}").start()

    def _oa_agent_turn(self, sock, did, q):
        """Worker, for a call in agent mode: the words go into the agent's own session (the typed path) and its reply
        is spoken as it streams, sentence by sentence on this delegation; a long turn's rest out of band."""
        ac = self.m.agent_calls
        seat = self.agent
        self.touch_call()
        if ac.in_dev(seat):
            # Dev: never forced out. The caller hears why, and the call bar offers Back to chat; the next turn after it
            # goes to the agent's own session.
            self.m.buffer.put(self.cid, {"type": "agent_in_dev", "agent": seat})
            self._oa_said_push(ac.DEV_LINE)
            for f in openai_live.commentary_frames(did, ac.DEV_LINE):
                try:
                    sock.send(f)
                except Exception:  # noqa: BLE001
                    return
            self._oa_journal("user", q, agent=seat)
            self._oa_journal("assistant", ac.DEV_LINE, agent=seat)
            try:
                ac.record_turn({"seat": seat, "ack": None, "outcome": "in_dev"}, self.cid)
            except Exception:  # noqa: BLE001
                pass
            log.info(f"relay {self.cid}: AGENT-TURN {seat} in Dev: asked to go back to chat")
            return

        def say(text):
            text = self.m.scrub(text)
            self._oa_said_push(text)                   # before it is sent: its utterance is heard (_oa_agent_gate)
            try:
                for f in openai_live.commentary_frames(did, text):
                    sock.send(f)
            except Exception as e:  # noqa: BLE001 — the socket died; its own recovery runs elsewhere
                log.warning(f"relay {self.cid}: agent-call commentary send failed: {e!r}")
                return
            with self._lock:
                self._oa_hist.append({"role": "assistant", "content": text})

        def say_later(text):
            self._oa_said_push(self.m.scrub(text))
            self.oa_speak(text, echo=True)
        if not getattr(self, "_agent_warm_said", False):
            self._agent_warm_said = True           # once per call, at its first turn
            try:
                line = ac.warm_line(seat)
            except Exception:  # noqa: BLE001
                line = None
            if line:
                say(line)
        deliver = ac.deliver
        if self.agent_voice:
            # the agent knows the line was said on the call and its reply is spoken; the chat mirror skips this turn
            # (it is spoken here, as it streams)
            key = " ".join(q.split())
            with self._lock:
                c = self._voice_turns.setdefault(key, [0, 0.0])
                c[0], c[1] = c[0] + 1, time.time()
            deliver = lambda s, t: ac.deliver(s, f"{t} {ac.VOICE_SAID_TAG}")  # noqa: E731
        try:
            rec = ac.run_turn(seat, q, deliver=deliver, tail=ac.EventTail(ac.events_path(seat)), say=say,
                              say_out_of_band=say_later, page=getattr(self, "page_context", None),
                              ack_after=ac.ack_after_s(seat), ended=lambda: self._closed)
        except Exception as e:  # noqa: BLE001 — a failure is said, never silence
            log.error(f"relay {self.cid}: agent turn failed: {e!r}")
            say("Something went wrong passing that to my session.")
            if self.agent_voice:
                self._voice_turn_done(" ".join(q.split()))
            return
        if self.agent_voice and rec.get("outcome") in ("empty", "slash_refused", "not_delivered", "failed"):
            self._voice_turn_done(" ".join(q.split()))     # never reached the session: no reply to skip
        try:
            ac.record_turn(rec, self.cid)
        except Exception:  # noqa: BLE001
            pass
        self._oa_journal("user", q, agent=seat)
        if rec.get("spoken"):
            self._oa_journal("assistant", rec["spoken"], agent=seat)
        self._oa_answer = {"id": did, "q": q, "answer": rec.get("spoken") or "", "sent_at": time.time()}
        log.info(f"relay {self.cid}: AGENT-TURN {seat} ack={rec.get('ack')} first_speech_s={rec.get('first_speech_s')} "
                 f"tool={rec.get('tool_started')} turn_s={rec.get('turn_s')} outcome={rec.get('outcome')}")

    def _oa_delegate(self, sock, did, q, msgs):
        """Worker: our CLM answers the delegated turn; the reply goes back as commentary on the same id. On a call in
        agent mode the agent's own session answers instead (_oa_agent_turn)."""
        if self.agent_mode or self.agent_voice:
            return self._oa_agent_turn(sock, did, q)
        ans = ""
        fn = getattr(self.m, "openai_delegate", None)
        try:
            ans = (fn(self.cid, msgs) if fn else "") or ""
        except Exception as e:  # noqa: BLE001 — a backend failure becomes an explicit spoken "nothing found"
            log.error(f"relay {self.cid}: openai delegation failed: {e!r}")
        ans = self.m.scrub(ans)                    # a key is never spoken (the last line of defence)
        frames = openai_live.commentary_frames(did, ans)
        spoken = json.loads(frames[0])["content"] if len(frames) == 1 else ans.strip()
        try:
            for f in frames:
                sock.send(f)
        except Exception as e:  # noqa: BLE001 — the socket died; the reader's socket_down owns recovery
            log.warning(f"relay {self.cid}: openai commentary send failed: {e!r}")
            return
        with self._lock:
            self._oa_hist.append({"role": "assistant", "content": spoken})
        self._oa_answer = {"id": did, "q": q, "answer": spoken, "sent_at": time.time()}
        log.info(f"relay {self.cid}: OPENAI-DELEGATION {did} answered ({len(spoken)} chars, {len(frames)} append(s))")

    def _oa_journal(self, role, text, **meta):
        hook = getattr(self.m, "journal_hook", None)
        if self.agent_mode or self.agent_voice:
            meta.setdefault("agent", self.agent)   # every line of the call says whose call it is
        if hook:
            try:
                hook(self.cid, role, text, **meta)
            except Exception as e:  # noqa: BLE001 — journaling never breaks the call
                log.warning(f"relay {self.cid}: openai journal hook failed: {e!r}")

    def _dispatch_el(self, d, sock):
        t = d.get("type", "")
        self.m.registry.touch(self.cid)
        if t == "ping":
            eid = (d.get("ping_event") or {}).get("event_id")
            try:
                sock.send(json.dumps({"type": "pong", "event_id": eid}))
            except Exception:
                pass
            return
        if t == "user_transcript":
            self._touch_activity()       # C2
            if self.m.speaking_enabled:
                self._speak_off()        # turn boundary: agent's turn is over
            text = ((d.get("user_transcription_event") or {}).get("user_transcript") or "").strip()
            if text:
                self.m.replay_log(self.cid).add("user", text)
            with self._lock:
                turn_no = self._turn_no
                self._turn_no += 1
            if self.partials:
                self.partials.turn_final()      # EL final supersedes + closes the partial sequence
                self.partials.turn_start()      # engine counter advances in lockstep with _turn_no
            self.turn_pcm.end_turn()
            # `turn` matches the turn's user_partial events — the client swaps partial->final
            # keyed on it and drops any partial at/before the last committed final.
            self.m.buffer.put(self.cid, {"type": "user_transcript", "text": text, "turn": turn_no})
            return
        if t == "agent_response":
            self._touch_activity()       # C2
            text = ((d.get("agent_response_event") or {}).get("agent_response") or "").strip()
            if text:
                self.m.replay_log(self.cid).add("agent", text)
            self.m.buffer.put(self.cid, {"type": "agent_response", "text": text})
            return
        if t == "interruption":
            if self.m.speaking_enabled:
                self._speak_off()        # speaking:false lands BEFORE barge_in
            # barge-in: tell the watch to flush its playback queue
            self.m.buffer.put(self.cid, {"type": "barge_in"})
            return
        if t == "audio":
            # C2 REQUIRED: TTS audio streams for seconds after the one agent_response — without
            # this touch, idle-close could fire MID-AGENT-SPEECH and cut Arturo off.
            self._touch_activity()
            if self.m.speaking_enabled:
                self._speak_on_audio()
            audio_b64 = ((d.get("audio_event") or {}).get("audio_base_64") or "")
            self.m.buffer.put(self.cid, {"type": "audio", "audio": audio_b64})
            return
        if t == "conversation_initiation_metadata":
            # criterion #5 (EL<->our conv_id mapping): EL's socket-path custom-LLM callbacks
            # carry EL's own conversation id (or NOTHING — smoke-proven msg_2c36c4d2), never
            # ours. Learn EL's id here so the journal/replay seams can resolve back to OUR id.
            el_id = ((d.get("conversation_initiation_metadata_event") or {}).get("conversation_id") or "")
            if el_id:
                self.m.map_el_id(el_id, self.cid)
            self.m.buffer.put(self.cid, {"type": t})
            return
        # anything else: pass through typed (agent_response_correction, ...)
        self.m.buffer.put(self.cid, {"type": t or "unknown"})


# --- surface stamping (DEC-1789341362142252, X-Surface; UA sub-choice superseded, gm msg_b40c6ccf) ---
# The phone sends `X-Surface: phone` on every relay request (Sources/RelayClient/RelayTransport.swift:108,
# set by iOS RelayVoiceEngine.swift:59); the watch sends no header. The gateway forwards X-Surface to
# the /ptt/stream/audio endpoint, which passes it to feed_audio(surface_device=). A MISSING header is the
# watch (it sends none); known values are kept exactly; anything else is 'unknown', never silently 'watch'
# (gm msg_c0e18d14: Quest calls were journaled as watch). Attribution is set ONCE at holder creation.
_KNOWN_SURFACES = ("phone", "watch", "quest", "ipad", "mac", "web")   # web = the dashboard call (relay_live_bridge)


def normalize_surface(val):
    """Map a raw X-Surface header value to a device: missing -> 'watch'; known -> itself; else 'unknown'."""
    v = (val or "").strip().lower()
    if not v:
        return "watch"
    return v if v in _KNOWN_SURFACES else "unknown"


def journal_surface(relay_surface, active_surface_fallback):
    """Build the journal's surface dict. A relay call (relay_surface in phone/watch) attributes from
    the relay registry and does NOT consult active-surface.json (which stays the watch-only writer);
    a non-relay call (relay_surface None) falls back to the active-surface reader."""
    if relay_surface in _KNOWN_SURFACES or relay_surface == "unknown":
        return {"device": relay_surface, "via": "relay"}
    return active_surface_fallback()


def heard_part(text, span_t0, span_pcm, now):
    """The part of a reply's text the caller had HEARD when they cut in: playback started at span_t0 and runs
    in real time, while span_pcm bytes of audio had been sent for these words. Whole words, never empty."""
    words = (text or "").split()
    if not words or span_t0 is None or span_pcm <= 0:
        return text
    sent_s, heard_s = span_pcm / BYTES_PER_S, max(0.0, now - span_t0)
    if heard_s >= sent_s:
        return text
    keep = max(1, math.ceil(len(words) * heard_s / sent_s))     # a word begun counts as heard
    return " ".join(words[:keep])


def _partials_engine(manager, cid):
    """The EL live-partials engine for one conversation: windowed + budget-capped per call, and every billed window
    counted in the daily ledger (partials_ledger: one alarm line when a day passes its limit)."""
    return ptt_stream.PartialsEngine(
        scribe_fn=manager.scribe_fn,
        emit_fn=lambda e: manager.buffer.put(cid, e),
        cadence_s=manager.partials_cadence_s, bytes_per_s=BYTES_PER_S,
        on_billed=partials_ledger.submit)


class RelayManager:
    """All live relay conversations. Sole owner of registry/buffer/surface/replay state."""

    def __init__(self, socket_factory=None, on_finalize=None, cap=3, idle_ttl_s=1800,
                 partials_enabled=None, partials_cadence_s=1.5, scribe_fn=None,
                 tombstone_ttl_s=600, connect_cooldown_s=2.0,
                 factories=None, vendor_fn=None, vendor_check=None,
                 hume_session_s=HUME_MAX_SESSION_S, usage=None,
                 idle_close=None, idle_close_s=None, vad_rms_floor=None,
                 soft_reopen_s=SOFT_REOPEN_S_DEFAULT,
                 speaking_enabled=None, speak_idle_ms=SPEAK_IDLE_MS,
                 refusal_ttl_s=600.0,
                 orphan_end=None, orphan_end_s=None, orphan_sweep_s=10.0,
                 agent_text_enabled=None):
        # The downlink FIR's scipy import + filter design (~1 s cold) happen in the background now,
        # so neither a holder's connect nor the first reply chunk waits for them (hume_audio.warm).
        hume_audio.warm_async()
        self.socket_factory = socket_factory or _default_socket_factory
        self.factories = dict(factories or {})
        self.factories.setdefault("hume", hume_socket_factory)
        self.factories.setdefault("openai", openai_live.openai_socket_factory)
        # Injected sockets mean "only these vendors exist": fall back only among them, never to a default factory
        # that dials the real vendor. The live manager (nothing injected) falls back across every vendor.
        _injected = set(factories or ()) | ({"elevenlabs"} if socket_factory is not None else set())
        self.fallback_order = tuple(v for v in FALLBACK_ORDER if not _injected or v in _injected)
        self.openai_delegate = None   # (cid, messages) -> reply text: the proxy wires its own CLM endpoint
        self.agent_calls = None       # services/arturo/agent_call (the proxy wires it): calls answered by the agent
        self.journal_hook = None      # (cid, role, text, **meta): the proxy wires its call journal
        # B1 hermeticity pin: a test-injected EL socket_factory with NO vendor plumbing must
        # never read the live vendor file (or touch the network) — pin it to elevenlabs so the
        # 25-test EL baseline stays hermetic even with state/voice-vendor.json={'vendor':'hume'}.
        _pinned = socket_factory is not None and factories is None
        self.vendor_fn = vendor_fn or ((lambda: "elevenlabs") if _pinned else voice_vendor.get_vendor)
        self.vendor_check = vendor_check or ((lambda v: "") if _pinned
                                             else voice_vendor.unavailable_reason)
        self.hume_session_s = hume_session_s
        self.usage = usage                 # Task-9 relay-integration wires add_seconds in end()
        self._conv_started = {}            # conversation_id -> monotonic start ts (usage, once)
        # idle-close (ARTURO_STREAM_IDLE_CLOSE, default OFF => byte-identical lifecycle)
        self.idle_close = idle_close_enabled() if idle_close is None else idle_close
        self.idle_close_s = (float(os.environ.get("ARTURO_IDLE_CLOSE_S", IDLE_CLOSE_S_DEFAULT))
                             if idle_close_s is None else idle_close_s)
        self.scrub = lambda text: text      # the proxy sets its key vault here: nothing spoken carries a key
        self.vad_rms_floor = (float(os.environ.get("ARTURO_VAD_RMS_FLOOR", VAD_RMS_FLOOR_DEFAULT))
                              if vad_rms_floor is None else vad_rms_floor)
        self.soft_reopen_s = soft_reopen_s
        # agent_speaking boundary (ARTURO_STREAM_SPEAKING, default OFF => byte-identical)
        self.speaking_enabled = (globals()["speaking_enabled"]()
                                 if speaking_enabled is None else speaking_enabled)
        self.speak_idle_ms = speak_idle_ms
        # Hume reply-text streaming (ARTURO_STREAM_AGENT_TEXT, default OFF => byte-identical)
        self.agent_text_enabled = (globals()["agent_text_enabled"]()
                                   if agent_text_enabled is None else agent_text_enabled)
        # Vendor credit/auth refusal cache (ios msg_bf132099): a live refusal (EL 3000 close,
        # Hume E0300 error event) blocks NEW conversations on that vendor VISIBLY at claim
        # (spec §6) until the TTL lapses or a healthy frame proves recovery.
        self.refusal_ttl_s = refusal_ttl_s
        self._vendor_refusals = {}     # vendor -> (message, ts)
        # Orphan reaper (ios msg_3107d68b: watch app died mid-call, socket+journal burned
        # until a manual /end). An orphan = NO uplink POST and NO events poll for
        # orphan_end_s -> full end(). Distinct from idle-close: a quiet-but-ALIVE client
        # keeps polling/POSTing silence and is never reaped.
        self.orphan_end = (os.environ.get("ARTURO_ORPHAN_END", "") == "1"
                           if orphan_end is None else orphan_end)
        self.orphan_end_s = (float(os.environ.get("ARTURO_ORPHAN_END_S", "60"))
                             if orphan_end_s is None else orphan_end_s)
        self._orphan_sweep_s = orphan_sweep_s
        self._last_contact = {}        # conversation_id -> last feed/poll ts
        self._shutdown = False
        # Daemon registry (gm msg_1f417cdd): /proc/<pid>/task/*/comm does NOT carry Python
        # thread names, so liveness gates need an in-process record + a startup log line.
        self.daemons = []
        if self.orphan_end:
            threading.Thread(target=self._orphan_sweeper, daemon=True,
                             name="relay-orphan-sweeper").start()
            self.daemons.append("orphan-sweeper")
            log.info(f"relay: orphan sweeper started ({self.orphan_end_s:.0f}s threshold)")
        self.on_finalize = on_finalize or (lambda cid: None)
        self.registry = ptt_stream.StreamRegistry(cap=cap, idle_ttl_s=idle_ttl_s)
        self.buffer = ptt_stream.EventBuffer()
        self.partials_enabled = (globals()["partials_enabled"]()
                                 if partials_enabled is None else partials_enabled)
        self.partials_cadence_s = partials_cadence_s
        self.scribe_fn = scribe_fn or _default_scribe
        self.tombstone_ttl_s = tombstone_ttl_s
        self.connect_cooldown_s = connect_cooldown_s
        self._holders = {}
        self._surface = {}          # conversation_id -> "watch" (relay knowledge beats inference)
        self._replay = {}           # conversation_id -> ReplayLog
        self._needs_replay = set()
        self._el_map = {}           # EL conversation id -> OUR conversation_id (criterion #5)
        self._tombstones = {}       # conversation_id -> end ts; TTL-bounded resurrection guard
        self._lock = threading.Lock()

    def map_el_id(self, el_id, conversation_id):
        with self._lock:
            self._el_map[el_id] = conversation_id

    def _orphan_sweeper(self):
        while not self._shutdown:
            time.sleep(min(self._orphan_sweep_s, max(self.orphan_end_s / 4, 0.05)))
            if self._shutdown:
                return
            now = time.time()
            with self._lock:
                orphans = [cid for cid in self._holders
                           if now - self._last_contact.get(cid, now) > self.orphan_end_s]
            for cid in orphans:
                log.warning(f"relay {cid}: ORPHANED (no uplink/poll for "
                            f"{self.orphan_end_s:.0f}s) — ending conversation")
                try:
                    self.end(cid)
                except Exception as e:
                    log.error(f"relay {cid}: orphan end failed: {e!r}")

    def record_vendor_refusal(self, vendor, message):
        with self._lock:
            self._vendor_refusals[vendor] = (message, time.time())

    def vendor_refusal(self, vendor):
        """The cached live refusal for a vendor, or None (TTL-pruned: self-healing)."""
        with self._lock:
            entry = self._vendor_refusals.get(vendor)
            if entry is None:
                return None
            message, ts = entry
            if time.time() - ts >= self.refusal_ttl_s:
                del self._vendor_refusals[vendor]
                return None
            return message

    def clear_vendor_refusal(self, vendor):
        with self._lock:
            self._vendor_refusals.pop(vendor, None)

    def prune_el_ids(self, conversation_id):
        """I3: drop a conversation's EL-id mappings (idle-close makes them historical; the next
        session's metadata re-maps). Bounds _el_map across repeated idle cycles."""
        with self._lock:
            for el_id in [k for k, v in self._el_map.items() if v == conversation_id]:
                del self._el_map[el_id]

    def verify_clm(self, conversation_id, token):
        """A custom-LLM callback's extra-body id is believed only for a LIVE relay call presenting that
        call's own token (_el_client_data); anything else is not this call."""
        if not conversation_id:
            return False
        with self._lock:
            live = conversation_id in self._surface
        return live and not self._tombstoned(conversation_id) and clm_token_ok(conversation_id, token)

    def resolve(self, callback_conv_id):
        """Resolve a custom-LLM callback's conversation id to OUR conversation_id: our own id
        passes through (live only); EL's id resolves via the metadata mapping; unknown -> None."""
        if not callback_conv_id:
            return None
        with self._lock:
            if callback_conv_id in self._surface:
                return callback_conv_id
            return self._el_map.get(callback_conv_id)

    def sole_live(self):
        """The single live relay conversation, or None when zero/ambiguous. The id-less-callback
        fallback (EL socket callbacks may carry NO conversation id at all — smoke-proven):
        single-user reality makes one-live unambiguous; >=2 refuses attribution."""
        with self._lock:
            return next(iter(self._surface)) if len(self._surface) == 1 else None

    def _tombstoned(self, conversation_id, now=None):
        """True if this id was ended within the TTL. Opportunistically prunes lapsed entries so
        the map cannot grow unbounded and so an id becomes reusable once its TTL passes."""
        now = time.time() if now is None else now
        with self._lock:
            for cid in [c for c, ts in self._tombstones.items() if now - ts >= self.tombstone_ttl_s]:
                del self._tombstones[cid]
            ts = self._tombstones.get(conversation_id)
            return ts is not None and now - ts < self.tombstone_ttl_s

    # -- api --
    def feed_audio(self, conversation_id, pcm, surface_device=None, agent=None):
        # An ENDED conversation must never be resurrected by a late uplink callback (build-206
        # kept POSTing ~43s past End). Reject the tombstoned id outright -> route 410 (hard stop)
        # rather than re-claiming the slot and re-creating a holder that sole_live() then trips on.
        if os.environ.get(UPLINK_TAP_FLAG, "") == "1" and str(conversation_id) not in _NO_TAP \
                and not _private_tap_block(conversation_id):
            _uplink_tap(conversation_id, pcm)     # before ANY gating: exactly what arrived
        if self._tombstoned(conversation_id):
            return {"ok": False, "error": "ended"}
        # Vendor read + refuse BEFORE claim/lock (spec §6 / grain-review S1): a NEW conversation
        # on an unavailable vendor is refused VISIBLY with the reason — no holder, no registry
        # claim, no socket. A LIVE holder keeps the vendor it started with (flips take effect
        # on the next conversation), so mid-call feeds are never refused by a preference flip.
        with self._lock:
            live = self._holders.get(conversation_id)
        fell = None
        if live is None:
            vendor = self.vendor_fn()
            why = self._vendor_blocked(vendor)
            if why:
                # the next vendor that can serve, for this call only; none -> refused VISIBLY with the reason
                alt = next((v for v in self.fallback_order if v != vendor and not self._vendor_blocked(v)), None)
                if alt is None:
                    return {"ok": False, "error": "vendor_unavailable", "message": why}
                fell, vendor = (vendor, alt, why), alt
        else:
            vendor = live.vendor
        if not self.registry.claim(conversation_id):
            return {"ok": False, "error": "capacity"}    # REJECT-NEW; live never evicted
        with self._lock:
            h = self._holders.get(conversation_id)
            created = h is None
            if h is None:
                h = self._holders[conversation_id] = _Holder(conversation_id, self, vendor, agent=agent)
                _dev = normalize_surface(surface_device)
                self._surface[conversation_id] = _dev      # stamped ONCE at creation (first chunk's X-Surface)
                log.info(f"surface: cid={conversation_id[:8]} device={_dev} x_surface={surface_device or '-'}")
                self._conv_started[conversation_id] = time.time()
                mint_clm_token(conversation_id)        # the call's own token (ARTURO_RELAY_CLM_ID), before any socket
            self._last_contact[conversation_id] = time.time()
        h.touch_call()
        h.feed(pcm)
        if fell and created:
            self._note_fallback(conversation_id, *fell)
        return {"ok": True}

    def _vendor_blocked(self, vendor):
        """"" or why a NEW conversation cannot start on `vendor`: no keys / no credit (vendor_check, which asks the
        shared health check), a live credit/auth refusal cached from the socket path (spec §6), or its daily cap
        (spec §4.6: live calls run to completion; only fresh claims stop)."""
        reason = self.vendor_check(vendor)
        if reason:
            return reason
        refusal = self.vendor_refusal(vendor)
        if refusal:
            return refusal
        if self.usage is not None and self.usage.over_cap(vendor):
            return f"{vendor} daily voice cap reached"
        return ""

    def _note_fallback(self, cid, chosen, used, why):
        name = voice_vendor.PROVIDER.get(used, used)
        msg = f"{why}, so this call uses {name}."
        log.warning(f"relay {cid}: VENDOR-FALLBACK {chosen} -> {used}: {why} (stored preference unchanged)")
        self.buffer.put(cid, {"type": "vendor_fallback", "from": chosen, "to": used, "message": msg})
        _record_vendor_miss(cid, chosen, used, why)
        if used == "hume":                        # Hume speaks a given line verbatim (assistant_input)
            threading.Thread(target=self._say_fallback, args=(cid, msg), daemon=True,
                             name="vendor-fallback-say").start()

    def _say_fallback(self, cid, msg, sleep=time.sleep, clock=time.monotonic):
        end = clock() + FALLBACK_SAY_FOR_S
        while clock() < end:
            r = self.try_speak(cid, msg)
            if r in ("spoken", "gone"):
                return r
            sleep(0.5)
        log.info(f"relay {cid}: VENDOR-FALLBACK line not spoken (the app showed it)")
        return None

    def note_clm_reply(self, conversation_id, text, request_t0, streamed_at=None):
        """HUME-RECOVERY entry point (flag ARTURO_HUME_RECOVERY, default on in run.sh)."""
        if os.environ.get("ARTURO_HUME_RECOVERY", "1") != "1" or not (text or "").strip():
            return False
        with self._lock:
            h = self._holders.get(conversation_id)
        if h is None or h.vendor != "hume":
            return False
        h.note_reply(text, request_t0, time.time() if streamed_at is None else streamed_at)
        return True

    def note_clm_request(self, conversation_id, request_t0, user_text):
        """SUPERSEDE entry point for HUME-RECOVERY: called when a Hume CLM request begins."""
        if os.environ.get("ARTURO_HUME_RECOVERY", "1") != "1":
            return False
        with self._lock:
            h = self._holders.get(conversation_id)
        if h is None or h.vendor not in SUPERSEDE_VENDORS:
            return False
        h.note_request(request_t0, user_text)
        return True

    # ASYNC-HOLD (gm msg_2c161950 (iii)): background work waits until the turn has settled.
    ASYNC_HOLD_MIN_S = 2.0       # never dispatch sooner: Hume's next final can follow quickly
    ASYNC_HOLD_QUIET_S = 2.0     # the operator silent (speech-level uplink / finals) at least this long
    ASYNC_HOLD_MAX_S = 20.0      # cap: a very long turn still gets its work done
    ASYNC_HOLD_POLL_S = 0.25

    def wait_turn_settled(self, conversation_id, request_t0, clock=time.time, sleep=time.sleep):
        """'superseded' | 'settled' | 'timeout' | 'gone'. Blocks the CALLER (a background
        thread) until the Hume turn that asked for async work has settled. 'superseded' = a
        newer, DIFFERENT request began: the work was asked for by a fragment, never run it.
        'gone' = no live Hume holder for the call: nothing to wait on, dispatch at once."""
        start = clock()
        while True:
            with self._lock:
                h = self._holders.get(conversation_id)
            if h is None or h.vendor not in SUPERSEDE_VENDORS:
                return "gone"
            if h.superseded_since(request_t0):
                return "superseded"
            now = clock()
            if now - start >= self.ASYNC_HOLD_MIN_S and now - h._last_user_ts >= self.ASYNC_HOLD_QUIET_S:
                return "settled"
            if now - start >= self.ASYNC_HOLD_MAX_S:
                return "timeout"
            sleep(self.ASYNC_HOLD_POLL_S)

    def try_speak(self, conversation_id, text, user_quiet_s=2.5, margin_s=0.8, now=None):
        """VOICE-RESULTS: 'spoken' | 'wait:<reason>' | 'gone' (call ended / never live here).
        The caller owns the Telegram fallback for 'gone' and for anything it gives up on."""
        now = time.time() if now is None else now
        with self._lock:
            h = self._holders.get(conversation_id)
        if h is None or self._tombstoned(conversation_id, now) or self.is_ended(conversation_id):
            return "gone"
        why = h.speak_gate(now, user_quiet_s, margin_s)
        if why == "no-socket":
            return "gone" if h._closed else "wait:no-socket"
        if why:
            return "wait:" + why
        return "spoken" if h.speak_text(text, now) else "wait:send-failed"

    def events(self, conversation_id, cursor=0):
        self.registry.touch(conversation_id)
        with self._lock:
            if conversation_id in self._holders:
                self._last_contact[conversation_id] = time.time()   # a polling client is ALIVE
        return self.buffer.since(conversation_id, cursor)

    def end(self, conversation_id):
        with self._lock:
            live = self._holders.get(conversation_id)
        if live is not None:
            live.flush_at_end()               # its last words reach the transcript before the buffer drops
        with self._lock:
            h = self._holders.pop(conversation_id, None)
            started = self._conv_started.pop(conversation_id, None)
            self._last_contact.pop(conversation_id, None)
            self._surface.pop(conversation_id, None)
            self._replay.pop(conversation_id, None)
            self._needs_replay.discard(conversation_id)
            for el_id in [k for k, v in self._el_map.items() if v == conversation_id]:
                del self._el_map[el_id]
            self._tombstones[conversation_id] = time.time()   # block late-callback resurrection
        drop_clm_token(conversation_id)     # an ended call's token never names a call again
        self.buffer.drop(conversation_id)   # downlink hygiene: a reused cid at cursor=0 must
                                            # never replay this dead conversation's events
        self.registry.release(conversation_id)
        if h is None:
            return False
        if self.agent_text_enabled:
            # by-effect proof for the streamed reply-text contract (ios msg_3a5b4d4b): the
            # proxy access log carries no event bodies, so surface the counters at end.
            log.info(f"relay {conversation_id}: agent_response counters — "
                     f"partials={h.ar_partials} finals={h.ar_finals}")
        if h.poll_lags:
            pl = sorted(x[0] if isinstance(x, tuple) else x for x in h.poll_lags)
            # lag by backlog depth: <=8 audio events pending fits one page; >8 needs extra polls
            def _p50(v):
                v = sorted(v)
                return f"{v[len(v) // 2]:.2f}s(n={len(v)})" if v else "-"
            shallow = [x[0] for x in h.poll_lags if isinstance(x, tuple) and x[1] <= 8]
            deep = [x[0] for x in h.poll_lags if isinstance(x, tuple) and x[1] > 8]
            log.info(f"relay {conversation_id}: POLL-LAG audio polls n={len(pl)} "
                     f"p50={pl[len(pl) // 2]:.2f}s p90={pl[int(0.9 * len(pl))]:.2f}s max={pl[-1]:.2f}s "
                     f"by_depth p50 <=8:{_p50(shallow)} >8:{_p50(deep)}")
        # Task 9: ONE usage record per conversation, keyed on _conv_started — resumes/reconnects
        # never split a call; add_seconds is fire-and-forget on alerts so this cannot block end().
        if self.usage is not None and started is not None:
            try:
                self.usage.add_seconds(h.vendor, time.time() - started)
            except Exception as e:
                log.error(f"relay usage record failed ({conversation_id}): {e}")
        h.close()
        try:
            self.on_finalize(conversation_id)            # server-driven finalize (no 900s wait)
        except Exception as e:
            log.error(f"relay finalize error ({conversation_id}): {e}")
        return True

    def agent_mode(self, conversation_id) -> bool:
        """The call is an agent's own (either mode, decided at its first chunk): it lives in that agent's chat."""
        with self._lock:
            h = self._holders.get(conversation_id)
        return bool(h is not None and (h.agent_mode or h.agent_voice))

    def agent_voice_seat(self, conversation_id):
        """The agent GPT-Live is speaking as on this call ("voice" mode), or None. A callback's id is resolved."""
        cid = self.resolve(conversation_id) or conversation_id
        with self._lock:
            h = self._holders.get(cid) if cid else None
        return h.agent if h is not None and h.agent_voice else None

    def is_ended(self, conversation_id):
        """Tombstoned-within-TTL check for the routes (the events route 410s an ended cid)."""
        return self._tombstoned(conversation_id)

    def surface(self, conversation_id):
        with self._lock:
            return self._surface.get(conversation_id)

    def speak(self, conversation_id, say, note=None, echo=True):
        """Have Arturo say `say` on this live call at the next pause (GPT-Live only: the other vendors have no
        way in). Runs on a worker thread; returns whether it was queued."""
        with self._lock:
            h = self._holders.get(conversation_id)
        if h is None or h.vendor != "openai" or not (say or "").strip():
            return False
        threading.Thread(target=h.oa_speak, args=(say.strip(),), kwargs={"note": note, "echo": echo},
                         daemon=True, name=f"openai-speak-{conversation_id[:8]}").start()
        return True

    def replay_log(self, conversation_id):
        with self._lock:
            return self._replay.setdefault(conversation_id, ptt_stream.ReplayLog())

    def mark_needs_replay(self, conversation_id):
        with self._lock:
            self._needs_replay.add(conversation_id)

    def replay_block(self, conversation_id):
        """Consume-once reconnect context for the custom-LLM callback seam."""
        with self._lock:
            if conversation_id not in self._needs_replay:
                return ""
            self._needs_replay.discard(conversation_id)
            turns = self._replay.get(conversation_id)
        return ptt_stream.replay_context_block(turns.recent() if turns else [])

    def shutdown(self):
        self._shutdown = True
        with self._lock:
            holders = list(self._holders.values())
            self._holders.clear()
        for h in holders:
            h.close()
