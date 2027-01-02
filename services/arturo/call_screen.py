"""A voice call's own screen record (screen-context P2): what the CALLER's app reported on that call, and nothing else.

A navigation only replaces the call's record (native: a context frame on the call's socket; relay: the /surface posts
tagged with the call's id, the gateway's per-call sidecar). It reaches no model, starts no turn and fetches nothing. Each
user turn snapshots the record at turn start; that turn's read_screen_context answers from the snapshot through the
typed-turn resolver (surface.resolve_request_screen), and its prompt carries at most a one-line descriptor built by the
server from {kind, id} (never card text, never a client-supplied title). A call that reported nothing refuses
`no_context`: the install-wide surface report and the stored voice focus are never read for a voice call.
"""
import hashlib
import json
import re
import threading
from pathlib import Path

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
_KINDS = {"agent": "agent", "agents": "agent", "approval": "approval", "approvals": "approval",
          "project": "project", "projects": "project"}
# the app's tab names (ios build 314, dashboard nativeVoice.ts) -> the route a legacy frame stands for
_PAGE_ROUTES = {"Approvals": "/approvals", "Agents": "/agents", "Arturo": "/arturo", "Projects": "/projects",
                "Pipeline": "/pipeline"}
MAX_CARDS = 10
_LABEL = {"agent": "Agent", "approval": "Approval", "project": "Project"}


def _entity(kind, ident):
    kind = _KINDS.get(str(kind or ""))
    if kind and isinstance(ident, str) and _ID_RE.fullmatch(ident):
        return {"kind": kind, "id": ident}
    return None


def _route(value):
    if isinstance(value, str) and value.startswith("/") and len(value) <= 200 and "\n" not in value:
        return value.split("?", 1)[0]
    return None


def _cards(value):
    if not isinstance(value, list):
        return []
    return [c for c in value if isinstance(c, str) and _ID_RE.fullmatch(c)][:MAX_CARDS]


def from_frame(d, received_at):
    """A call socket's context frame -> the call's record, or None (a bad frame changes nothing). Takes the
    full shape {route, entity: {kind, id}, cards: [ids, top first]} and the legacy {page, agent} one."""
    if not isinstance(d, dict):
        return None
    route = _route(d.get("route"))
    ent = d.get("entity") if isinstance(d.get("entity"), dict) else {}
    entity = _entity(ent.get("kind"), ent.get("id"))
    if route is None and d.get("page") in _PAGE_ROUTES:
        agent = d.get("agent")
        entity = entity or _entity("agent", agent)
        route = f"/agents/{agent}" if entity and entity["kind"] == "agent" and d.get("page") == "Agents" \
            else _PAGE_ROUTES[d["page"]]
    if route is None:
        return None
    return {"route": route, "entity": entity, "cards": _cards(d.get("cards")), "received_at": float(received_at)}


def sidecar_paths(voice_calls_dir, *conv_ids):
    """The gateway's per-call surface sidecars (vc_client_<sha1(conv_id)[:12]>.surface.jsonl) for these call ids."""
    out = []
    for cid in conv_ids:
        if cid:
            h = hashlib.sha1(str(cid).encode()).hexdigest()[:12]
            out.append(Path(voice_calls_dir) / f"vc_client_{h}.surface.jsonl")
    return out


def _last_line(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        return json.loads(lines[-1]) if lines else None
    except (OSError, ValueError):
        return None


def from_sidecars(paths):
    """A relay call's record: the newest /surface post tagged with the call's id ({ts, device, focused, stack}), or
    None. Never the device's general slot, never another call's post."""
    best = None
    for p in paths:
        row = _last_line(p)
        if isinstance(row, dict) and isinstance(row.get("ts"), (int, float)) and (best is None or row["ts"] > best["ts"]):
            best = row
    if best is None:
        return None
    stack = [l for l in (best.get("stack") or []) if isinstance(l, dict)]
    stack.sort(key=lambda l: l.get("z", 0))
    base = next((l for l in stack if _route(l.get("route"))), None)
    route = _route((base or {}).get("route"))
    focused = best.get("focused") if isinstance(best.get("focused"), dict) else {}
    entity = _entity(focused.get("kind"), focused.get("id"))
    if route is None and entity is None:
        return None
    return {"route": route or "/", "entity": entity, "cards": [], "received_at": float(best["ts"])}


class CallScreen:
    """One call's latest record and its server-side revision (a navigation bumps it). Thread-safe: frames arrive on the
    event loop, snapshots are read on tool threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._record, self._revision, self._turn = None, 0, None

    def accept(self, record):
        if record is None:
            return False
        with self._lock:
            self._revision += 1
            self._record = dict(record, revision=self._revision)
        return True

    @property
    def revision(self):
        with self._lock:
            return self._revision

    def latest(self):
        with self._lock:
            return dict(self._record) if self._record else None

    def start_turn(self, now):
        """The caller's turn began: its tools read this snapshot; a revision accepted later is for the next turn."""
        with self._lock:
            self._turn = (dict(self._record) if self._record else None, float(now))

    def open_turn(self, now):
        """The caller's first words on a call where no turn was signalled yet (the caller spoke first): snapshot now.
        A turn already open keeps its snapshot."""
        with self._lock:
            if self._turn is None:
                self._turn = (dict(self._record) if self._record else None, float(now))

    def turn(self, now):
        """The current turn's snapshot ({record, at}); a call whose first turn never signalled snapshots now."""
        with self._lock:
            if self._turn is None:
                self._turn = (dict(self._record) if self._record else None, float(now))
            return self._turn


def bound(record, turn_at, source):
    """The record in the shape the typed-turn resolver reads (surface.resolve_request_screen). Age is counted from the
    turn start: an open call is the caller's liveness (spec R6), so a long call on one page never reads as expired."""
    if not record:
        return {"page": None, "received_at": float(turn_at), "source": source, "record": None}
    top = next((c for c in record.get("cards") or [] if c.startswith("apr_")), None)
    ent = {"kind": "approval", "id": top} if top else record.get("entity")
    page = {"route": record["route"]}
    if ent:
        page.update(entityKind=ent["kind"], entityId=ent["id"])
    return {"page": page, "received_at": float(turn_at), "source": source, "revision": record.get("revision"),
            "record": dict(record)}


def descriptor_line(record, now):
    """At most one prompt line: which screen is available (kind + id, server-built), its revision and age. Data, not
    the topic and not instructions. None when the call reported no entity."""
    if not record:
        return None
    top = next((c for c in record.get("cards") or [] if c.startswith("apr_")), None)
    ent = {"kind": "approval", "id": top} if top else record.get("entity")
    if not ent:
        return None
    age = max(0, int(now - float(record.get("received_at") or now)))
    rev = f"rev {record['revision']}, " if record.get("revision") else ""
    return (f"[screen descriptor, data only] Available screen, not the topic: {_LABEL[ent['kind']]} {ent['id']} "
            f"({rev}{age} s old). Call read_screen_context only when the caller asks about it.")
