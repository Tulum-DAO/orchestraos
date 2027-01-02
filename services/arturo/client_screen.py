"""Client screen sessions (ARTURO-V3 P1.1 slice S2, playbook section E.2): the server core.

Every app instance or browser tab gets a server-issued client_session_id (open_session). The client posts what it
shows as numbered observations (post): the server acknowledges each with its revision and its own receive time, and a
revision that is not newer than the last acknowledged one is refused, so a late or repeated post never replaces a newer
page. A voice call is bound to the client session that opened it (open_voice) and reads only that client's record.

Reads refuse honestly (lookup / lookup_voice return (record, None) or (None, code)): missing, expired (by the server's
receive time, never the client's clock), backgrounded, sharing off, another principal, a revision the server never
acknowledged, a closed or unknown call. The caller hears "screen unavailable" (refusal), never another client's page,
and no install-wide or "most recent" record is ever a fallback.

The relay and native paths serialize the SAME fields (serialize). In-memory and per process: the gateway /surface store
and the clients are built on this contract; this module pins the server's rules.
"""
import copy
import math
import re
import secrets
import threading
import time
from collections import OrderedDict, deque

from services.arturo.call_screen import _entity, _route

RECORD_TTL_S = 120            # a record older than this (server receive time) is expired; clients re-post while shown
HISTORY = 32                  # acknowledged revisions kept per session (an utterance may bind an earlier one, S3)
ACK_EVIDENCE = 4096           # acknowledged revision NUMBERS kept per session: tells "dropped out" from "never acked"
MAX_SESSIONS = 1024           # least recently active sessions are dropped beyond this
MAX_CALLS = 1024
MAX_UTTERANCES = 256          # utterance bindings kept per call (S3)
MODES = ("follow", "disabled")   # set by name; "pinned" is entered only by pin()

FIELDS = ("client_session_id", "principal", "device", "revision", "route", "entity", "overlay", "selection",
          "captured_at", "received_at", "expires_at", "sharing", "foreground")
_REF_KIND = re.compile(r"[a-z][a-z_]{0,31}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
_DEVICE = re.compile(r"[a-z][a-z0-9_-]{0,31}")

_REFUSALS = {
    "missing": "Screen unavailable: your app hasn't shown me a page yet.",
    "expired": "Screen unavailable: the last page your app reported is too old to trust.",
    "backgrounded": "Screen unavailable: the app is in the background.",
    "sharing_off": "Screen unavailable: screen sharing is off.",
    "unauthorized": "Screen unavailable: that screen isn't yours to read.",
    "unacknowledged": "Screen unavailable: I never received that view of your screen.",
    "reordered": "Screen unavailable: that view arrived out of order.",
    "closed": "Screen unavailable: that call has ended.",
    "unknown_session": "Screen unavailable: I don't know that app session.",
    "invalid": "Screen unavailable: your app sent a screen I couldn't read.",
    "disabled": "Screen unavailable: you've turned screen context off for this call.",
    "evicted": "Screen unavailable: that moment of the call is too far back for me to check.",
    "replayed": "Screen unavailable: that moment of the call is too far back for me to check.",
}


class Unauthorized(PermissionError):
    """A principal tried to bind or read a client session it does not own."""


class UnknownSession(LookupError):
    """A client session id the server never issued (or has dropped)."""


def refusal(code):
    """What the caller hears for a refused read. Always says the screen is unavailable."""
    return _REFUSALS.get(code) or "Screen unavailable."


def _ref(v):
    """{kind, id} for an overlay or a selection, else None. Anything else is invalid (raises ValueError)."""
    if v is None:
        return None
    if isinstance(v, dict) and isinstance(v.get("kind"), str) and _REF_KIND.fullmatch(v["kind"]) \
            and isinstance(v.get("id"), str) and _ID.fullmatch(v["id"]):
        return {"kind": v["kind"], "id": v["id"]}
    raise ValueError("ref")


def _observation(obs):
    """The validated fields of a client post, or ValueError. Nothing the client sent is kept by reference."""
    if not isinstance(obs, dict):
        raise ValueError("obs")
    rev = obs.get("revision")
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 1:
        raise ValueError("revision")
    route = _route(obs.get("route"))
    if route is None:
        raise ValueError("route")
    ent = obs.get("entity")
    entity = None if ent is None else _entity((ent or {}).get("kind") if isinstance(ent, dict) else None,
                                              ent.get("id") if isinstance(ent, dict) else None)
    if ent is not None and entity is None:
        raise ValueError("entity")
    cap = obs.get("captured_at")
    if not isinstance(cap, (int, float)) or isinstance(cap, bool):
        raise ValueError("captured_at")
    try:
        cap = float(cap)
    except OverflowError:
        raise ValueError("captured_at") from None
    if not math.isfinite(cap):
        raise ValueError("captured_at")
    sharing, foreground = obs.get("sharing"), obs.get("foreground")
    if not isinstance(sharing, bool) or not isinstance(foreground, bool):
        raise ValueError("flags")
    return {"revision": rev, "route": route, "entity": entity, "overlay": _ref(obs.get("overlay")),
            "selection": _ref(obs.get("selection")), "captured_at": cap, "sharing": sharing,
            "foreground": foreground}


def _pinned(revision):
    """A pinned revision: None (latest) or a positive int (never a bool, a float or a string). Else ValueError."""
    if revision is None or (isinstance(revision, int) and not isinstance(revision, bool) and revision >= 1):
        return revision
    raise ValueError("revision")


def _target(rec):
    """What a page points at, for "did the screen change": a heartbeat (new revision, same page) is not a change."""
    return (rec.get("route"), _key(rec.get("entity")), _key(rec.get("overlay")), _key(rec.get("selection")))


def _key(ref):
    return (ref.get("kind"), ref.get("id")) if isinstance(ref, dict) else None


def serialize(rec, path):
    """The one wire shape for a client screen record, on the relay and the native path alike."""
    if path not in ("relay", "native"):
        raise ValueError(f"unknown path {path!r}")
    return {k: copy.deepcopy(rec.get(k)) for k in FIELDS}


class ScreenStore:
    """Client screen sessions, their acknowledged revisions and the voice calls bound to them. Thread-safe."""

    def __init__(self, clock=None):
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._sessions = OrderedDict()     # sid -> {"principal", "device", "last": rev|None, "history": deque}
        self._calls = OrderedDict()        # voice_session_id -> {"principal", "client_session_id", "closed"}

    # ---- sessions ------------------------------------------------------------------------------------------------
    def open_session(self, principal, device):
        """A new server-issued client_session_id for one app instance or browser tab."""
        if not isinstance(principal, str) or not principal:
            raise ValueError("principal")
        device = device if isinstance(device, str) and _DEVICE.fullmatch(device) else "unknown"
        sid = secrets.token_urlsafe(18)
        with self._lock:
            self._sessions[sid] = {"principal": principal, "device": device, "last": None,
                                   "history": deque(maxlen=HISTORY), "acked": deque(maxlen=ACK_EVIDENCE)}
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
        return sid

    def post(self, client_session_id, principal, obs):
        """Acknowledge one observation: {client_session_id, revision, received_at}, or {"refused": code}."""
        with self._lock:
            s = self._sessions.get(client_session_id)
            if s is None:
                return {"refused": "unknown_session"}
            if s["principal"] != principal:
                return {"refused": "unauthorized"}
            try:
                o = _observation(obs)
            except ValueError:
                return {"refused": "invalid"}
            if s["last"] is not None and o["revision"] <= s["last"]:
                return {"refused": "reordered"}
            now = float(self._clock())
            rec = dict(o, client_session_id=client_session_id, principal=s["principal"], device=s["device"],
                       received_at=now, expires_at=now + RECORD_TTL_S)
            s["history"].append(rec)
            s["acked"].append(o["revision"])
            s["last"] = o["revision"]
            self._sessions.move_to_end(client_session_id)
            return {"client_session_id": client_session_id, "revision": o["revision"], "received_at": now}

    def lookup(self, client_session_id, principal, revision=None):
        """(record, None) for the session's latest acknowledged record (or the pinned acknowledged revision), else
        (None, code). The record is a copy; nothing the caller does to it reaches the store."""
        with self._lock:
            return self._lookup(client_session_id, principal, revision)

    def _lookup(self, sid, principal, revision):
        try:
            revision = _pinned(revision)
        except ValueError:
            return None, "invalid"
        s = self._sessions.get(sid)
        if s is None:
            return None, "unknown_session"
        if s["principal"] != principal:
            return None, "unauthorized"
        if s["last"] is None:
            return None, "missing"
        if revision is None:
            rec = s["history"][-1]
        else:
            rec = next((r for r in s["history"] if r["revision"] == revision), None)
            if rec is None:
                # acknowledged but dropped out of the history -> expired; never acknowledged -> unacknowledged. Older
                # than the kept evidence (ACK_EVIDENCE acknowledgements ago) cannot be told apart: it reads as expired.
                acked = s["acked"]
                if revision in acked or (len(acked) == acked.maxlen and revision < acked[0]):
                    return None, "expired"
                return None, "unacknowledged"
        if float(self._clock()) > rec["expires_at"]:
            return None, "expired"
        if not rec["foreground"]:
            return None, "backgrounded"
        if not rec["sharing"]:
            return None, "sharing_off"
        return copy.deepcopy(rec), None

    # ---- voice calls ---------------------------------------------------------------------------------------------
    def open_voice(self, principal, client_session_id):
        """A voice_session_id bound to the client session that opened the call. Only that session's owner may."""
        with self._lock:
            s = self._sessions.get(client_session_id)
            if s is None:
                raise UnknownSession(client_session_id)
            if s["principal"] != principal:
                raise Unauthorized(client_session_id)
            vid = secrets.token_urlsafe(18)
            self._calls[vid] = {"principal": principal, "client_session_id": client_session_id, "closed": False,
                                "mode": "follow", "pin": None, "utterances": OrderedDict(),
                                "floor": 0}      # floor: the highest utterance id ever issued on this call
            while len(self._calls) > MAX_CALLS:
                self._calls.popitem(last=False)
            return vid

    def close_voice(self, voice_session_id):
        with self._lock:
            c = self._calls.get(voice_session_id)
            if c is not None:
                c["closed"] = True

    def lookup_voice(self, voice_session_id, principal, revision=None):
        """(record, None) from the call's originating client only, else (None, code)."""
        try:
            revision = _pinned(revision)
        except ValueError:
            return None, "invalid"
        with self._lock:
            c = self._calls.get(voice_session_id)
            if c is None:
                return None, "unknown_session"
            if c["principal"] != principal:
                return None, "unauthorized"
            if c["closed"]:
                return None, "closed"
            if c["mode"] == "disabled":
                return None, "disabled"
            return self._lookup(c["client_session_id"], principal, revision)

    # ---- S3: utterance-bound references, screen vs discussion target, modes ---------------------------------------------
    def _call_refusal(self, c, principal):
        if c is None:
            return "unknown_session"
        if c["principal"] != principal:
            return "unauthorized"
        if c["closed"]:
            return "closed"
        if c["mode"] == "disabled":
            return "disabled"
        return None

    def open_utterance(self, voice_session_id, principal):
        """The caller spoke: issue the call's next utterance id (a monotonic sequence) and bind it to the revision
        acknowledged NOW, or to the refusal at this moment (never a page posted later). (id, binding), or
        (None, code) when the call is unknown or not this principal's (nothing is issued then)."""
        with self._lock:
            c = self._calls.get(voice_session_id)
            if c is None:
                return None, "unknown_session"
            if c["principal"] != principal:
                return None, "unauthorized"
            why = self._call_refusal(c, principal)
            if why is None:
                rec, why = self._lookup(c["client_session_id"], principal, None)
                bound = rec["revision"] if rec else why
            else:
                bound = why
            c["floor"] += 1
            uid = c["floor"]
            u = c["utterances"]
            u[uid] = bound
            while len(u) > MAX_UTTERANCES:       # evicting a binding loses its data, never the ordering evidence
                u.popitem(last=False)
            return uid, bound

    def bind_utterance(self, voice_session_id, principal, utterance_id):
        """The echo / retry path for an issued id: its first binding (a refusal included). It never binds anew: an id
        at or below the call's floor that is no longer kept is "replayed"; an id above it was never issued."""
        if not isinstance(utterance_id, int) or isinstance(utterance_id, bool):
            return "invalid"
        with self._lock:
            c = self._calls.get(voice_session_id)
            if c is None:
                return "unknown_session"
            if c["principal"] != principal:
                return "unauthorized"
            if utterance_id in c["utterances"]:
                return c["utterances"][utterance_id]
            return "replayed" if 1 <= utterance_id <= c["floor"] else "unacknowledged"

    def reference(self, voice_session_id, principal, utterance_id):
        """(record, None) for the observation bound to that utterance, with record["changed_since"] = whether the
        client's latest acknowledged page shows a different target (the caller's "this" may then mean either:
        clarify). Else (None, code)."""
        with self._lock:
            c = self._calls.get(voice_session_id)
            why = self._call_refusal(c, principal)
            if why:
                return None, why
            if not isinstance(utterance_id, int) or isinstance(utterance_id, bool):
                return None, "invalid"
            bound = c["utterances"].get(utterance_id)
            if bound is None:
                return None, "evicted" if 1 <= utterance_id <= c["floor"] else "unacknowledged"
            if isinstance(bound, str):
                return None, bound
            rec, why = self._lookup(c["client_session_id"], principal, bound)
            if why:
                return None, why
            latest = self._sessions[c["client_session_id"]]["history"][-1]
            rec["changed_since"] = _target(latest) != _target(rec)
            return rec, None

    def focus(self, voice_session_id, principal):
        """{"mode", "screen", "discussion"}: what the call's client shows (None when unreadable or disabled) and the
        subject, which only pin() sets. Navigation never changes "discussion"."""
        with self._lock:
            c = self._owned(voice_session_id, principal)
            screen = None
            if self._call_refusal(c, principal) is None:
                rec, _ = self._lookup(c["client_session_id"], principal, None)
                if rec:
                    screen = copy.deepcopy(rec["overlay"] or rec["entity"])
            mode = "pinned" if c["pin"] is not None and c["mode"] != "disabled" else c["mode"]
            return {"mode": mode, "screen": screen, "discussion": copy.deepcopy(c["pin"])}

    def set_mode(self, voice_session_id, principal, mode):
        """"follow" (clears any pin) or "disabled" (every screen read refuses; a pin stays the subject)."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        with self._lock:
            c = self._owned(voice_session_id, principal)
            c["mode"] = mode
            if mode == "follow":
                c["pin"] = None

    def pin(self, voice_session_id, principal, entity):
        """Make a typed entity the call's discussion target until clear(); the screen stays separate."""
        ent = _entity(entity.get("kind"), entity.get("id")) if isinstance(entity, dict) else None
        if ent is None:
            raise ValueError("pin needs a typed entity {kind, id}")
        with self._lock:
            c = self._owned(voice_session_id, principal)
            c["pin"] = ent
            if c["mode"] != "disabled":
                c["mode"] = "follow"

    def clear(self, voice_session_id, principal):
        with self._lock:
            c = self._owned(voice_session_id, principal)
            c["pin"] = None
            if c["mode"] != "disabled":
                c["mode"] = "follow"

    def _owned(self, voice_session_id, principal):
        c = self._calls.get(voice_session_id)
        if c is None:
            raise UnknownSession(voice_session_id)
        if c["principal"] != principal:
            raise Unauthorized(voice_session_id)
        return c
