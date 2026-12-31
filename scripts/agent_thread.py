"""agent_thread.py — what the apps read about agents talking to each other, and where each agent sits.

Two things for the iOS app's Agents surface (spec of record 2026-12-30, §6.1 and §6.4):

1. The read-only inter-agent thread (§6.4.2): the message store's mail between a pair of agents, or among a chain
   of them, newest first with a cursor, each message with its delivery state and a one-line readable form. No
   composer: watching only. The gateway serves it as GET /agent-thread and GET /agent-thread/pairs.
2. The org fields on every GET /agents row (§6.1): who the agent reports to, its project, its name, a role line,
   whether it is operated outside this box and whether it is leadership. (pending_cards, its cards waiting on a
   person, is stamped beside the chip, from the same card counts.)

Whose mail is machine mail follows the dashboard's rule (api/src/lib/mailSenders.ts): a registered seat or a person
surface writes mail a person reads; every other sender is a process. The two sender sets below are that file's, and
test_agent_thread.py holds them equal.

Pure reads: the message store (state/tasks.db) and the identity files, read-only. Never raises to a caller.
"""
import json
import os
import re
import sqlite3

# api/src/lib/mailSenders.ts PERSON_SENDERS and KNOWN_DAEMONS (kept equal by a test).
PERSON_SENDERS = frozenset({"shaw", "operator", "web", "telegram", "client-feedback"})
KNOWN_DAEMONS = frozenset({
    "bg-arm-fleet", "b-fire-watcher", "fallback-reaper", "disk-guard", "alarm-digest", "card-hygiene",
    "completion-watcher", "identity-store", "lineage-daemon", "fleet-beat-bg", "codex-respawn", "bg-beat", "bg-hydrate",
    "message-router", "context-collector", "cpu-guard", "identity-reconciler", "approval-loop", "questionnaire-loop",
    "first-reply", "memcron", "auth-tripwire", "spawn-agent", "bg-wal-census", "menu-card-tripwire", "watch-gateway",
})

DEFAULT_LIMIT, MAX_LIMIT = 40, 200
MAX_CHAIN = 8                 # agents in one chain view
BODY_CAP = 4000               # characters of a body served; the rest is marked truncated
LINE_CAP = 200                # characters of a readable line
DEFAULT_PAIR_HOURS, MAX_PAIR_HOURS, PAIR_LIMIT = 72, 24 * 30, 50

_ALIAS = re.compile(r"-(?:gen\d+|g\d+|next)$")          # a generation or a green -> its seat (mailSenders.ts base)
SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# a page cursor: "<created_at>|<id>" (next_before), or a bare created_at; the stamp may use a space before the time
_CURSOR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ][0-9:.+\-Z]{2,40})(?:\|([A-Za-z0-9_.:-]{1,100}))?$")
_TAG = re.compile(r"^\s*\[([^\]]{1,40})\]\s*")
_RE_CHAIN = re.compile(r"^(?:\s*re\s*:\s*)+", re.I)

ACKED = ("acknowledged", "digested")
FAILED = ("dead_letter", "failed")


def base(agent_id) -> str:
    """A seat's other names to the seat: "pm-demo-g3", "pm-demo-gen3" and "pm-demo-next" -> "pm-demo"."""
    return _ALIAS.sub("", str(agent_id or "").strip())


def _db(orch_dir):
    return os.path.join(str(orch_dir), "state", "tasks.db")


def _ro(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


class Seats:
    """The seat list mailSenders.ts reads: the registry's agent ids, and on a miss the identity store's live seats
    (canonical roots and their tmux sessions), which can hold a seat the registry file lost. `None` registry = no
    readable registry."""

    def __init__(self, orch_dir):
        self.orch_dir = orch_dir
        self.registry = self._registry()
        self._canon = False                      # not read yet

    def _registry(self):
        try:
            with open(os.path.join(str(self.orch_dir), "registry.json")) as f:
                agents = (json.load(f) or {}).get("agents")
        except (OSError, ValueError, AttributeError):
            return None
        return set(agents) if isinstance(agents, dict) else None

    def canonical(self):
        if self._canon is False:
            self._canon = None
            try:
                conn = sqlite3.connect(f"file:{os.path.join(str(self.orch_dir), 'state', 'orchestra-registry.db')}"
                                       "?mode=ro", uri=True, timeout=2)
                try:
                    self._canon = {x for row in conn.execute("SELECT root, tmux_session FROM canonical")
                                   for x in row if x}
                finally:
                    conn.close()
            except sqlite3.Error:
                self._canon = None
        return self._canon

    def has(self, s) -> bool:
        if self.registry is None:
            return True                          # no registry: only the known daemons are left out
        if s in self.registry or base(s) in self.registry:
            return True
        canon = self.canonical()
        return bool(canon) and (s in canon or base(s) in canon)


def registry_seats(orch_dir):
    return Seats(orch_dir)


def sender_kind(sender, seats) -> str:
    """"person", "seat" or "machine": mailSenders.ts humanFacingSender, split in two. `seats` is a Seats, a plain set
    of seat ids, or None (no registry)."""
    s = str(sender or "").strip()
    if not s:
        return "seat"                            # no sender to judge: drawn, as the dashboard does
    if s in PERSON_SENDERS:
        return "person"
    if s in KNOWN_DAEMONS:
        return "machine"
    if seats is None:
        return "seat"
    if isinstance(seats, Seats):
        return "seat" if seats.has(s) else "machine"
    return "seat" if (s in seats or base(s) in seats) else "machine"


def is_json_body(body) -> bool:
    """A body that is a JSON object or array: machine output, never shown (mailSenders.ts isJsonBody)."""
    t = str(body or "").strip()
    if not t[:1] in ("{", "["):
        return False
    try:
        return isinstance(json.loads(t), (dict, list))
    except (ValueError, RecursionError):
        return False


def _meta(raw):
    try:
        m = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    return m if isinstance(m, dict) else {}


def delivery(status, acknowledged_at, metadata, delivered_at=None) -> str:
    """pending | held | delivered | acked | failed | expired | retracted, else the store's own status.
    held = still pending, parked by the router for the target's next idle turn (metadata.router_parked_at)."""
    st = str(status or "")
    if acknowledged_at or st in ACKED:
        return "acked"
    if st == "pending":
        return "held" if _meta(metadata).get("router_parked_at") else "pending"
    if st == "processing":
        return "pending"                         # being typed into the seat right now
    if st in FAILED:
        return "failed"
    if st in ("delivered", "expired", "retracted"):
        return st
    if delivered_at:
        return "delivered"                       # archived / disposed after delivery
    return st or "unknown"


def _one_line(text, cap=LINE_CAP) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= cap else t[:cap - 1] + "…"


def readable_line(sender, subject, body, kind, json_body) -> str:
    """The message in one plain line. v1 is a tidy, not a summary: an agent's mail is its subject (a re: chain
    folded, or its first line when it has no subject); a process's mail names the process and drops the bracket
    tag ("lineage-daemon · hydrate from gm blue")."""
    subj = str(subject or "").strip()
    if kind == "machine":
        m = _TAG.match(subj)
        rest = subj[m.end():] if m else subj
        return _one_line(f"{sender} · {rest or (m.group(1) if m else 'notice')}")
    if subj:
        m = _RE_CHAIN.match(subj)
        return _one_line(("Re: " + subj[m.end():]) if m else subj)
    if not json_body:
        for line in str(body or "").splitlines():
            if line.strip():
                return _one_line(line)
    return "(no subject)"


def _agent_clause(col, agents, params):
    parts = []
    for a in agents:
        # GLOB, not LIKE: case-sensitive, so the from/to indexes serve it; SEAT_RE admits no glob character
        parts.append(f"{col} = ? OR {col} = ? OR {col} GLOB ? OR {col} GLOB ?")
        params += [a, f"{a}-next", f"{a}-g[0-9]*", f"{a}-gen[0-9]*"]
    return "(" + " OR ".join(parts) + ")"


def parse_agents(raw_a=None, raw_b=None, raw_chain=None):
    """The seats asked for, as bases: ?a=&b= or ?agents=a,b,c. Raises ValueError with a plain reason."""
    names = [x for x in (str(raw_chain).split(",") if raw_chain else [raw_a, raw_b]) if x is not None]
    names = [str(x).strip() for x in names if str(x).strip()]
    if len(names) < 2:
        raise ValueError("name two agents: ?a=<seat>&b=<seat>, or ?agents=a,b,c")
    if len(names) > MAX_CHAIN:
        raise ValueError(f"at most {MAX_CHAIN} agents in one thread")
    for n in names:
        if not SEAT_RE.match(n):
            raise ValueError("an agent name has characters a seat id never has")
    out = []
    for n in names:
        b = base(n)
        if b not in out:
            out.append(b)
    if len(out) < 2:
        raise ValueError("name two different agents")
    return out


def _row_out(r, seats):
    sender, body = r["from_agent"], r["body"]
    kind = sender_kind(sender, seats)
    jb = is_json_body(body)
    hidden = "json" if jb else ("machine" if kind == "machine" else None)   # a process's report never reaches a person
    text = None if hidden else str(body or "")
    truncated = bool(text) and len(text) > BODY_CAP
    return {
        "id": r["id"], "from": sender, "to": r["to_agent"], "from_root": base(sender), "to_root": base(r["to_agent"]),
        "type": r["type"], "subject": r["subject"], "priority": r["priority"], "created_at": r["created_at"],
        "delivered_at": r["delivered_at"], "acked_at": r["acknowledged_at"], "status": r["status"],
        "delivery": delivery(r["status"], r["acknowledged_at"], r["metadata"], r["delivered_at"]),
        "sender_kind": kind, "collapsed": kind == "machine" or jb,
        "readable_line": readable_line(sender, r["subject"], body, kind, jb),
        "body": text[:BODY_CAP] if truncated else text, "body_hidden": hidden, "truncated": truncated,
    }


def thread(orch_dir, agents, before=None, limit=DEFAULT_LIMIT):
    """{agents, messages (newest first), next_before, has_more}: mail whose sender AND recipient are both among
    `agents` (bases; a generation or green of a seat counts as the seat), excluding mail to oneself."""
    cur_at = cur_id = None
    if before is not None:
        b = str(before)
        # an unencoded "+00:00" arrives as a space; a space right after the date is the stamp's own separator
        b = b[:11] + b[11:].replace(" ", "+") if len(b) > 11 else b
        m = _CURSOR_RE.match(b)
        if not m:
            raise ValueError("before must be next_before from a previous page")
        cur_at, cur_id = m.group(1), m.group(2)
    seats = registry_seats(orch_dir)
    for a in agents:
        if sender_kind(a, seats) != "seat":
            raise ValueError(f"{a} is not an agent: a thread is between registered seats")
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    want = set(agents)
    params: list = []
    where = f"{_agent_clause('from_agent', agents, params)} AND {_agent_clause('to_agent', agents, params)}"
    if cur_at and cur_id:
        where += " AND (created_at < ? OR (created_at = ? AND id < ?))"      # ties on created_at go by id
        params += [cur_at, cur_at, cur_id]
    elif cur_at:
        where += " AND created_at < ?"
        params.append(cur_at)
    sql = ("SELECT id, from_agent, to_agent, type, subject, body, priority, status, metadata, created_at, "
           f"delivered_at, acknowledged_at FROM messages WHERE {where} ORDER BY created_at DESC, id DESC")
    out, more = [], False
    try:
        conn = _ro(_db(orch_dir))
    except sqlite3.Error:
        return {"agents": agents, "messages": [], "next_before": None, "has_more": False}
    try:
        for r in conn.execute(sql, params):
            f, t = base(r["from_agent"]), base(r["to_agent"])
            if f not in want or t not in want or f == t:      # a GLOB look-alike ("a-g3x"), or self-mail
                continue
            if len(out) == limit:
                more = True
                break
            out.append(_row_out(r, seats))
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    last = out[-1] if more and out else None
    return {"agents": agents, "messages": out, "next_before": _cursor(last) if last else None, "has_more": more}


def _cursor(row) -> str:
    """next_before for the page ending at row. A caller-supplied msg_store id the cursor can't carry (a "/", a space,
    over 100 chars) falls back to the bare stamp, so the pager moves on instead of stopping at a 400; the cost is
    skipping that row's same-stamp siblings with a lower id."""
    tied = f"{row['created_at']}|{row['id']}"
    return tied if _CURSOR_RE.match(tied) else row["created_at"]


def _now():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc)


def pairs(orch_dir, hours=DEFAULT_PAIR_HOURS, now_iso=None, limit=PAIR_LIMIT):
    """{pairs: [{a, b, count, last_at}], hours}: which seats mailed each other in the last `hours`, most recent first.
    Seat-to-seat only (a process or a person surface on either end is left out); a and b are bases, a < b."""
    import datetime as _dt
    hours = max(1, min(int(hours or DEFAULT_PAIR_HOURS), MAX_PAIR_HOURS))
    now = _dt.datetime.fromisoformat(now_iso.replace("Z", "+00:00")) if now_iso else _now()
    cutoff = (now - _dt.timedelta(hours=hours)).isoformat()
    seats = registry_seats(orch_dir)
    agg: dict = {}
    try:
        conn = _ro(_db(orch_dir))
    except sqlite3.Error:
        return {"pairs": [], "hours": hours}
    try:
        for f, t, n, last in conn.execute(
                "SELECT from_agent, to_agent, COUNT(*), MAX(created_at) FROM messages WHERE created_at >= ? "
                "GROUP BY from_agent, to_agent", (cutoff,)):
            if sender_kind(f, seats) != "seat" or sender_kind(t, seats) != "seat":
                continue
            a, b = sorted((base(f), base(t)))
            if a == b:
                continue
            rec = agg.setdefault((a, b), {"a": a, "b": b, "count": 0, "last_at": ""})
            rec["count"] += n
            rec["last_at"] = max(rec["last_at"], last or "")
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    rows = sorted(agg.values(), key=lambda r: (r["last_at"], r["count"]), reverse=True)
    return {"pairs": rows[:max(1, min(int(limit or PAIR_LIMIT), PAIR_LIMIT))], "hours": hours}


# --- org fields on /agents rows ------------------------------------------------------------------------------

def pending_by_root(counts) -> dict:
    """{root: pending cards} from {author: count}: a generation's cards count for its seat."""
    out: dict = {}
    for author, n in (counts or {}).items():
        out[base(author)] = out.get(base(author), 0) + int(n or 0)
    return out


def org_fields(orch_dir, reg_agents) -> dict:
    """{root: {parent, project, display_name, full_name, role, role_title, external, leadership}}.
    parent = reports_to (identity files); project = the first PM's project up that chain (seat_projects.py, the
    dashboard's rule); external = a seat run outside this box's panes (registry runtime "service" or machine
    "external"); leadership = a T0. Any part that can't be read is left out of the row, never guessed."""
    from scripts.identity_store import seat_names as SN, seat_projects as SP
    try:
        graph = SP.seat_graph(orch_dir)
        cards = SP.project_cards(orch_dir)
    except Exception:  # noqa: BLE001
        graph, cards = {}, {}
    pm_roots = {c["pm"] for c in cards.values() if c.get("pm")}
    names = {}
    try:
        conn = sqlite3.connect(f"file:{SN.db_path_for(orch_dir)}?mode=ro", uri=True, timeout=2)
        try:
            names = SN.all_names(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no identity DB: every agent is shown by its id
        names = {}
    meta_by_root: dict = {}
    rank: dict = {}
    for k, v in (reg_agents or {}).items():
        if isinstance(v, dict) and not str(k).startswith("_"):
            root = SN.base_id(v.get("lineage_root") or k)                          # keyed as seat_graph keys
            # the seat's own record first, then a live generation, then any: a retired gen-N must not supply role
            r = (k != root, v.get("status") == "retired" or bool(v.get("retired_at")))
            if root not in rank or r < rank[root]:
                meta_by_root[root], rank[root] = v, r
    out = {}
    for root in set(meta_by_root) | set(graph):
        meta, g = meta_by_root.get(root) or {}, graph.get(root) or {}
        tier = g.get("tier") or meta.get("tier")
        tier = str(tier) if tier not in (None, "") else None
        try:
            proj = SP.project_of(root, cards=cards, graph=graph)
        except Exception:  # noqa: BLE001
            proj = None
        name = (names.get(root) or {}).get("name") or root
        is_pm = root in pm_roots
        out[root] = {
            "parent": g.get("reports_to") or None,
            "project": {"slug": proj["slug"], "label": proj["label"], "name": proj["name"]} if proj else None,
            "display_name": name,
            "full_name": SP.full_name(name, root, proj),
            "role": meta.get("role") or ("pm" if is_pm else None),
            "role_title": " ".join(x for x in (tier, "PM" if is_pm else None) if x) or None,
            "external": meta.get("runtime") == "service" or meta.get("machine") == "external",
            "leadership": tier == "T0",
        }
    return out


def stamp_org(rows, orch_dir, reg_agents):
    """Put the org fields on each /agents row in place, keyed by the row's root (its lineage root when the identity
    DB names one, else its id without a generation suffix). Never raises."""
    try:
        from scripts.identity_store import seat_names as SN
        org = org_fields(orch_dir, reg_agents)
    except Exception:  # noqa: BLE001 — a missing org field never costs the fleet list
        return
    for r in rows:
        if not isinstance(r, dict):
            continue
        key = r.get("root") or r.get("id")
        rec = org.get(base(key)) or org.get(SN.base_id(key))
        if rec:
            r.update(rec)
