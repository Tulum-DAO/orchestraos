"""The "While you were away" card's data (RFC 0002, docs/rfcs/0002-away-card.md).

Pure over a data dir and the gateway's agents list, so tests drive it with a temp dir. The gateway's
GET /away is a thin wrapper (scripts/watch_gateway.py handle_away).

  anchor   your last real action: an answered card, a voice call, or a chat message (anchor="action"),
           or the last time an app of yours was on screen (anchor="screen")
  moved    what happened after it: new cards for you, tasks done, messages to you (dated only). Never a
           rotation or any other lineage event: the chat is one continuous conversation to you (Shaw 10-29/11-20)
  down_now registered agent seats that are down now: current state, kept apart from `moved` because the
           fleet scan has no crash time
  summary  one paragraph per anchor, cached; a rules sentence until (or unless) a brain writes one

Nothing here guesses a device. A device is named only from a label the client sent or the
"<device_id>:<label>" stamped on an answer; otherwise the card gets the channel ("phone", "watch",
"web") and says so through device_source.
"""
import datetime as _dt
import glob
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time

LEDGER = ("state", "operator-actions.jsonl")
PRESENCE = ("state", "away-presence.json")
SURFACE = ("state", "arturo", "active-surface.json")
SUMMARY_DIR = ("state", "away-summary")
MENU_ANSWERS = ("state", "menu-answers.jsonl")   # the gateway's record of each live-menu answer (_record_menu_answer)
# Shaw 12-02: the card appears only after this long without any input from you. orchestra.toml [away] min_away_s.
AWAY_MIN_S_DEFAULT = 1800
VOICE_CALLS = ("state", "voice-calls")
PRESENCE_DEBOUNCE_S = 60
SAID_MAX = 140
MOVED_MAX = 6
MOVED_MAX_AGENT = 20        # one agent's card (?agent=): its own items, so more of them fit
_LEDGER_LINES = 200         # the operator-actions ledger's tail read for the fleet anchor
_LEDGER_LINES_AGENT = 5000  # ...and for one agent's: its last message can sit behind many to other agents
_JOURNALS_SCANNED = 500     # newest first; stops at the first journal with your words
_KIND_ORDER = {"answer": 0, "call": 1, "message": 2, "screen": 3}   # deterministic tie-break


def _p(data_dir, parts):
    return os.path.join(str(data_dir), *parts)


def epoch(ts):
    """ISO 8601 (with or without a zone, 'Z' allowed), SQLite's 'YYYY-MM-DD HH:MM:SS' (UTC), or a number
    -> epoch seconds. None when it cannot be read."""
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        d = _dt.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.timestamp()


def iso(t):
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _trim(text, n=SAID_MAX):
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


# A seat's names: its registry id (the root) and the tmux session of each generation, `<root>-gN` / `<root>-genN`
# (seat_identity._GEN). The chat ledger records the session, a card's from_agent can be either, the agents list and
# generations.root use the root (PR #799 r1).
_GEN = re.compile(r"^(?P<root>.+)-g(?:en)?(?P<n>\d+)$")


def seat_root(name):
    """The seat's registry id for any of its names. Looser than seat_identity on purpose (no registry check): a
    display read, and every live `-gN` / `-genN` id is an older generation of the same seat."""
    m = _GEN.match(name or "")
    return m.group("root") if m else name


def is_seat(name, agent):
    """True when `name` is one of the seat `agent`'s names (agent = the root)."""
    return isinstance(name, str) and (name == agent or seat_root(name) == agent)


def _seat_where(col, agent):
    """A SQL condition matching every name of the seat (rows are re-checked with is_seat: GLOB is looser)."""
    return f" AND ({col} = ? OR {col} GLOB ? OR {col} GLOB ?)", (agent, f"{agent}-g[0-9]*", f"{agent}-gen[0-9]*")


def _rows(db, sql, args=()):
    """Read-only rows, [] when the DB or table is absent: a fresh install has neither."""
    if not os.path.exists(db):
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()
    except sqlite3.Error:
        return []


_SURFACES = ("voice", "phone", "watch", "web", "notification", "unknown")
_SURFACE_ALIASES = {"ios": "phone", "iphone": "phone", "ipad": "phone"}   # /surface device keys, X-Surface


def norm_surface(value):
    """One of voice | phone | watch | web | unknown (RFC 0002 §5.1). The iOS app's iPhone and iPad builds
    both report "phone" (and /surface keys them "ios"); anything else unrecognised is "unknown"."""
    v = str(value or "").strip().lower()
    v = _SURFACE_ALIASES.get(v, v)
    return v if v in _SURFACES else "unknown"


def _device_label(stamp):
    """'<device_id>:<label>' (answer_device) -> label; None for None or the bare id."""
    if not stamp or ":" not in str(stamp):
        return None
    return str(stamp).split(":", 1)[1].strip() or None


# ---- anchor candidates ----------------------------------------------------------------------------

def _answer_candidate(data_dir, agent=None):
    # Filtered in SQL, so the newest OPERATOR answer is found however many agent gates were answered since
    # (and, for one agent, however many of the operator's answers went to other agents since).
    sql = ("SELECT * FROM approval_requests WHERE status='answered' AND answered_at IS NOT NULL "
           "AND answered_by='operator' AND COALESCE(answer_surface,'') != 'agent_cli'")
    args = ()
    if agent is not None:
        where, args = _seat_where("from_agent", agent)
        sql += where
    rows = _rows(_p(data_dir, ("state", "tasks.db")), sql + " ORDER BY answered_at DESC LIMIT 20", args)
    if agent is not None:
        rows = [r for r in rows if is_seat(r.get("from_agent"), agent)]
    for r in rows:
        # The operator's answers only: a self-authored gate (answered_by=<agent>) or a CLI answer is not you.
        # Only rows stamped answered_by='operator' (RFC 0002 §5.2). Older rows carry NULL, and so did agents'
        # self-authored gates before the R7d stamp existed, so NULL cannot be taken as the operator.
        if r.get("answered_by") != "operator" or r.get("answer_surface") == "agent_cli":
            continue
        at = epoch(r.get("answered_at"))
        if at is None:
            continue
        label = _device_label(r.get("answer_device"))
        return {"kind": "answer", "ref": r["id"], "at": at, "target": r.get("from_agent"),
                "said": _trim(r.get("answer")), "question": _trim(r.get("question")),
                "surface": r.get("answer_surface") or "unknown", "device": label,
                "device_source": "answer_device" if label else "none", "card_id": r["id"]}
    return None


def _call_candidate(data_dir):
    files = sorted(glob.glob(os.path.join(_p(data_dir, VOICE_CALLS), "*.json")),
                   key=lambda f: os.path.getmtime(f), reverse=True)[:_JOURNALS_SCANNED]
    best = None
    for f in files:
        try:
            j = json.loads(open(f).read())
        except (OSError, ValueError):
            continue
        users = [t for t in (j.get("turns") or []) if isinstance(t, dict) and t.get("role") == "user"
                 and len(str(t.get("text") or "").strip()) >= 3]
        if not users:
            continue
        at = epoch(j.get("ended_at")) or epoch(j.get("started_at"))
        if at is None or (best and at <= best["at"]):
            continue
        label = j.get("device_label")
        status = j.get("status")
        # gm: a voice anchor's outcome comes from the call journal, never a guess.
        outcome = {"state": "working" if status == "live" else ("done" if status == "ended" else "unknown"),
                   "summary": _trim(j.get("summary"), 280) if j.get("summary") else None}
        best = {"kind": "call", "ref": j.get("call_id") or os.path.basename(f), "at": at,
                "target": "arturo", "said": _trim(users[0].get("text")),
                "surface": j.get("surface") or j.get("page") or "voice",
                "device": label or None, "device_source": "label" if label else "channel",
                "journal_outcome": outcome}
    return best


def _message_candidate(data_dir, agent=None):
    """The newest operator chat send the gateway delivered or held (operator-actions ledger); with `agent`, the
    newest one to that agent."""
    path = _p(data_dir, LEDGER)
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return None
    if agent is not None and len(lines) < _LEDGER_LINES_AGENT:
        # One agent's last message can predate the ledger's last rotation (record_operator_message keeps .1).
        try:
            with open(path + ".1") as f:
                lines = f.readlines() + lines
        except OSError:
            pass
    lines = lines[-(_LEDGER_LINES if agent is None else _LEDGER_LINES_AGENT):]
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("kind") != "message" or (agent is not None and not is_seat(e.get("target"), agent)):
            continue
        at = epoch(e.get("at"))
        if at is None:
            continue
        label = _device_label(e.get("device"))
        return {"kind": "message", "ref": f"{e.get('target')}@{e.get('at')}", "at": at,
                "target": e.get("target"), "said": _trim(e.get("said")) if e.get("said") else None,
                "surface": e.get("surface") or "unknown", "device": label,
                "device_source": "answer_device" if label else ("channel" if e.get("surface") else "none")}
    return None


def _screen_candidate(data_dir):
    """The newest time an app of yours was on screen: POST /presence {"foreground": true}, or a non-null
    route in /surface (sent by shipped builds on every screen change). Never device last_seen, which
    background polling also moves."""
    best = None
    try:
        pres = json.loads(open(_p(data_dir, PRESENCE)).read())
    except (OSError, ValueError):
        pres = {}
    for key, row in (pres.items() if isinstance(pres, dict) else []):
        at = epoch((row or {}).get("foreground_at"))
        if at is not None and (best is None or at > best["at"]):
            best = {"kind": "screen", "ref": f"presence:{key}", "at": at, "surface": (row or {}).get("surface"),
                    "device": (row or {}).get("label") or None,
                    "device_source": "label" if (row or {}).get("label") else "channel"}
    try:
        surf = json.loads(open(_p(data_dir, SURFACE)).read())
    except (OSError, ValueError):
        surf = {}
    for dev, row in ((surf.get("devices") or {}).items() if isinstance(surf, dict) else []):
        if not isinstance(row, dict) or row.get("route") is None:
            continue
        at = epoch(row.get("updated_at"))
        if at is not None and (best is None or at > best["at"]):
            best = {"kind": "screen", "ref": f"surface:{dev}", "at": at, "surface": dev,
                    "device": None, "device_source": "channel"}
    return best


def pick_anchor(data_dir, mode="action", agent=None):
    """Your last action (or, with `agent`, your last action toward that agent: your last message in its chat or
    your last answer on one of its cards; a voice call is the voice assistant's). The screen anchor is the
    last time an app of yours was on screen, whichever agent it showed."""
    if mode == "screen":
        return _screen_candidate(data_dir)
    calls = _call_candidate(data_dir) if agent is None or agent == "arturo" else None
    cands = [c for c in (_answer_candidate(data_dir, agent), calls, _message_candidate(data_dir, agent)) if c]
    if not cands:
        return None
    return max(cands, key=lambda c: (c["at"], -_KIND_ORDER[c["kind"]]))


# ---- outcome ----------------------------------------------------------------------------------------

def outcome(anchor, agents, pending_cards, same=None):
    """done / working / waiting_on_you / unknown, deterministic (RFC 0002 section 5.2)."""
    if anchor["kind"] == "call":
        return dict(anchor.get("journal_outcome") or {"state": "unknown"}, link="/arturo")
    target = anchor.get("target")
    if not target:
        return {"state": "unknown", "link": None}
    link = f"/agents/{target}"
    # `same`: one agent's card passes a matcher for every name of the seat (a green files cards as <root>-gN).
    same = same or (lambda name: name == target)
    mine = [c for c in pending_cards if same(c.get("from_agent")) and (epoch(c.get("created_at")) or 0) > anchor["at"]]
    if mine:
        return {"state": "waiting_on_you", "link": f"/approvals/{mine[0]['id']}", "card_id": mine[0]["id"]}
    row = next((a for a in agents if a.get("id") == target), None)
    if row is None:
        return {"state": "unknown", "link": link}
    state = row.get("state")
    if state == "working":
        return {"state": "working", "link": link}
    if state == "waiting":
        # After you ANSWERED its card, an agent still waiting with no newer card has not resumed yet: working
        # on your answer (RFC §5.2). After a message, a waiting agent is waiting on you.
        return {"state": "working" if anchor["kind"] == "answer" else "waiting_on_you", "link": link}
    if state == "idle" and (row.get("last_used_ts") or 0) > anchor["at"]:
        return {"state": "done", "link": link}
    return {"state": "unknown", "link": link}


# ---- moved since ------------------------------------------------------------------------------------

def moved_since(data_dir, at, pending_cards, agent=None):
    """Dated events after the anchor. Seat STATUS (down, retired, service) is not an event and lives in
    down_now; these are cards, tasks and messages, each only when strictly after `at`. With `agent`, only that
    agent's, filtered in SQL so the LIMITs count its rows, never the fleet's. Rotations are not work and never
    appear (an agent's chat is one continuous conversation to you), nor does an item that only reports one."""
    out = []
    def where(col):
        return _seat_where(col, agent) if agent is not None else ("", ())
    mine = (lambda name: True) if agent is None else (lambda name: is_seat(name, agent))
    for c in pending_cards:
        if not mine(c.get("from_agent")):
            continue
        t = epoch(c.get("created_at"))
        if t is not None and t > at:
            who = seat_root(c.get("from_agent"))      # the seat, never a generation's session name
            out.append({"kind": "card", "at": t, "agent": who,
                        "text": f"{who} asks: {_trim(c.get('question'), 100)}",
                        "link": f"/approvals/{c['id']}"})
    db = _p(data_dir, ("state", "tasks.db"))
    w, a = where("assigned_to")
    for r in _rows(db, "SELECT id, title, assigned_to, completed_at FROM tasks "
                       "WHERE status IN ('done','completed') AND completed_at IS NOT NULL"
                       + w + " ORDER BY completed_at DESC LIMIT 50", a):
        if not mine(r.get("assigned_to")):
            continue
        t = epoch(r.get("completed_at"))
        if t is not None and t > at:
            who = seat_root(r.get("assigned_to"))
            out.append({"kind": "task_done", "at": t, "agent": who,
                        "text": f"Done: {_trim(r.get('title'), 100)}" + (f" ({who})" if who else ""),
                        "link": f"/tasks/{r['id']}"})
    w, a = where("from_agent")
    for r in _rows(db, "SELECT id, from_agent, subject, created_at FROM messages WHERE to_agent='operator'"
                       + w + " ORDER BY created_at DESC LIMIT 50", a):
        if not mine(r.get("from_agent")):
            continue
        t = epoch(r.get("created_at"))
        if t is not None and t > at:
            who = seat_root(r.get("from_agent"))
            out.append({"kind": "message", "at": t, "agent": who,
                        "text": f"{who}: {_trim(r.get('subject'), 100)}", "link": "/chat"})
    dated = sorted((m for m in out if m["at"] is not None and not is_lineage(m["text"])),
                   key=lambda m: m["at"], reverse=True)
    return [dict(m, at=iso(m["at"])) for m in dated]


def down_now(data_dir, agents):
    """Registered AGENT seats that are down NOW. Kept OUT of `moved`: the fleet scan has no crash time, so a
    seat down since before the anchor would read as news. A service seat (runtime "service") is never listed:
    its liveness is its declared probe, not a tmux pane (identity_store/status_reconcile.py). `crashed` is
    only ever set on registered seats, and long-dead relics read offline (compute_agents)."""
    services = _service_ids(data_dir)
    return [{"kind": "crash", "agent": a.get("id"), "text": f"{a.get('id')} is down", "link": f"/agents/{a.get('id')}"}
            for a in agents
            if a.get("id") not in services and not a.get("unregistered")
            and a.get("state") in ("crashed", "stopped")]


CARDS_MAX = 10


def cards_since(data_dir, at, pending_cards, agent=None, cap=CARDS_MAX):
    """Cards since `at` (Shaw rule 2, 12-02): every card filed for you that still waits, and every card you
    answered, newest first, up to `cap` (None: all of them, for counting). With `agent`, that agent's only.
    Lineage cards never appear."""
    mine = (lambda name: True) if agent is None else (lambda name: is_seat(name, agent))
    out = []
    for c in pending_cards:
        t = epoch(c.get("created_at"))
        if mine(c.get("from_agent")) and t is not None and t > at and not is_lineage(c.get("question")):
            out.append({"id": c["id"], "title": _trim(c.get("question"), 100), "state": "waiting", "at": t})
    # A dismissed card (status discarded: mark_discarded stamps answered_at and answered_by too) is not an answer.
    sql = ("SELECT id, from_agent, question, answered_at FROM approval_requests WHERE answered_at IS NOT NULL "
           "AND answered_by='operator' AND COALESCE(answer_surface,'') != 'agent_cli' "
           "AND COALESCE(status,'') != 'discarded' AND answered_at > ?")
    args = (iso(max(at - 1, 0)),)     # text compare across "Z"/"+00:00" and fractions: a second early, re-checked below
    if agent is not None:
        where, wargs = _seat_where("from_agent", agent)
        sql, args = sql + where, args + wargs
    for r in _rows(_p(data_dir, ("state", "tasks.db")), sql + " ORDER BY answered_at DESC LIMIT 50", args):
        t = epoch(r.get("answered_at"))
        if mine(r.get("from_agent")) and t is not None and t > at and not is_lineage(r.get("question")):
            out.append({"id": r["id"], "title": _trim(r.get("question"), 100), "state": "answered", "at": t})
    out.sort(key=lambda c: c["at"], reverse=True)
    return [dict(c, at=iso(c["at"])) for c in (out if cap is None else out[:cap])]


_NOT_DOWN_STATUSES = ("retired", "parked", "archived")


def _service_ids(data_dir):
    """Registry seats that can never be "down": runtime "service" (liveness is a declared probe), and seats
    whose own registry status says they are retired, parked or archived (not supposed to be running)."""
    try:
        agents = json.loads(open(_p(data_dir, ("registry.json",))).read()).get("agents") or {}
    except (OSError, ValueError, AttributeError):
        return set()
    if not isinstance(agents, dict):
        return set()
    return {k for k, v in agents.items() if isinstance(v, dict)
            and (v.get("runtime") == "service" or v.get("status") in _NOT_DOWN_STATUSES)}


# ---- summary ----------------------------------------------------------------------------------------

def anchor_id(anchor, agent=None):
    """The anchor's id, also the summary cache key. One agent's card gets its own (the same action can anchor
    the fleet card and that agent's, with different moved lists: one key would rewrite the cache each time)."""
    key = f"{anchor['kind']}|{anchor['ref']}" + (f"|agent={agent}" if agent is not None else "")
    return "a_" + hashlib.sha256(key.encode()).hexdigest()[:12]


# Phrasings only a rotation (blue/green swap) or the machinery around it writes, each tied to the fleet's own wording
# (a bare "hydrate", "swap 2", "promoted ->" or "rotation complete" is ordinary client work). A card item, task or
# message whose text reads like one is lineage bookkeeping, not work; a summary that says one is never served
# (gm 12-02).
_LINEAGE = re.compile(
    r"\bmoved to generation\s+\d+|\(generation\s+\d+\)|\bcanonical\b[^;.]{0,40}\bgeneration\s+\d+"
    r"|\[WAL DELTA\]|\[LINEAGE|\[ROTATION\]|\[PROMOTE\]|\bpromoted:\s|\bpromoted\s+\S+-g(?:en)?\d+\s*->"
    r"|\bblue[- ]green\s+swap|\bbg-hydrate\b|\bhydrate\s+digest\b|\bhydrate\s+from\s+\S+\s+blue\b|\breincarnat"
    r"|\b(?:predecessor|successor)\s+(?:seat|generation|session)\b"
    r"|\brotat(?:ed|ion|ing)\s+(?:to|into)\s+(?:a\s+)?(?:new\s+)?(?:generation|gen)\b"
    r"|\brotation\s+(?:complete|done|landed)\s+for\s+\S+-g(?:en)?\d+", re.I)


def is_lineage(text):
    return bool(_LINEAGE.search(text or ""))


def rules_summary(moved):
    if not moved:
        return "Nothing moved since then."
    head = "; ".join(m["text"] for m in moved[:3])
    more = len(moved) - 3
    return head + (f"; and {more} more." if more > 0 else ".")


def _safe(text, scan):
    """The text, or None when the secret scan flags it (agent_file.scan_secrets: the product's own scanner)."""
    if text is None:
        return None
    try:
        return None if scan(text.encode("utf-8")) else text
    except Exception:   # noqa: BLE001 — a scanner that breaks must not let text through
        return None


def summary(data_dir, aid, moved, *, scan, write_brain=None):
    """The cached summary for this anchor. The cache is keyed on the anchor id and holds the moved count it
    was written for; a new anchor or a changed count is a miss. A miss returns the rules sentence now and,
    when write_brain is given, hands (aid, moved) to it to write a better one later (the gateway runs it off
    the request path). Every text is secret-scanned before it is stored or served."""
    path = os.path.join(_p(data_dir, SUMMARY_DIR), f"{aid}.json")
    try:
        cached = json.loads(open(path).read())
    except (OSError, ValueError):
        cached = None
    if isinstance(cached, dict) and cached.get("moved_count") == len(moved) and _safe(cached.get("text"), scan) \
            and not is_lineage(cached.get("text")):
        return {"text": cached["text"], "anchor_id": aid, "generated_at": cached.get("generated_at"),
                "source": cached.get("source", "rules")}
    text = _safe(rules_summary(moved), scan) or f"{len(moved)} things moved since then."
    store_summary(data_dir, aid, len(moved), text, "rules", scan=scan)
    if write_brain is not None:
        write_brain(aid, moved)
    return {"text": text, "anchor_id": aid, "generated_at": iso(time.time()), "source": "rules"}


def store_summary(data_dir, aid, moved_count, text, source, *, scan):
    text = _safe(text, scan)
    if text is None or is_lineage(text):        # a brain that writes about a rotation is not stored
        return False
    d = _p(data_dir, SUMMARY_DIR)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump({"moved_count": moved_count, "text": text, "source": source,
                   "generated_at": iso(time.time())}, f)
    os.replace(tmp, os.path.join(d, f"{aid}.json"))
    return True


# ---- the card ---------------------------------------------------------------------------------------

def _tail_json(path, n):
    """The JSON object rows of a .jsonl file (its last n lines; every line when n is None); [] when unreadable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            lines = lines if n is None else lines[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def _person_row(e):
    """A ledger row a PERSON made (never automation: person false, or an unmarked row with no device and no surface)."""
    person = e.get("person")
    return person is not False and bool(person or e.get("device") or e.get("surface"))


_TERMINAL_CACHE: dict = {}
TERMINAL_OPEN_MAX_S = 12 * 3600   # an open with no close older than this is a dropped socket, not you typing
CALL_LIVE_MAX_S = 4 * 3600        # a call journal still "live" this long after it started was never closed


def _terminal_last(data_dir):
    """{(target, device): (event, epoch)} of the newest person live-terminal row per seat and device, over the ledger
    and its rotated file; cached on each file's (size, mtime)."""
    base = _p(data_dir, LEDGER)
    paths = [base + ".1", base]
    key = []
    for path in paths:
        try:
            st = os.stat(path)
            key.append((path, st.st_size, st.st_mtime_ns))
        except OSError:
            key.append((path, None, None))
    key = tuple(key)
    hit = _TERMINAL_CACHE.get(str(data_dir))
    if hit and hit[0] == key:
        return hit[1]
    out = {}
    for path in paths:
        for e in _tail_json(path, None):
            if e.get("kind") != "terminal" or not _person_row(e):
                continue
            t = epoch(e.get("at"))
            k = (e.get("target"), e.get("device"))
            if t is not None and (k not in out or t >= out[k][1]):
                out[k] = (e.get("event"), t)
    _TERMINAL_CACHE[str(data_dir)] = (key, out)
    return out


def last_input_at(data_dir, now=None):
    """Epoch of your last input ANYWHERE, or None. Counted only on positive evidence that a person made it:
      - a message you sent any agent (the whole ledger and its rotated file; never an automated send)
      - an answer on any card (answered_by operator)
      - a voice call: its end, or now while it is still live (a journal left live past CALL_LIVE_MAX_S: its start)
      - a live terminal you attached: its close, or now while it is still open (an open older than
        TERMINAL_OPEN_MAX_S is a dropped socket)
      - an answer to a live menu that carries a device, or came from the web and names who answered (a bare
        fleet-bearer answer, which an agent can make, is never counted)"""
    now = time.time() if now is None else now
    times = []
    answer = _answer_candidate(data_dir)
    if answer:
        times.append(answer["at"])
    call = _call_candidate(data_dir)
    if call:
        live = (call.get("journal_outcome") or {}).get("state") == "working" and now - call["at"] <= CALL_LIVE_MAX_S
        times.append(now if live else call["at"])
    times += [epoch(at) for at in last_person_message_at(data_dir).values()]
    for event, t in _terminal_last(data_dir).values():
        times.append(now if event == "open" and now - t <= TERMINAL_OPEN_MAX_S else t)
    for e in _tail_json(_p(data_dir, MENU_ANSWERS), None):
        if e.get("device") or (e.get("surface") == "web" and str(e.get("by") or "").strip()):
            times.append(epoch(e.get("at")))
    times = [t for t in times if t is not None]
    return min(max(times), now) if times else None


_MIN_AWAY_CACHE = {}


def min_away_s():
    """orchestra.toml [away] min_away_s (ORCHESTRA_CONFIG, else <ORCHESTRA_ROOT or the repo>/orchestra.toml, as
    push_tokens reads it), a whole number of seconds >= 0; else 1800. Re-read when the file changes, so it can be
    tuned without a release or a restart."""
    root = os.environ.get("ORCHESTRA_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = os.environ.get("ORCHESTRA_CONFIG") or os.path.join(root, "orchestra.toml")
    try:
        key = (cfg, os.stat(cfg).st_mtime_ns) if cfg else None
    except OSError:
        key = None
    if key is None:
        return AWAY_MIN_S_DEFAULT
    if _MIN_AWAY_CACHE.get("key") == key:
        return _MIN_AWAY_CACHE["value"]
    value = AWAY_MIN_S_DEFAULT
    try:
        import tomllib
        with open(cfg, "rb") as fh:
            raw = (tomllib.load(fh).get("away") or {}).get("min_away_s")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            value = raw
    except Exception:   # noqa: BLE001 -- an unreadable config keeps the default, never a crash
        pass
    _MIN_AWAY_CACHE.update(key=key, value=value)
    return value


REPLIES_MAX = 20            # newest first; replies_count keeps the total
DELIVERABLES_MAX = 10
ONE_LINE = 140
ANSWER_TEXT = 600           # the outcome's whole answer, paragraph breaks kept (gm 12-08: his ask's answer, not line 1)
_MD_LINK = re.compile(r"\[([^\]]{1,200})\]\((https?://[^\s)]+)\)")
_BARE_URL = re.compile(r"https?://[^\s<>()`]+")


def one_line(text):
    """A reply's first line of words: heading, quote and list marks, bold and code marks and link syntax dropped (an
    issue number or a snake_case word is kept), cut at ONE_LINE."""
    first = next((l.strip() for l in str(text or "").split("\n") if l.strip() and not l.strip().startswith("```")), "")
    plain = re.sub(r"^(?:#{1,6}\s+|>\s*|[-*]\s+)+", "", first)
    plain = re.sub(r"\s+", " ", re.sub(r"\*\*|__|`", "", _MD_LINK.sub(r"\1", plain))).strip()
    plain = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", plain)
    return plain if len(plain) <= ONE_LINE else plain[:ONE_LINE - 1].rstrip() + "…"


def answer_text(text):
    """A reply as plain text for the strip's answer: every paragraph, in order, blank lines between them kept as one
    blank line; a code block and the ack marker line dropped; heading and quote marks, bold and code marks and link
    syntax dropped as one_line does, a list item kept as "• item". Cut at ANSWER_TEXT on a word, with "…"."""
    paras, cur, fence = [], [], False
    for raw in str(text or "").split("\n"):
        line = raw.strip()
        if line.startswith("```"):
            fence = not fence
            continue
        if fence or line == ACK_MARK:
            continue
        if not line:
            if cur:
                paras.append(cur)
                cur = []
            continue
        bullet = re.match(r"^(?:[-*]|\d+[.)])\s+", line)
        plain = re.sub(r"^(?:#{1,6}\s+|>\s*|[-*]\s+)+", "", line)
        plain = re.sub(r"\s+", " ", re.sub(r"\*\*|__|`", "", _MD_LINK.sub(r"\1", plain))).strip()
        plain = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", plain)
        if plain:
            cur.append(("• " + plain) if bullet and not re.match(r"^\d", line) else plain)
    if cur:
        paras.append(cur)
    out = "\n\n".join("\n".join(p) for p in paras)
    if len(out) <= ANSWER_TEXT:
        return out
    cut = out[:ANSWER_TEXT - 1]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    return (cut[:space] if space > ANSWER_TEXT // 2 else cut).rstrip() + "…"


def deliverables(replies, scan=None):
    """The links in the replies (oldest first in), newest reply first out, each once: a markdown link keeps its text as
    the title, a bare URL is titled by its host and path. With `scan` (gm 12-08), a link whose URL or title the secret
    scan flags is left out, so it neither shows nor takes one of the DELIVERABLES_MAX places."""
    out, seen = [], set()

    def add(title, url):
        full = re.sub(r"[.,;:!?)\]'\"]+$", "", url)
        u = full[:300]
        if not re.match(r"^https?://[^\s/]+", u) or u in seen or len(out) >= DELIVERABLES_MAX:
            return
        name = title.strip() or re.sub(r"^https?://", "", full)
        if _flagged(full, scan) or _flagged(name, scan):     # the whole URL and title, cut only after (codex-gm #885)
            return
        seen.add(u)
        out.append({"title": name[:80], "url": u})
    for r in reversed(replies):
        text = str(r.get("text") or "")
        for m in _MD_LINK.finditer(text):
            add(m.group(1), m.group(2))
        for m in _BARE_URL.finditer(_MD_LINK.sub(" ", text)):
            add("", m.group(0))
    return out


def in_short(replies=0, waiting=0, answered=0, links=0, other=0, partial=False):
    """One line counting what landed. "Nothing moved since then." only when nothing did. `partial`: only part of the
    chat could be read, so the answer count is a floor ("at least 3 answers"), never read as the count."""
    bits = []
    for k, one, many in ((replies, "answer", "answers"), (waiting, "card waiting on you", "cards waiting on you"),
                         (answered, "card you answered", "cards you answered"), (links, "link", "links"),
                         (other, "other update", "other updates")):
        if k > 0:
            bits.append(f"{'at least ' if partial and one == 'answer' else ''}{k} {one if k == 1 else many}")
    if not bits:
        return "Nothing moved since then."
    return "Since you last looked: " + (bits[0] if len(bits) == 1 else ", ".join(bits[:-1]) + " and " + bits[-1]) + "."


ACK_MARK = "⤷ continuing"   # the last line of a seat's first short reply to a request that needs work (FOUNDATION §1)


def is_ack(text):
    """True for an acknowledgement reply: its last non-blank line is the ack marker. It says the work started, never
    how the request ended."""
    lines = [l.strip() for l in str(text or "").split("\n") if l.strip()]
    return bool(lines) and lines[-1] == ACK_MARK


def _read_replies(replies_fn, agent, start):
    """replies_fn's answer as {"replies": [dict], "count", "partial", ...}, or None when it could not be read."""
    try:
        got = replies_fn(agent, start)
    except Exception:   # noqa: BLE001 -- the card never fails on its replies
        return None
    if not isinstance(got, dict) or not isinstance(got.get("replies"), list):
        return None
    return dict(got, replies=[r for r in got["replies"] if isinstance(r, dict)])


# What may open the turn that answers your action (the API's `opener` on each reply): your own words, or, for a card you
# answered, the line that relays the answer. A turn agent mail, a background job or a harness line opened is the seat's
# own later work, never the answer to you (gm 12-06: the Outcome quoted a 13:00 alarm-digest reply, not the draft he
# asked for at 11:xx).
ANSWER_OPENERS = {"message": frozenset({"person"}),
                  "answer": frozenset({"person", "decision", "questionnaire", "approval", "human_task"})}


def _answering_turns(anchor_replies, kind):
    """The replies of the turns that answer the anchor, grouped by turn, oldest turn first; None when the replies do not
    say their turn and opener (an older API)."""
    if not anchor_replies or not all(isinstance(r.get("turn"), int) and "opener" in r for r in anchor_replies):
        return None
    turns = {}
    for r in anchor_replies:
        if r.get("opener") in ANSWER_OPENERS[kind]:
            turns.setdefault(r["turn"], []).append(r)
    return [turns[t] for t in sorted(turns)]


def _outcome_from_replies(card, anchor_replies):
    """gm 12-03 (Shaw: "a lie"): the anchor's outcome comes from what the chat ANSWERED after it, not from the seat's
    pane state now (a seat busy with later work read as "still working" on a question it had answered). A reply after
    your action that is not an ack-only reply makes it "done", with that answer's first line; ack-only replies leave
    a busy seat "working". A card of the seat's still waiting on you keeps "waiting_on_you". The replies come from the
    stitched chat, so an answer a later generation gave (a swap mid-thread) counts.
    gm 12-06: the answer is the FIRST turn after your action that answers it, and that turn's closing reply, never the
    newest reply: replies in turns mail or a hook opened later are not answers to you (ANSWER_OPENERS).
    gm 12-08: a done outcome also carries answer_text, the whole answer (answer_text()); answer stays its first line."""
    anchor = card.get("anchor") or {}
    out = anchor.get("outcome")
    if not isinstance(out, dict) or anchor.get("kind") not in ("message", "answer") or anchor_replies is None:
        return
    if out.get("card_id"):
        return
    turns = _answering_turns(anchor_replies, anchor["kind"])
    if turns is not None:
        # An answer never ends on the ack marker (FOUNDATION §1), so a turn that closes on it is progress; the answer is
        # the closing reply of the first turn that does not.
        closing = next((t[-1] for t in turns if not is_ack(t[-1].get("text"))), None)
        if closing is not None:
            anchor["outcome"] = dict(out, state="done", answer=one_line(closing.get("text")),
                                     answer_text=answer_text(closing.get("text")), answered_at=closing.get("ts"),
                                     _src=closing.get("text"))
        elif turns:
            anchor["outcome"] = dict(out, state="working", progress=one_line(turns[-1][-1].get("text")),
                                     _src=turns[-1][-1].get("text"))
        return
    # An answer never ends on the ack marker (FOUNDATION §1: a progress reply may, the answer never does), so a reply
    # that does is progress: its first line rides a working outcome, never a "done".
    final = [r for r in anchor_replies if not is_ack(r.get("text"))]
    if final:
        anchor["outcome"] = dict(out, state="done", answer=one_line(final[-1].get("text")),
                                 answer_text=answer_text(final[-1].get("text")), answered_at=final[-1].get("ts"),
                                 _src=final[-1].get("text"))
    elif anchor_replies:
        anchor["outcome"] = dict(out, state="working", progress=one_line(anchor_replies[-1].get("text")),
                                 _src=anchor_replies[-1].get("text"))


HIDDEN = "(hidden: looked like a secret)"


def _flagged(text, scan):
    """True when the secret scan flags the WHOLE reply text (gm 12-08: the replies route redacts first; this catches
    what its redactor missed). The whole text, never a line cut from it: a cut can split a secret into a prefix the
    scan no longer recognises (codex-gm on #885). Without a scan (a direct caller), nothing is flagged."""
    return scan is not None and bool(text) and _safe(str(text), scan) is None


def _scan_outcome(card, scan):
    """The outcome's answer and progress read HIDDEN and answer_text is dropped (a client falls back to the hidden
    answer) when the scan flags the reply they were cut from. The source is never sent."""
    out = (card.get("anchor") or {}).get("outcome")
    if not isinstance(out, dict):
        return
    src = out.pop("_src", None)
    if not _flagged(src, scan):
        return
    for key in ("answer", "progress"):
        if out.get(key):
            out[key] = HIDDEN
    out.pop("answer_text", None)


def _add_replies(card, agent, since, replies_fn, moved_cards=0, card_totals=None, scan=None):
    """Shaw rule 2: one agent's replies since `since` (else since the anchor: your last action toward it), their links,
    and in_short; a rules summary that says "Nothing moved" while anything landed says in_short instead.
    replies_fn(agent, start_epoch) -> {"replies": [{ts, text}] oldest first (redacted), "count", "partial"}, or None
    when they could not be read (then in_short says so rather than "Nothing moved")."""
    got, unread = {"replies": [], "count": 0, "partial": False}, False
    anchor_at = epoch((card.get("anchor") or {}).get("at"))
    anchor_replies = None
    if agent is not None and replies_fn is not None:
        start = since if since is not None else (anchor_at or 0.0)
        got = _read_replies(replies_fn, agent, start)
        if got is None:
            got, unread = {"replies": [], "count": 0, "partial": True}, True
        elif anchor_at is not None and start <= anchor_at:
            # A look before your action: only the replies AFTER the action answer it.
            anchor_replies = [r for r in got["replies"] if (epoch(r.get("ts")) or 0) > anchor_at]
        if anchor_at is not None and anchor_replies is None:
            # The look came after your action: the answer to it may predate the look, so read from the action too.
            wide = _read_replies(replies_fn, agent, anchor_at)
            anchor_replies = None if wide is None else wide["replies"]
            if unread and wide is not None:
                # gm msg_440adb90 (12-04): the read from the look timed out on a cold chat parse that the API finished
                # anyway, so the read from the action answered from its cache. Read the look again (now warm); failing
                # that, count the look from the action's rows: a floor (turns unknown), never "could not read".
                again = wide if start == anchor_at else _read_replies(replies_fn, agent, start)
                if again is not None:
                    got, unread = again, False
                else:
                    rows = [r for r in wide["replies"] if (epoch(r.get("ts")) or 0) > start]
                    got, unread = {"replies": rows, "count": len(rows), "answers": 1 if rows else 0, "partial": True}, False
    _outcome_from_replies(card, anchor_replies)
    _scan_outcome(card, scan)
    replies = got["replies"]
    count = got.get("count") if isinstance(got.get("count"), int) else len(replies)
    # gm 12-02: the headline counts ANSWERS (turns), the rows stay complete (every reply the chat drew).
    answers = got.get("answers") if isinstance(got.get("answers"), int) else count
    links = deliverables(replies, scan)
    cards = card.get("cards") or []
    other = max(0, (card.get("moved_count") or 0) - moved_cards)
    card["replies"] = [{"ts": r.get("ts"),
                        "one_line": HIDDEN if _flagged(r.get("text"), scan) else one_line(r.get("text"))}
                       for r in replies[-REPLIES_MAX:]][::-1]
    card["replies_count"], card["replies_answers"] = count, answers
    card["replies_partial"], card["deliverables"] = bool(got.get("partial")), links
    # replies_unread: no read answered, so what moved in this chat is unknown (a client never draws "nothing moved").
    card["replies_unread"] = unread
    if card_totals is None:
        card_totals = (sum(1 for c in cards if c.get("state") == "waiting"),
                       sum(1 for c in cards if c.get("state") == "answered"))
    card["in_short"] = in_short(answers, card_totals[0], card_totals[1], len(links), other, partial=bool(got.get("partial")))
    if unread and card["in_short"].startswith("Nothing moved"):
        card["in_short"] = "Couldn't read this chat's replies just now."
    elif got.get("partial") and card["in_short"].startswith("Nothing moved"):
        # Only part of the chat could be read: what was read moved nothing, the rest is unknown.
        card["in_short"] = "Couldn't read all of this chat's replies just now."
    elif since is not None and card["in_short"].startswith("Nothing moved"):
        # The window starts at your last LOOK: say so, so it never reads as "nothing happened since you asked".
        card["in_short"] = "Nothing new since you last looked."
    text = (card.get("summary") or {}).get("text")
    if (not text or text.startswith("Nothing moved")) and (count or cards or links or unread or got.get("partial")
                                                           or not card["in_short"].startswith("Nothing moved")):
        card["summary"] = dict(card.get("summary") or {}, text=card["in_short"], source="rules")
    return card


def build(data_dir, agents, pending_cards, *, mode="action", scan, write_brain=None, agent=None, now=None, since=None,
          replies_fn=None):
    """The card. With `agent` (GET /away?agent=<id>): that agent's card: your last action toward it, its own
    items since (up to MOVED_MAX_AGENT; moved_count counts up to 50 per source), its summary, and down_now for it alone,
    and `agent`: the registry id it is for (a client draws a strip only when this names its chat's agent; an API
    without ?agent= support answers the fleet card, which never carries it). Without: the fleet card, unchanged.

    Every answer carries `away_for_s` (seconds since your last input anywhere; None when there has been none) and
    `show` (away_for_s >= min_away_s(), or no input yet). Shaw 12-02: the card appears only after that long without
    input from you. With show false the card keeps its anchor and moved_count but sends no items, no summary
    nor down_now; the client draws nothing.

    `since` (epoch; GET /away?since=<iso>, the client's last-presence time, Shaw rule 2 12-02): what moved is counted
    from then, not from your last action, so the card says what happened since you last LOOKED. A `since` in the
    future, or none, falls back to the anchor (your last action). The card also carries `cards`: cards filed for you
    that still wait and cards you answered, in that window (cards_since), and, for one agent's card, every reply its
    chat drew for you since then (`replies_fn`, the API's GET /api/agents/<id>/replies), their links (`deliverables`)
    and `in_short`, the one line counting them. One builder for the web (/api/away forwards here) and the apps."""
    now = time.time() if now is None else now
    since = since if since is not None and since <= now else None
    last = last_input_at(data_dir, now)
    away_for_s = None if last is None else max(0, int(now - last))
    threshold = min_away_s()
    show = last is None or away_for_s >= threshold
    # A held card writes nothing (no summary cache, no brain): it is computed for its anchor and count only.
    card = _card(data_dir, agents, pending_cards, mode=mode, scan=scan, write_brain=write_brain, agent=agent,
                 since=since, held=not show, now=now)
    moved_cards = card.pop("_moved_cards", 0)
    card_totals = (card.pop("_cards_waiting", 0), card.pop("_cards_answered", 0))
    if agent is not None:
        card["agent"] = seat_root(agent)
    # min_away_s rides every answer: an app decides on foreground whether to ask at all (ios-watch-dev 12-02).
    card["away_for_s"], card["show"], card["min_away_s"] = away_for_s, show, threshold
    if not show:
        card["moved"], card["summary"], card["down_now"], card["cards"] = [], None, [], []
        card.update(replies=[], replies_count=0, replies_answers=0, replies_partial=False, replies_unread=False,
                    deliverables=[], in_short=None)
        return card
    return _add_replies(card, None if agent is None else seat_root(agent), since, replies_fn, moved_cards, card_totals,
                        scan=scan)


def _card(data_dir, agents, pending_cards, *, mode, scan, write_brain, agent, since=None, held=False, now=None):
    cap = MOVED_MAX if agent is None else MOVED_MAX_AGENT
    if agent is not None:
        agent = seat_root(agent)       # any of the seat's names asks for the seat (send the registry id)
    downs = down_now(data_dir, agents)
    if agent is not None:
        downs = [d for d in downs if d.get("agent") == agent]
    anchor = pick_anchor(data_dir, mode, agent)
    if anchor is None:
        if mode == "screen":
            # No presence row: nothing to count moved items from, but a look (`since`) still lists its cards.
            return {"ok": True, "anchor": None, "reason": "no_presence_yet",
                    "moved": [], "moved_count": 0, "down_now": downs, "summary": None,
                    "since": None if since is None else iso(since),
                    **_cards_part(data_dir, 0.0 if since is None else since, pending_cards, agent, scan)}
        # No action of yours yet (a fresh install, or none toward this agent): "Welcome back" with everything
        # since the install started (RFC 0002 §5.2), i.e. every dated event, newest first.
        start = 0.0 if since is None else since
        moved = moved_since(data_dir, start, pending_cards, agent)
        return {"ok": True, "anchor": None, "reason": "no_action_yet", "moved": moved[:cap],
                "moved_count": len(moved), "down_now": downs, "summary": None,
                "since": None if since is None else iso(since),
                **_cards_part(data_dir, start, pending_cards, agent, scan),
                "_moved_cards": sum(1 for m in moved if m.get("kind") == "card")}
    start = anchor["at"] if since is None else since
    moved = moved_since(data_dir, start, pending_cards, agent)
    if agent is not None:
        anchor = dict(anchor, target=agent)   # a session name in the ledger is the seat: outcome reads the agents list
    aid = anchor_id(anchor, agent)
    if agent is None and anchor.get("target"):
        # The fleet card names the seat too (its ledger target is a generation's session name); after the id, which
        # stays keyed as it was so cached summaries keep their anchor.
        anchor = dict(anchor, target=seat_root(anchor["target"]))
    seat = anchor.get("target")
    out_anchor = {k: anchor.get(k) for k in ("kind", "surface", "device", "device_source", "said", "target")}
    out_anchor["surface"] = norm_surface(out_anchor.get("surface"))
    out_anchor["said"] = _safe(out_anchor.get("said"), scan)
    out_anchor.update(id=aid, at=iso(anchor["at"]))
    if anchor["kind"] != "screen":
        out_anchor["outcome"] = outcome(anchor, agents, pending_cards,
                                        None if not seat else (lambda name: is_seat(name, seat)))
        if out_anchor["outcome"].get("summary") is not None:
            out_anchor["outcome"]["summary"] = _safe(out_anchor["outcome"]["summary"], scan)
    shown = moved[:cap]
    for m in shown:
        m["text"] = _safe(m["text"], scan) or "(hidden: looked like a secret)"
    if held:
        said = None                            # held back: nothing is written, nothing is sent
    elif since is not None:
        # A window from `since` is its own, and a since moves with every look: the rules sentence, never cached nor
        # handed to the brain (one file per look would grow without end).
        said = {"text": _safe(rules_summary(moved), scan) or f"{len(moved)} things moved since then.",
                "anchor_id": aid, "generated_at": iso(time.time() if now is None else now), "source": "rules"}
    else:
        said = summary(data_dir, aid, moved, scan=scan, write_brain=write_brain)
    return {"ok": True, "anchor": out_anchor, "moved": shown, "moved_count": len(moved),
            "down_now": downs, "since": None if since is None else iso(since),
            **_cards_part(data_dir, start, pending_cards, agent, scan),
            "summary": said, "_moved_cards": sum(1 for m in moved if m.get("kind") == "card")}


def _cards_part(data_dir, start, pending_cards, agent, scan):
    """`cards` (up to CARDS_MAX) plus the window's totals: in_short counts every card, not just the ones listed."""
    every = cards_since(data_dir, start, pending_cards, agent, cap=None)
    return {"cards": _safe_cards(every[:CARDS_MAX], scan),
            "_cards_waiting": sum(1 for c in every if c["state"] == "waiting"),
            "_cards_answered": sum(1 for c in every if c["state"] == "answered")}


def _safe_cards(cards, scan):
    for c in cards:
        c["title"] = _safe(c["title"], scan) or "(hidden: looked like a secret)"
    return cards


# ---- writers the gateway calls ----------------------------------------------------------------------

def record_presence(data_dir, key, *, label=None, surface=None, now=None):
    """Store {label, surface, foreground_at} for one device key, debounced (PRESENCE_DEBOUNCE_S): clients send
    on every foreground. Only these three fields; nothing from the screen (gm condition)."""
    now = time.time() if now is None else now
    path = _p(data_dir, PRESENCE)
    try:
        cur = json.loads(open(path).read())
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    prev = cur.get(key) or {}
    if (epoch(prev.get("foreground_at")) or 0) > now - PRESENCE_DEBOUNCE_S:
        return False
    cur[key] = {"label": _trim(label, 64) if label else None, "surface": _trim(surface, 16) if surface else None,
                "foreground_at": iso(now)}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(cur, f)
    os.replace(tmp, path)
    return True


LEDGER_MAX_BYTES = 2 * 1024 * 1024


def record_message(data_dir, target, said, *, device=None, surface=None, scan, now=None, person=None):
    """Append one operator chat send to the operator-actions ledger (gm msg_71cd9caa). The gateway calls it
    ONLY after a DELIVERED or HELD /agent-message. `said` is cut to SAID_MAX and secret-scanned: a flagged
    excerpt is stored as null, never in part. `device` is the gateway's "<device_id>:<label>" (None for the
    fleet bearer), never the token. The file is 0600, rotated at LEDGER_MAX_BYTES keeping one old file, and
    read by this module only."""
    path = _p(data_dir, LEDGER)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.getsize(path) >= LEDGER_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    row = {"kind": "message", "at": iso(time.time() if now is None else now), "target": str(target)[:200],
           "said": _safe(_trim(said), scan), "device": device, "surface": _trim(surface, 16) if surface else None}
    if person is not None:
        row["person"] = bool(person)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(row) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return row


def record_terminal(data_dir, target, event, *, device=None, surface=None, person=None, code=None,
                    reason=None, now=None):
    """Append one live-terminal open or close (GET /terminal/ws) to the operator-actions ledger: who
    (`device` "<id>:<label>", `surface`, `person`) attached to which seat and when, and at the close its
    code. The socket bypasses the verified-inject path (/agent-message's read-back), so these rows are
    the only trace of it. Never a keystroke or a byte of output: the row has no text field at all."""
    path = _p(data_dir, LEDGER)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.getsize(path) >= LEDGER_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    row = {"kind": "terminal", "event": "close" if event == "close" else "open",
           "at": iso(time.time() if now is None else now), "target": str(target)[:200],
           "device": device, "surface": _trim(surface, 16) if surface else None}
    if person is not None:
        row["person"] = bool(person)
    if code is not None:
        row["code"] = int(code)
    if reason:
        row["reason"] = _trim(str(reason), 64)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(row) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return row


_LAST_SENT_CACHE: dict = {}


def last_person_message_at(data_dir):
    """{target: ISO time} of the newest message a PERSON sent each agent through the gateway (a
    paired device, or a surface that says it is a person's). Agent mail never passes here, and a
    send by automation is marked person:false. A row written before that mark counts only when it
    carries a device or a surface, which automation never sends.

    Reads the whole ledger and its one rotated file (record_message keeps each under
    LEDGER_MAX_BYTES), so an agent last talked to long ago is still found; cached by each file's
    (size, mtime), which only change when someone sends."""
    base = _p(data_dir, LEDGER)
    paths = [base + ".1", base]
    key = []
    for path in paths:
        try:
            st = os.stat(path)
            key.append((path, st.st_size, st.st_mtime_ns))
        except OSError:
            key.append((path, None, None))
    key = tuple(key)
    hit = _LAST_SENT_CACHE.get(str(data_dir))
    if hit and hit[0] == key:
        return dict(hit[1])
    out = {}
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("kind") != "message":
                continue
            person = e.get("person")
            if person is False or (person is None and not (e.get("device") or e.get("surface"))):
                continue
            at, target = e.get("at"), e.get("target")
            if isinstance(at, str) and isinstance(target, str) and epoch(at) is not None:
                if target not in out or epoch(at) > epoch(out[target]):
                    out[target] = at
    _LAST_SENT_CACHE[str(data_dir)] = (key, out)
    return dict(out)
