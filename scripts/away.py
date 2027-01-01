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
import math
import re
import sqlite3
import tempfile
import threading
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


def deliverables(replies):
    """The links in the replies (oldest first in), newest reply first out, each once: a markdown link keeps its text as
    the title, a bare URL is titled by its host and path."""
    out, seen = [], set()

    def add(title, url):
        u = re.sub(r"[.,;:!?)\]'\"]+$", "", url)[:300]
        if not re.match(r"^https?://[^\s/]+", u) or u in seen or len(out) >= DELIVERABLES_MAX:
            return
        seen.add(u)
        out.append({"title": (title.strip() or re.sub(r"^https?://", "", u))[:80], "url": u})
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
    newest reply: replies in turns mail or a hook opened later are not answers to you (ANSWER_OPENERS)."""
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
                                     answered_at=closing.get("ts"))
        elif turns:
            anchor["outcome"] = dict(out, state="working", progress=one_line(turns[-1][-1].get("text")))
        return
    # An answer never ends on the ack marker (FOUNDATION §1: a progress reply may, the answer never does), so a reply
    # that does is progress: its first line rides a working outcome, never a "done".
    final = [r for r in anchor_replies if not is_ack(r.get("text"))]
    if final:
        anchor["outcome"] = dict(out, state="done", answer=one_line(final[-1].get("text")), answered_at=final[-1].get("ts"))
    elif anchor_replies:
        anchor["outcome"] = dict(out, state="working", progress=one_line(anchor_replies[-1].get("text")))


def _add_replies(card, agent, since, replies_fn, moved_cards=0, card_totals=None):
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
    replies = got["replies"]
    count = got.get("count") if isinstance(got.get("count"), int) else len(replies)
    # gm 12-02: the headline counts ANSWERS (turns), the rows stay complete (every reply the chat drew).
    answers = got.get("answers") if isinstance(got.get("answers"), int) else count
    links = deliverables(replies)
    cards = card.get("cards") or []
    other = max(0, (card.get("moved_count") or 0) - moved_cards)
    card["replies"] = [{"ts": r.get("ts"), "one_line": one_line(r.get("text"))} for r in replies[-REPLIES_MAX:]][::-1]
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
    return _add_replies(card, None if agent is None else seat_root(agent), since, replies_fn, moved_cards, card_totals)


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


def _you(text):
    """A seat's own words on a tray row, with the owner named in the second person ("your", "you"), as the contract
    items are (accountability.wording, OWNER_NAMES). Unchanged when the module or OWNER_NAMES is absent, or it fails."""
    if not text:
        return text
    try:
        from accountability import wording    # scripts/ is on sys.path, as the gateway imports accountability.*
        return wording.second_person(text)
    except Exception:   # noqa: BLE001 — wording is a nicety: never lose the row over it
        return text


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


# ---- the "Now" tray (contract now-tray v1 + addendum + v1.1..v1.4; step 1) ------------------------------------
#
# One ranked list for Shaw across web, phone and watch, held here: ONE last look, ONE return window and ONE set of
# acts (done / dismiss / snooze / less like this / accept offer), so an act on one device holds on every device.
# Step 1 sources: away (what moved and the answers to his asks since the return opened), card (the tray's card rule,
# at most 5, the rest counted in one card_fold item)
# and in_motion (a seat working on a turn his message or card answer opened). Meetings and obligations (step 2) and
# learning from acts (step 3) plug into the same item model: `extra_items` takes their items, and the ordering code
# already handles their hard rules (score_parts.rule meeting_2h / money_legal), the per-person fold and the backlog.

TRAY_VERSION = 1
LOOK = ("state", "away-look.json")            # {"operator": {last_look, device, surface, reason}}
RETURN = ("state", "away-return.json")        # {"operator": {id, since, opened_at, closed_at}}
ACTS = ("state", "away-tray-acts.json")       # {item_id: {action, state, at, device, until?, reason?}}
ACT_LOG = ("state", "away-tray-acts.jsonl")   # every act, appended: step 3 learns from it (per person and type)
ACT_LOG_MAX_BYTES = 1024 * 1024               # rotated keeping one old file, like the operator-actions ledger
ACTS_MAX = 2000                               # acts kept; past it the oldest whose item is gone go first
# Types whose acts are taken even when the tray does not list the id: register rows intake-dev feeds (backlog triage)
# and step 2's meetings, whose source the act check does not read yet.
OPEN_ACT_TYPES = ("obligation", "backlog", "meeting")
DOWN = ("state", "away-down.json")            # {"episodes": [{seat, since, until}]}: the gateway's sweeps write it
DOWN_KEEP_S = 7 * 86400
DOWN_MAX = 500
DOWN_MIN_S = 600                              # a seat down longer than this during an absence is news (gm 12-31)
DOWN_FOLD_AT = 3                              # 3+ seats down in one absence fold into one item
ROTATION_SLACK_S = 600                        # a promotion or retire this close to an episode's START may explain it
ROTATION_MAX_S = 1800                         # ...only when the seat was back up within this long (a swap that worked)
PARKED_DIR = ("state", "parked")              # parked_resume: <root>.json while a memory ceiling parks a seat
TRAY_LOCK = ("state", ".away-tray.lock")
OPERATOR = "operator"                         # the one person today (attention's _attention_person seam)
LOOK_REASONS = ("foreground", "tray_open", "send", "chat", "close")
LOOK_KEEPS_RETURN = ("foreground", "tray_open")   # move last_look, never close an open return (v1.1)
ITEM_TYPES = ("away", "meeting", "obligation", "card", "in_motion", "backlog", "person_more", "card_fold", "person")
LOW_TYPES = ("card_fold", "backlog")          # always last, in this order, at score 0, and off the badge
ACT_ACTIONS = ("done", "dismiss", "snooze", "less_like_this", "accept_offer")
ACT_STATES = {"done": "done", "dismiss": "dismissed", "snooze": "snoozed", "less_like_this": "less_like_this",
              "accept_offer": "accepted"}
HIDING_ACTIONS = ("done", "dismiss", "less_like_this")
SNOOZE_ONLY_TYPES = ("person",)               # acts refused on these but snooze (v1.6 person rows: open + snooze)
HARD_RULES = ("meeting_2h", "money_legal")    # always in, never folded; the backlog is never raised by them
SNOOZE_PRESETS = ("1h", "tonight", "tomorrow")
TONIGHT_HOUR = 20                             # "tonight": 20:00 in his zone (past it: tomorrow morning)
MORNING_HOUR = 8                              # "tomorrow": 08:00 in his zone
SNOOZE_MAX_S = 30 * 86400
ACTS_KEEP_S = 60 * 86400                      # an act older than this is pruned (its item is long gone)
DECIDE_BY_WINDOW_S = 2 * 3600                 # a card whose decide-by is this close (or past) is urgent
STUCK_CHORE_URGENCY = 10                      # a stuck card with no date, money or person behind it (a device chore)
PERSON_STAKES_MAX = 75.0                      # intake's stakes key: max weight 15 x urgency 5 (stakes._rank_key, #1047)
ASK_LOOKBACK_S = 12 * 3600                    # his asks (messages, card answers) this recent can be in motion
ASK_SEATS_MAX = 8                             # ...on at most this many seats, newest first (one replies read each)
REPLY_ITEMS_PER_SEAT = 3
TYPE_RUN_MAX = 2                              # max 2 of one type in a row
PERSON_MAX = 2                                # max 2 items per person; the rest fold into person_more (v1.3)
WORKING_STATES = ("working", "thinking")
_ITEM_ID = re.compile(r"^(?:%s):[A-Za-z0-9._:@+-]{1,200}$" % "|".join(ITEM_TYPES))
_REASON = re.compile(r"^[a-z_]{1,32}$")


def _tray_read(data_dir, parts):
    try:
        with open(_p(data_dir, parts)) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _tray_write(data_dir, parts, obj):
    """Atomic: a temp file beside it, flushed and fsynced, then renamed; the temp file never outlives a failure."""
    path = _p(data_dir, parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _TrayLock:
    """One writer at a time across the gateway's executor threads (look, return, acts are read-modify-write)."""

    def __init__(self, data_dir, blocking=True):
        self.path, self.blocking = _p(data_dir, TRAY_LOCK), blocking

    def __enter__(self):
        """BlockingIOError when non-blocking and another writer holds it."""
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, *exc):
        import fcntl
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        return False


# -- last look + the return window ------------------------------------------------------------------------------

def get_look(data_dir):
    """GET /away/look: {last_look, device} (both None before the first look)."""
    row = _tray_read(data_dir, LOOK).get(OPERATOR) or {}
    return {"last_look": row.get("last_look"), "device": row.get("device")}


def _open_return(data_dir, last, now, min_away, write):
    """The open return, opening one when he has been away: now - last >= min_away and no return is open, or the open
    one predates this absence (he left again without a send, chat or close; a return must not live for days).
    `write` False: the return a read would open, computed and not stored (the fingerprint's peek)."""
    cur = _tray_read(data_dir, RETURN).get(OPERATOR)
    open_ = cur if isinstance(cur, dict) and cur.get("since") and not cur.get("closed_at") else None
    # `>=`: a return a look opened carries opened_at == that look's last_look, so the next absence must replace it too.
    if last is not None and now - last >= min_away and (open_ is None or last >= (epoch(open_.get("opened_at")) or 0)):
        rid = "ret_" + hashlib.sha256(f"{last}|{now}".encode()).hexdigest()[:12]
        open_ = {"id": rid, "since": iso(last), "opened_at": iso(now), "closed_at": None}
        if write:
            _tray_write(data_dir, RETURN, {OPERATOR: open_})
    return open_


def return_window(data_dir, now=None, min_away=None, write=True):
    """(open return | None, last_look epoch | None) for a tray read (v1.1): a read that finds him away opens a return
    with since = the last look before it, and every read while it is open builds the away section from that since."""
    now = time.time() if now is None else now
    min_away = min_away_s() if min_away is None else min_away
    if not write:
        last = epoch((_tray_read(data_dir, LOOK).get(OPERATOR) or {}).get("last_look"))
        return _open_return(data_dir, last, now, min_away, False), last
    with _TrayLock(data_dir):
        last = epoch((_tray_read(data_dir, LOOK).get(OPERATOR) or {}).get("last_look"))
        return _open_return(data_dir, last, now, min_away, True), last


def record_look(data_dir, reason, *, device=None, surface=None, now=None, min_away=None):
    """POST /away/look: "I looked now", one last_look for every device. `device` is the gateway's "<id>:<label>" from
    the caller's token (None for the fleet bearer), never the body. foreground / tray_open open a return when he was
    away (so a look that lands before the tray read keeps the away section: the race is safe either way) and keep an
    open one; send / chat / close close it. Returns {last_look, device}."""
    if reason not in LOOK_REASONS:
        raise ValueError("reason must be one of " + " | ".join(LOOK_REASONS))
    now = time.time() if now is None else now
    min_away = min_away_s() if min_away is None else min_away
    with _TrayLock(data_dir):
        looks = _tray_read(data_dir, LOOK)
        prev = epoch((looks.get(OPERATOR) or {}).get("last_look"))
        if reason in LOOK_KEEPS_RETURN:
            _open_return(data_dir, prev, now, min_away, True)
        else:
            cur = _tray_read(data_dir, RETURN).get(OPERATOR)
            if isinstance(cur, dict) and not cur.get("closed_at"):
                _tray_write(data_dir, RETURN, {OPERATOR: dict(cur, closed_at=iso(now))})
        looks[OPERATOR] = {"last_look": iso(now), "device": device,
                           "surface": _trim(surface, 16) if surface else None, "reason": reason}
        _tray_write(data_dir, LOOK, looks)
    return {"last_look": iso(now), "device": device}


# -- acts -------------------------------------------------------------------------------------------------------

def _zone(tz):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(tz or "UTC")
    except Exception:  # noqa: BLE001 -- an unknown zone name reads as UTC, never a crash
        return ZoneInfo("UTC")


def snooze_until(until, now=None, tz="UTC"):
    """Epoch a snooze ends: a preset (1h | tonight | tomorrow, in his zone `tz`) or an ISO time with a zone, in the
    future and at most SNOOZE_MAX_S ahead. ValueError otherwise."""
    now = time.time() if now is None else now
    if until in (None, "", "1h"):
        return now + 3600
    if until in ("tonight", "tomorrow"):
        z = _zone(tz)
        local = _dt.datetime.fromtimestamp(now, z)
        tonight = local.replace(hour=TONIGHT_HOUR, minute=0, second=0, microsecond=0)
        if until == "tonight" and local < tonight:
            return tonight.timestamp()
        morning = (local + _dt.timedelta(days=1)).replace(hour=MORNING_HOUR, minute=0, second=0, microsecond=0)
        return morning.timestamp()
    s = str(until)
    if len(s) > 64 or not re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", s):
        raise ValueError("until must be 1h | tonight | tomorrow or an ISO 8601 time with a zone")
    t = epoch(s)
    if t is None or t <= now or t - now > SNOOZE_MAX_S:
        raise ValueError("until must be in the future and within 30 days")
    return t


class UnknownItem(ValueError):
    """An act on an id that is malformed or names no item type: refused (404)."""


def _append_log(data_dir, row):
    path = _p(data_dir, ACT_LOG)
    try:
        if os.path.getsize(path) >= ACT_LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")


def _prune_acts(acts, now, present):
    """Acts older than ACTS_KEEP_S go, unless their item is still present (a dismissed card still pending must not come
    back); then, past ACTS_MAX, the oldest acts whose item is gone go first."""
    present = present or set()
    keep = {k: v for k, v in acts.items() if isinstance(v, dict)
            and ((epoch(v.get("at")) or 0) > now - ACTS_KEEP_S or k in present)}
    if len(keep) > ACTS_MAX:
        gone = sorted((k for k in keep if k not in present), key=lambda k: epoch(keep[k].get("at")) or 0)
        for k in gone[:len(keep) - ACTS_MAX]:
            del keep[k]
    return keep


def record_act(data_dir, item_id, action, *, until=None, reason=None, device=None, now=None, tz="UTC", present=None,
               expand=None):
    """POST /away/tray/act: one act on one item, held here so it holds on every device (item ids are the same in
    every scope). `present`: the ids in the tray now (item_ids). A well-formed id that is not there (answered or
    dismissed on another device, gone with a closed return) is a no-op: {item_id, state: "gone"}, nothing stored, so the
    store holds real items only (register rows and meetings, OPEN_ACT_TYPES, are always taken). An act whose item is
    present is never pruned. None skips the check (tests of the store alone). `expand` (item_ids): a down fold's act is
    also stored on each episode it holds, so a dismissal sticks per seat. Returns {item_id, state, ...}.
    UnknownItem on a malformed id or an unknown type; ValueError on a bad action, snooze or reason.
    TODO(step 2): done on "obligation:<id>" writes back to intake-dev's register (stakes.tray_done), and dismiss
    with reason not_mine | dropped records dismiss:<reason> there; accept_offer hands the offer to its agent."""
    if not isinstance(item_id, str) or not _ITEM_ID.match(item_id):
        raise UnknownItem("item_id must be <type>:<source id> with a known type")
    if action not in ACT_ACTIONS:
        raise ValueError("action must be one of " + " | ".join(ACT_ACTIONS))
    if item_id.split(":", 1)[0] in SNOOZE_ONLY_TYPES and action != "snooze":
        # A person row offers open + snooze only (v1.6): its id never changes, so a hiding act would hide that
        # person's rows (and their job cards) for good (review #1033 r1).
        raise ValueError("a person row takes snooze only")
    if reason is not None and (action != "dismiss" or not isinstance(reason, str) or not _REASON.match(reason)):
        raise ValueError("reason is for dismiss only: a short lowercase word")
    now = time.time() if now is None else now
    row = {"action": action, "state": ACT_STATES[action], "at": iso(now), "device": device}
    if action == "snooze":
        row["until"] = iso(snooze_until(until, now, tz))
    elif until is not None:
        raise ValueError("until is for snooze only")
    if reason:
        row["reason"] = reason
    if present is not None and not _is_present(item_id, present) and item_id.split(":", 1)[0] not in OPEN_ACT_TYPES:
        return {"item_id": item_id, "state": "gone"}          # drop it: nothing is stored for an item that is not there
    with _TrayLock(data_dir):
        acts = _tray_read(data_dir, ACTS)
        members = list((expand or {}).get(item_id) or [])
        for k in [item_id] + members:
            acts[k] = row
        acts = _prune_acts(acts, now, set(present or ()) | {item_id} | set(members))
        _tray_write(data_dir, ACTS, acts)
        _append_log(data_dir, {"item_id": item_id, "type": item_id.split(":", 1)[0], **row})
    return {"item_id": item_id, **row}


def _hidden(act, now):
    """True when this act hides its item now: done, dismiss and less-like-this for good, a snooze until it ends."""
    if not isinstance(act, dict):
        return False
    if act.get("action") in HIDING_ACTIONS:
        return True
    return act.get("action") == "snooze" and (epoch(act.get("until")) or 0) > now


# -- items ------------------------------------------------------------------------------------------------------

def _act(iid, action, label, **body):
    return {"id": action, "label": label, "method": "POST", "path": "/away/tray/act",
            "body": {"item_id": iid, "action": action, **body}}


def _open(label, path):
    return {"id": "open", "label": label, "method": "GET", "path": path, "body": None}


def _item(type_, source_id, *, title, why, stakes, urgency, boosts=0, rule=None, section="now", at=None,
          due_at=None, due_source=None, person=None, company=None, agent=None, progress=None, refs=None, link=None,
          actions=None):
    """One tray Item (contract shape). Keys starting with "_" are the builder's own and never served."""
    iid = f"{type_}:{source_id}"
    score = max(0, min(100, int(round(stakes + urgency + boosts))))
    return {"id": iid, "type": type_, "section": section, "title": title, "why": why, "score": score,
            "score_parts": {"stakes": stakes, "urgency": urgency, "boosts": boosts, "rule": rule},
            "due_at": None if due_at is None else iso(due_at), "due_source": due_source, "person": person,
            "company": company, "agent": agent, "progress": progress, "refs": refs or {}, "link": link,
            "actions": actions if actions is not None else [_act(iid, "dismiss", "Dismiss")], "new": False,
            "_at": at}


def _ago(now, t):
    s = max(0, int(now - t))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def _span(s):
    s = max(0, int(s))
    if s < 3600:
        return f"{max(1, s // 60)} min"
    return f"{s // 3600} h {s % 3600 // 60} min" if s % 3600 >= 60 else f"{s // 3600} h"


class _Clock:
    """why-line times (gm msg_c66596c5): relative inside his today ("12 min ago", "in 80 min", "waiting 2 h"); anything
    outside today carries a weekday, date and clock time in his zone with its label ("Tue 29 Dec 14:02 ZT"). The
    payload's own times (due_at, progress.at) stay UTC."""

    def __init__(self, now, tz="UTC", label=""):
        self.now, self.zone, self.label = now, _zone(tz), (label or "").strip()

    def today(self, t):
        return _dt.datetime.fromtimestamp(t, self.zone).date() == _dt.datetime.fromtimestamp(self.now, self.zone).date()

    def at(self, t):
        d = _dt.datetime.fromtimestamp(t, self.zone)
        return f"{d:%a %d %b %H:%M}" + (f" {self.label}" if self.label else "")

    def ago(self, t):
        """A past moment: "12 min ago", or its clock time before today."""
        return _ago(self.now, t) if self.today(t) else self.at(t)

    def since(self, t):
        """How long since a past moment: "25 min", or "since <clock time>" before today."""
        return _span(self.now - t) if self.today(t) else f"since {self.at(t)}"

    def until(self, t):
        """A future moment: "in 80 min", or "<clock time>" past today."""
        return f"in {_span(t - self.now)}" if self.today(t) else self.at(t)


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}
_DECIDE_HEAD = re.compile(r"^Decide by:\s*(?P<by>.*?)\s*(?:·|$)")
# "Wed 31 Dec 15:00 <label>" (postcall card, jev alarm) and "Wed Dec 31, 3:00 PM <label>" (promise push).
_DAY_MONTH = re.compile(r"(?P<d>\d{1,2})\s+(?P<m>[A-Za-z]{3})[a-z]*\.?,?\s+(?:(?P<y>\d{4})\s+)?"
                        r"(?P<h>\d{1,2}):(?P<mi>\d{2})\s*(?P<ap>[AaPp][Mm])?")
_MONTH_DAY = re.compile(r"(?P<m>[A-Za-z]{3})[a-z]*\.?\s+(?P<d>\d{1,2}),?\s+(?:(?P<y>\d{4}),?\s+)?"
                        r"(?P<h>\d{1,2}):(?P<mi>\d{2})\s*(?P<ap>[AaPp][Mm])?")


def decide_by(summary, now=None, tz="UTC"):
    """Epoch of a card's "Decide by:" (the summary's first line, the fleet's card shape), or None when the line is
    absent or its time is free text this cannot read. An ISO time with a zone, or a day, month and clock time read in
    his zone `tz` (the year that puts it nearest now)."""
    first = str(summary or "").split("\n", 1)[0]
    m = _DECIDE_HEAD.match(first)
    if not m:
        return None
    text = m.group("by").strip()
    iso_t = re.match(r"\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})", text)
    if iso_t:
        return epoch(iso_t.group(0))
    now = time.time() if now is None else now
    for rx in (_DAY_MONTH, _MONTH_DAY):
        g = rx.search(text)
        if not g or g.group("m").lower()[:3] not in _MONTHS:
            continue
        hour, minute = int(g.group("h")), int(g.group("mi"))
        ap = (g.group("ap") or "").lower()
        if ap:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if ap.startswith("p") else 0)   # a.m./p.m. clock, not a role check
        z = _zone(tz)
        years = [int(g.group("y"))] if g.group("y") else [_dt.datetime.fromtimestamp(now, z).year + k for k in (-1, 0, 1)]
        best = None
        for y in years:
            try:
                t = _dt.datetime(y, _MONTHS[g.group("m").lower()[:3]], int(g.group("d")), hour, minute, tzinfo=z).timestamp()
            except ValueError:
                continue
            if best is None or abs(t - now) < abs(best - now):
                best = t
        return best
    return None


def _evidence(row):
    ev = row.get("evidence")
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except ValueError:
            return {}
    return ev if isinstance(ev, dict) else {}


PROMISE_FEATURE = "post_call_promises"


def promise_card_folded(row):
    """v1.4: a post-call promise card whose obligation ids are known folds into those obligations and is never a card
    item. Step 1 excludes it when its evidence carries obligation ids.
    TODO(step 2): fold only ids the register knows (a card whose ids are not in it yet stays a card), emit each as an
    obligation item with refs.card_id = this card and "from your call with <person>" in its why, and close the card
    once every obligation it carries is done or dismissed."""
    if row.get("feature") != PROMISE_FEATURE:
        return False
    obls = _evidence(row).get("obligations")
    return isinstance(obls, list) and any(isinstance(o, str) and o.strip() for o in obls)


# -- the card rule (gm 12-31: the tray's own predicate, never attention_items._blocking) ----------------------------
#
# A pending card is its own tray item only when one of these holds (the rank order, best first):
#   stuck         an agent waiting on you: a permission prompt, a gate hold waiting in place, a human_task that blocks
#                 something, or a live terminal menu (origin menu_bridge, or a headless seat's held menu)
#   decide_by     its decide-by is within DECIDE_BY_WINDOW_S, or passed less than CARD_RECENT_S ago
#   told_you      its apr_ id (full, or the short apr_<8 hex>) is in a reply to him in the last CARD_RECENT_S, from
#                 any seat read: its own, or the chat seat (gm) relaying another seat's card
#   waiting_seat  younger than CARD_RECENT_S, and its seat is idle with its last turn naming it
# Only a stuck card's why says "<seat> is waiting on you"; every other card says "<seat> will do it once you answer".
# At most CARD_TRAY_MAX of them (ranked by rule, then newest, and served in that order); every other card is counted in
# ONE low item, "Cards waiting (N)" (type card_fold), off the badge and after every real item. A promise card folded
# into obligations (v1.4) is neither.
#
# The chat evidence (told_you, waiting_seat) lives in ONE in-process cache per seat (_card_chat), which a real tray read
# refreshes and the fingerprint peek only reads (review #1023 r1): the two always agree, so the fingerprint never flaps
# on a cache miss, a partial read or the hour the read's start rolls over, and a read that fails keeps the seat's last
# evidence. A real read reuses a seat's evidence younger than CARD_CHAT_FRESH_S and reads at most CARD_READS_PER_BUILD
# seats (the stalest first), so a tray read past the gateway's 30 s replies cache costs a few reads every few minutes,
# not one per seat each time.

CARD_TRAY_MAX = 5
CARD_RECENT_S = 24 * 3600
CARD_RULES = ("stuck", "decide_by", "told_you", "waiting_seat")   # best first
CARD_SEATS_MAX = 8            # seats whose chat the card rule may read (the chat seat, then newest card first)
CARD_READS_PER_BUILD = 4      # ...of them, at most this many per real tray read: the stalest first
CARD_CHAT_FRESH_S = 300       # a seat's evidence this fresh is reused by a real tray read, no read
CARD_CHAT_MAX = 256           # seats the evidence cache keeps (the oldest reads go first)
CARD_READ_RETRY_S = 60        # a seat whose read failed is not read again for this long (it never crowds out the rest)
CARD_INFLIGHT_MAX_S = 60      # a read marked in flight longer than this is taken as lost (reads have a 9 s budget)
# The read's start, rounded down to the hour: the reads of one build and of the next builds inside the gateway's 30 s
# replies cache share one key. What carries a seat's evidence from build to build is _card_chat, not that key.
CARD_READ_STEP_S = 3600
IDLE_STATES = ("idle", "waiting")
CARD_FOLD_ID = "card_fold:waiting"
APPROVALS_LIST = "/pending-approvals"   # the gateway's pending-card list (what the phone and watch draw)
_APR = re.compile(r"\bapr_([0-9a-f]{8})(?![0-9a-f])(_[0-9A-Za-z]+)?")
# {(data dir, seat root): {"at": epoch of the read, "told": {id: newest epoch he was told it}, "last": {ids}}}
_card_chat = {}
_card_chat_lock = threading.Lock()
# Under the same lock (review #1023 r2): {(data dir, seat): read stamp} of the reads in flight, so concurrent builds
# (web, phone and watch refetch on one tray event) never read the same stale seat twice, and {(data dir, seat): epoch}
# before which a seat whose read failed is not read again. A read stamp is (build epoch, sequence): the order reads
# started in, so an older read that finishes last never replaces a newer one's last turn.
_card_inflight = {}
_card_retry = {}
_card_seq = [0]


def chat_seat():
    """The seat that talks to him for the fleet (the gateway's VOICE_BRAIN_SESSION, "gm" by default): its replies name
    other seats' cards ("apr_1e922566 is waiting on you")."""
    return seat_root(os.environ.get("VOICE_BRAIN_SESSION") or "gm")


def card_short_id(cid):
    """apr_<first 8 hex> of a card id (how seats name a card in chat), or None for any other id."""
    m = _APR.match(str(cid or ""))
    return f"apr_{m.group(1)}" if m else None


def _mentions(rows):
    """{id: newest reply epoch} of the card ids some replies name: "apr_1e922566_48290072" is a full id, a bare
    "apr_1e922566" a short one (so a short id never matches a longer hex, and a full id only its own card)."""
    out = {}
    for r in rows:
        t = epoch(r.get("ts")) or 0
        for m in _APR.finditer(str(r.get("text") or "")):
            n = m.group(0) if m.group(2) else f"apr_{m.group(1)}"
            out[n] = max(out.get(n, t), t)
    return out


def _names(named, cid):
    """True when `named` (ids, as _mentions spells them) names the card `cid`, by its full or its short id."""
    return cid in named or card_short_id(cid) in named


def card_stuck(row, kind, ctx):
    """An agent is stopped on this card (the tray's own test; attention_items._blocking is left as it is)."""
    import attention_items as AI
    menu = AI._menu(row)
    if kind == "permission":
        gate = AI._gate_bridge(menu)
        return gate is None or AI._gate_hold_state(gate, ctx) == "waiting"
    if kind == "human_task":
        return bool(row.get("blocks_what")) and row.get("feature") != "commitment"
    if kind == "decision" and row.get("kind") == "menu" and AI._gate_bridge(menu) is None:
        bridge = (menu or {}).get("bridge")
        return row.get("origin") == "menu_bridge" or (isinstance(bridge, dict) and bridge.get("kind") == "headless")
    return False


def _seat_chat(replies_fn, seat, now):
    """One read of a seat's chat: {"told": {id: epoch} named in his turns' replies of the last CARD_RECENT_S, "last":
    {ids} named in its last turn}, or None when it could not be read. A partial answer is still evidence (the newest
    items are in it).
    The API answers at most the newest 50 replies (plus a few older turn-closing ones) of its newest 400 chat items, so
    a mention further back in a busy day is not in one read. _card_chat_note keeps what earlier reads saw for
    CARD_RECENT_S, so a mention read once stays found in this process after it scrolls out (a gateway restart forgets
    it). Paging a whole day per seat would cost more reads than this rule is worth."""
    start = (now - CARD_RECENT_S) // CARD_READ_STEP_S * CARD_READ_STEP_S
    got = _read_replies(replies_fn, seat, start)
    if got is None:
        return None
    rows = [r for r in got["replies"] if (epoch(r.get("ts")) or 0) > now - CARD_RECENT_S]
    # A reply to him: a turn his words opened or a card answer relayed (ANSWER_OPENERS); an older API says no opener.
    told = [r for r in rows if "opener" not in r or r.get("opener") in ANSWER_OPENERS["answer"]]
    turns = [r.get("turn") for r in rows if isinstance(r.get("turn"), int)]
    last = [r for r in rows if r.get("turn") == max(turns)] if turns else rows[-1:]
    return {"told": _mentions(told), "last": set(_mentions(last))}


def _chat_key(data_dir, seat):
    return (os.path.realpath(str(data_dir)) if data_dir else "", seat)


def _card_chat_note(data_dir, seat, got, now, stamp=None):
    """Fold one read into the seat's evidence: mentions merge (the newest time per id, none older than CARD_RECENT_S),
    the last turn is replaced, unless a read that started later (a greater `stamp`) already wrote it."""
    k = _chat_key(data_dir, seat)
    stamp = (now, 0) if stamp is None else stamp
    with _card_chat_lock:
        old = _card_chat.get(k) or {}
        told = {n: t for n, t in (old.get("told") or {}).items() if t > now - CARD_RECENT_S}
        for n, t in got["told"].items():
            told[n] = max(told.get(n, t), t)
        if old and old.get("stamp", (old["at"], 0)) > stamp:      # an older read finishing last: mentions only
            _card_chat[k] = dict(old, told=told)
            return
        _card_chat[k] = {"at": now, "stamp": stamp, "told": told, "last": frozenset(got["last"])}
        if len(_card_chat) > CARD_CHAT_MAX:
            for kk in sorted(_card_chat, key=lambda kk: _card_chat[kk]["at"])[:len(_card_chat) - CARD_CHAT_MAX]:
                del _card_chat[kk]


def _card_chats(data_dir, replies_fn, wanted, now, reads):
    """({seat: its evidence or None} for each wanted seat, {id: newest epoch} told to him by ANY seat this process read
    in the last CARD_RECENT_S), from _card_chat. A real tray read (`reads`) first reads, through its replies_fn, the
    CARD_READS_PER_BUILD stalest of the first CARD_SEATS_MAX wanted seats whose evidence is older than CARD_CHAT_FRESH_S
    (never read first), skipping a seat another build is reading now and one whose read failed less than
    CARD_READ_RETRY_S ago; a read that fails keeps the old evidence. The peek (`reads` False) only looks."""
    if reads and replies_fn is not None:
        first = wanted[:CARD_SEATS_MAX]
        keys = {s: _chat_key(data_dir, s) for s in first}
        with _card_chat_lock:               # pick and mark in flight in one step: a concurrent build picks others
            at = {s: (_card_chat.get(keys[s]) or {}).get("at") for s in first}
            busy = {s for s in first
                    if keys[s] in _card_inflight and now - _card_inflight[keys[s]][0] < CARD_INFLIGHT_MAX_S}
            stale = [s for s in first if (at[s] is None or now - at[s] >= CARD_CHAT_FRESH_S) and s not in busy
                     and _card_retry.get(keys[s], 0) <= now]
            stale.sort(key=lambda s: -1 if at[s] is None else at[s])    # stable: unread in wanted order, then oldest
            picked = {}
            for s in stale[:CARD_READS_PER_BUILD]:
                _card_seq[0] += 1
                picked[s] = _card_inflight[keys[s]] = (now, _card_seq[0])
        try:
            for s, stamp in picked.items():
                got = _seat_chat(replies_fn, s, now)
                if got is not None:
                    _card_chat_note(data_dir, s, got, now, stamp)
                    with _card_chat_lock:
                        _card_retry.pop(keys[s], None)
                else:
                    with _card_chat_lock:
                        _card_retry[keys[s]] = now + CARD_READ_RETRY_S
                        for k in [k for k, t in _card_retry.items() if t <= now]:
                            del _card_retry[k]
        finally:
            with _card_chat_lock:
                for s, stamp in picked.items():
                    if _card_inflight.get(keys[s]) == stamp:
                        del _card_inflight[keys[s]]
    root = _chat_key(data_dir, "")[0]
    with _card_chat_lock:
        mine = {k[1]: v for k, v in _card_chat.items() if k[0] == root}
    told = {}
    for ev in mine.values():
        for n, t in ev["told"].items():
            if t > now - CARD_RECENT_S:
                told[n] = max(told.get(n, t), t)
    return {s: mine.get(s) for s in wanted}, told


def _stuck_counts(c, due):
    """A stuck card's waiting counts in full only when something rides on it: a decide-by date, money or legal weight
    (risk_level high), or a person's job (card_job: the card belongs to a person brief). A device chore ("next time you
    wear the Quest ...") has none and is capped at STUCK_CHORE_URGENCY (ranking ticket, gm msg_9954f6af / msg_0a315fa6)."""
    if due is not None or str(c.get("risk_level") or "").lower() == "high":
        return True
    try:
        import card_job
        return card_job.row_job(c)[0] is not None
    except Exception:  # noqa: BLE001 -- unreadable evidence: no person behind it
        return False


def _decide_soon(due, now):
    return due is not None and due - now <= DECIDE_BY_WINDOW_S and now - due < CARD_RECENT_S


def _card_order(it):
    """The cap's rank (which admitted cards pass CARD_TRAY_MAX): rule (CARD_RULES), then newest, then id. A stuck device
    chore (_chore: capped at STUCK_CHORE_URGENCY) ranks after every rule, so five chores never push an overdue decide-by
    card into the fold (review r1). The served order is the score's alone (rank)."""
    if it.get("_chore"):                              # its next rule after "stuck" (told_you, ...), else after them all
        nxt = it.get("_chore_next")
        rule = CARD_RULES.index(nxt) if nxt in CARD_RULES else len(CARD_RULES)
    else:
        rule = CARD_RULES.index(it["_rule"])
    return (rule, -(it.get("_at") or 0), it["id"])


def _card_items(pending_cards, agents, now, scan, tz, gate_holds=None, hold_state_fn=None, ck=None, replies_fn=None,
                data_dir=None, card_reads=True):
    """Every pending card the tray may hold, as items: `_rule` is the best rule that admits it (CARD_RULES), None for one
    that only counts in the fold. Never a questionnaire, a lineage card, a snoozed one, nor a promise card folded into
    obligations (v1.4). The cap and the fold come later (_cap_cards), after acts and scope. `card_reads` False (the
    fingerprint peek, an act's id check): the chat evidence comes from _card_chat alone, never a read."""
    import attention_items as AI
    ck = ck or _Clock(now, tz)
    by_root = {}
    for a in agents or []:
        if isinstance(a, dict) and a.get("id"):
            by_root[a["id"]] = a.get("state")
            if a.get("tmux_session"):
                by_root.setdefault(a["tmux_session"], a.get("state"))
    ctx = AI.Ctx(person=OPERATOR, agent_states=dict(by_root), gate_holds=dict(gate_holds or {}),
                 hold_state_fn=hold_state_fn or (lambda _hid: None))
    rows = []
    for c in pending_cards:
        kind = AI.kind_of(c)
        if kind is None or kind == "questionnaire" or is_lineage(c.get("question")) or promise_card_folded(c):
            continue
        if (epoch(c.get("snoozed_until")) or 0) > now:
            continue
        due = decide_by(c.get("summary"), now, tz)
        rows.append((c, kind, epoch(c.get("created_at")), due, card_stuck(c, kind, ctx)))
    # The chats told_you / waiting_seat read: the seats of the cards no better rule admits, newest card first, behind
    # the chat seat (it relays other seats' cards to him) while it is a live seat. Only when such a card exists.
    want = {}
    for c, kind, created, due, stuck in rows:
        seat = seat_root(c.get("from_agent"))
        if seat and not stuck and not _decide_soon(due, now):
            want[seat] = max(want.get(seat, 0), created or 0)
    wanted = sorted(want, key=lambda s: -want[s])
    relay = chat_seat()
    if wanted and any(seat_root(k) == relay for k in by_root):
        wanted = [relay] + [s for s in wanted if s != relay]
    chats, told = _card_chats(data_dir, replies_fn, wanted, now, card_reads) if wanted else ({}, {})
    out = []
    for c, kind, created, due, stuck in rows:
        seat = seat_root(c.get("from_agent")) or None
        state = by_root.get(c.get("from_agent"), by_root.get(seat))
        chat = chats.get(seat)
        hits = []
        if stuck:
            hits.append("stuck")
        if _decide_soon(due, now):
            hits.append("decide_by")
        if _names(told, c["id"]):
            hits.append("told_you")
        if (chat and created is not None and now - created < CARD_RECENT_S and state in IDLE_STATES
                and _names(chat["last"], c["id"])):
            hits.append("waiting_seat")
        stakes = 35 + {"high": 10, "medium": 5}.get(str(c.get("risk_level") or "").lower(), 0)
        urgency, why, chore = 0, [], False
        waited = ck.since(created or now)
        if "stuck" in hits:
            urgency = 15 + min(20, int(max(0, now - (created or now)) // 360))   # a stuck agent climbs 1 point / 6 min
            if not _stuck_counts(c, due):
                chore = True                                  # a chore with no date, money or person (gm msg_0a315fa6)
                urgency = min(urgency, STUCK_CHORE_URGENCY)
            why.append(f"{seat or 'an agent'} is waiting on you · waiting {waited}")   # rule (ii) only (gm msg_6408161c)
        if "decide_by" in hits:
            left = due - now
            urgency = max(urgency, 45 if left <= 0 else int(round(40 * (1 - left / DECIDE_BY_WINDOW_S))) + 5)
            if left > 0:
                why.append(f"decide by · {ck.until(due)}")
            else:
                why.append(f"overdue {_span(-left)}" if ck.today(due) else f"overdue, due {ck.at(due)}")
        if "told_you" in hits:
            urgency = max(urgency, 20)
            why.append("in a reply to you")
        if "waiting_seat" in hits:
            urgency = max(urgency, 15)
            why.append(f"asked {ck.ago(created)}")
        if hits and "stuck" not in hits and seat:
            # Never imply an idle seat is stopped (gm msg_6408161c): only a stuck card says a seat waits on you.
            why.append(f"{seat} will do it once you answer")
        rule = hits[0] if hits else None
        iid = f"card:{c['id']}"
        it = _item("card", c["id"], title=_safe(_trim(c.get("question"), 100), scan) or "(hidden: looked like a secret)",
                   why=" · ".join(why), stakes=stakes, urgency=urgency, rule=rule, at=created,
                   due_at=due if "decide_by" in hits else None, agent=seat, refs={"card_id": c["id"]},
                   link={"kind": "card", "id": c["id"], "url": None},
                   actions=[_open("Answer", f"/approvals/{c['id']}"), _act(iid, "snooze", "Later", until="1h"),
                            _act(iid, "dismiss", "Dismiss")])
        it["_rule"] = rule
        it["_chore"] = chore
        it["_chore_next"] = next((h for h in hits if h != "stuck"), None) if chore else None   # review r2
        out.append(it)
    return out


def _cap_cards(items, scope=None):
    """The card cap (gm 12-31): the CARD_TRAY_MAX best admitted cards stay (_card_order), every other card goes into ONE
    card_fold item counting them. Other items (and a card item step 2 hands in) pass through."""
    cards = [it for it in items if it["type"] == "card" and "_rule" in it]
    if not cards:
        return items
    admitted = sorted((it for it in cards if it.get("_rule")), key=_card_order)
    keep = {it["id"] for it in admitted[:CARD_TRAY_MAX]}
    rest = [it for it in cards if it["id"] not in keep]
    out = [it for it in items if not (it["type"] == "card" and "_rule" in it) or it["id"] in keep]
    if rest:
        seats = {}
        for it in rest:
            seats[it.get("agent") or "other"] = seats.get(it.get("agent") or "other", 0) + 1
        top = sorted(seats.items(), key=lambda kv: (-kv[1], kv[0]))
        why = " · ".join(f"{s} {n}" for s, n in top[:3]) + (" · …" if len(top) > 3 else "")
        fold = _item("card_fold", "waiting", title=f"Cards waiting ({len(rest)})", why=why, stakes=0, urgency=0,
                     agent=scope, link={"kind": "url", "id": "approvals", "url": APPROVALS_LIST},
                     actions=[_open("See all", APPROVALS_LIST)])
        # card_fold {total} is the contract's field (v1.7: the clients read it); `more` mirrors it, as on person_more
        fold["card_fold"] = {"total": len(rest)}
        fold["more"] = {"total": len(rest)}
        fold["new"] = any(it.get("new") for it in rest)
        out.append(fold)
    return out


def _moved_items(data_dir, since, now, scan, ck=None):
    """The away section's dated events since the return opened: tasks finished and messages to you (cards are their
    own items by the card rule; a rotation is never work)."""
    ck = ck or _Clock(now)
    db = _p(data_dir, ("state", "tasks.db"))
    out = []
    for r in _rows(db, "SELECT id, title, assigned_to, completed_at FROM tasks WHERE status IN ('done','completed') "
                       "AND completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 50"):
        t = epoch(r.get("completed_at"))
        if t is None or t <= since or is_lineage(r.get("title")):
            continue
        who = seat_root(r.get("assigned_to")) or None
        iid = f"away:task:{r['id']}"
        out.append(_item("away", f"task:{r['id']}", section="away",
                         title=_safe("Done: " + _you(_trim(r.get("title"), 100)), scan) or "Done: (hidden: looked like a secret)",
                         why=f"finished work · {ck.ago(t)}", stakes=25, urgency=15, at=t, agent=who,
                         progress={"state": "ready", "line": "done", "at": iso(t)},
                         link={"kind": "url", "id": str(r["id"]), "url": f"/tasks/{r['id']}"},
                         actions=[_open("Open", f"/tasks/{r['id']}"), _act(iid, "dismiss", "Dismiss")]))
    for r in _rows(db, "SELECT id, from_agent, subject, created_at FROM messages WHERE to_agent='operator' "
                       "ORDER BY created_at DESC LIMIT 50"):
        t = epoch(r.get("created_at"))
        if t is None or t <= since or is_lineage(r.get("subject")):
            continue
        who = seat_root(r.get("from_agent")) or None
        iid = f"away:msg:{r['id']}"
        out.append(_item("away", f"msg:{r['id']}", section="away",
                         title=_safe(f"{who}: {_you(_trim(r.get('subject'), 100))}", scan) or f"{who}: (hidden: looked like a secret)",
                         why=f"message to you · {ck.ago(t)}", stakes=30, urgency=15, at=t, agent=who,
                         refs={"msg_id": str(r["id"])}, link={"kind": "chat", "id": who, "url": None},
                         actions=[_open("Open chat", f"/chat/{who}"), _act(iid, "dismiss", "Dismiss")]))
    return out


def _parked(data_dir, seat):
    """True while a memory ceiling parks the seat (parked_resume: state/parked/<root>.json, parking or parked)."""
    try:
        with open(os.path.join(_p(data_dir, PARKED_DIR), f"{seat}.json")) as f:
            return (json.load(f) or {}).get("state") in ("parking", "parked")
    except (OSError, ValueError, AttributeError):
        return False


def note_down(data_dir, agents, now=None, wait=True):
    """Record down episodes from one fleet sweep (the gateway calls it after each /agents refresh): a seat down_now
    lists, and not parked, opens an episode {seat, since}; a seat no longer down closes its open one (until). A retired,
    parked-in-registry or service seat never opens one (down_now). Kept DOWN_KEEP_S, at most DOWN_MAX. Returns the
    episodes. wait False (the gateway's sweep): when another writer holds the tray lock, skip this sweep (None) rather
    than hold up the fleet's liveness refresh; the next sweep records it."""
    now = time.time() if now is None else now
    down = {d["agent"] for d in down_now(data_dir, agents or []) if d.get("agent") and not _parked(data_dir, d["agent"])}
    try:
        lock = _TrayLock(data_dir, blocking=wait).__enter__()
    except BlockingIOError:
        return None
    try:
        eps = [e for e in (_tray_read(data_dir, DOWN).get("episodes") or []) if isinstance(e, dict) and e.get("seat")]
        open_ = {e["seat"]: e for e in eps if not e.get("until")}
        changed = False
        for seat, e in open_.items():
            if seat not in down:
                e["until"], changed = iso(now), True
        for seat in sorted(down - set(open_)):
            eps.append({"seat": seat, "since": iso(now), "until": None})
            changed = True
        keep = [e for e in eps if not e.get("until") or (epoch(e["until"]) or 0) > now - DOWN_KEEP_S][-DOWN_MAX:]
        if changed or len(keep) != len(eps):
            _tray_write(data_dir, DOWN, {"episodes": keep})
    finally:
        lock.__exit__(None, None, None)
    return keep


def _rotations(data_dir, seat):
    """Epochs this seat promoted a generation or retired one (orchestra-registry.db generations). _down_items excuses an
    episode as a swap only when one of these is within ROTATION_SLACK_S of the episode's START and the episode is no
    longer than ROTATION_MAX_S (ended, or still open and that young)."""
    rows = _rows(_p(data_dir, ("state", "orchestra-registry.db")),
                 "SELECT * FROM generations WHERE root = ?", (seat,))
    out = []
    for r in rows:
        for k in ("promoted_at", "retired_at"):
            t = epoch(r.get(k))
            if t is not None:
                out.append(t)
    return out


def _down_items(data_dir, since, now, agents, ret_id, ck):
    """Failures while he was away (gm msg_c66596c5): one "failed" item per down episode that touched the absence and
    was still down when he came back or stayed down longer than DOWN_MIN_S. Never a swap: a promotion or retire for
    the seat within ROTATION_SLACK_S of the episode's start, with the episode no longer than ROTATION_MAX_S (ended, or
    still open and younger: a swap in progress shows only once it passes that still down). Never a parked seat, or a
    seat down_now leaves out (service, retired, parked, unregistered). An episode he dismissed stays dismissed (its
    single id; a fold's dismissal is stored on each episode it held, record_act `expand`), so folds and singles are
    built from the rest only. DOWN_FOLD_AT or more seats fold into one item with the list inside."""
    still = {d["agent"] for d in down_now(data_dir, agents or [])}
    acts = _tray_read(data_dir, ACTS)
    got = []
    for e in _tray_read(data_dir, DOWN).get("episodes") or []:
        if not isinstance(e, dict) or not e.get("seat"):
            continue
        seat, start, end = e["seat"], epoch(e.get("since")), epoch(e.get("until"))
        if start is None or start > now or (end is not None and end <= since):
            continue                                       # never touched this absence
        live = end is None and seat in still
        if not live and (end is None or end - start <= DOWN_MIN_S):
            continue                                       # back up quickly, or an episode the sweep lost
        if _parked(data_dir, seat):
            continue
        # A swap or park explains an episode only when it came for this seat near the episode's START and the seat was
        # back up soon after: a failed swap (still down) or a crash that ended in a recovery promotion still shows.
        if (now if end is None else end) - start <= ROTATION_MAX_S and any(
                abs(t - start) <= ROTATION_SLACK_S for t in _rotations(data_dir, seat)):
            continue
        if _hidden(acts.get(f"away:down:{seat}@{int(start)}"), now):
            continue                                       # dismissed, alone or inside a fold: sticky per episode
        got.append((seat, start, end, live))
    if not got:
        return []
    if len(got) >= DOWN_FOLD_AT:
        seats = [g[0] for g in sorted(got, key=lambda g: g[1])]
        # Keyed by the episodes it holds: a seat that goes down later in the same return makes a new fold (shown again),
        # never one hidden by the dismissal of the fold before it.
        key = hashlib.sha256("|".join(sorted(f"{g[0]}@{int(g[1])}" for g in got)).encode()).hexdigest()[:12]
        src = f"down:{ret_id}:{key}"
        iid = f"away:{src}"
        it = _item("away", src, section="away", title=f"{len(seats)} agents went down",
                   why="failures while you were away · " + ", ".join(seats[:5]) + (" …" if len(seats) > 5 else ""),
                   stakes=35, urgency=25, at=max(g[1] for g in got), agent=None,
                   progress={"state": "failed", "line": f"{sum(1 for g in got if g[3])} still down", "at": iso(now)},
                   link=None, actions=[_act(iid, "dismiss", "Dismiss")])
        it["down"] = {"seats": [{"agent": g[0], "since": iso(g[1]), "until": None if g[2] is None else iso(g[2]),
                                 "still_down": g[3]} for g in sorted(got, key=lambda g: g[1])]}
        it["_episodes"] = [f"away:down:{g[0]}@{int(g[1])}" for g in got]   # an act on the fold acts on each episode
        return [it]
    out = []
    for seat, start, end, live in got:
        src = f"down:{seat}@{int(start)}"
        why = (f"failed · down {ck.since(start)}" if live
               else f"failed · was down {_span(end - start)}, back {ck.ago(end)}")
        out.append(_item("away", src, section="away", title=f"{seat} is down" if live else f"{seat} went down",
                         why=why, stakes=35, urgency=25 if live else 15, at=start, agent=seat,
                         progress={"state": "failed", "line": "down now" if live else "back up",
                                   "at": iso(now if end is None else end)},
                         link={"kind": "chat", "id": seat, "url": None},
                         actions=[_open("Open", f"/agents/{seat}"), _act(f"away:{src}", "dismiss", "Dismiss")]))
    return out


def _asks(data_dir, now):
    """{seat root: (epoch, kind)} of his newest ask per seat within ASK_LOOKBACK_S (a message he sent it, or his answer
    on one of its cards), the ASK_SEATS_MAX newest seats."""
    out = {}
    for target, at in last_person_message_at(data_dir).items():
        t, root = epoch(at), seat_root(target)
        if t is not None and now - t <= ASK_LOOKBACK_S and (root not in out or t > out[root][0]):
            out[root] = (t, "message")
    sql = ("SELECT from_agent, answered_at FROM approval_requests WHERE answered_at IS NOT NULL "
           "AND answered_by='operator' AND COALESCE(answer_surface,'') != 'agent_cli' "
           "AND COALESCE(status,'') != 'discarded' AND answered_at > ? ORDER BY answered_at DESC LIMIT 200")
    for r in _rows(_p(data_dir, ("state", "tasks.db")), sql, (iso(max(now - ASK_LOOKBACK_S - 1, 0)),)):
        t, root = epoch(r.get("answered_at")), seat_root(r.get("from_agent"))
        if t is not None and root and now - t <= ASK_LOOKBACK_S and (root not in out or t > out[root][0]):
            out[root] = (t, "answer")
    return dict(sorted(out.items(), key=lambda kv: -kv[1][0])[:ASK_SEATS_MAX])


def _ask_items(data_dir, agents, now, scan, replies_fn, since, ck=None, unknown=None):
    """The answers to his asks that landed since the return opened (`since`; None: not returning, no away items) and
    the seats still working on one (in_motion, one progress line each from the turn's latest reply)."""
    ck = ck or _Clock(now)
    rows = {a.get("id"): a for a in agents or [] if isinstance(a, dict)}
    out = []
    for seat, (ask_at, kind) in _asks(data_dir, now).items():
        got = _read_replies(replies_fn, seat, ask_at) if replies_fn is not None else None
        if got is None and since is not None and unknown is not None:
            unknown.append(seat)                     # its answer items cannot be known now (no read, no cache entry)
        replies = None if got is None else [r for r in got["replies"] if (epoch(r.get("ts")) or 0) > ask_at]
        turns = _answering_turns(replies, kind) if replies else None
        if replies is not None and turns is None:
            turns = [[r] for r in replies]              # an older API: every reply is its own turn
        closings = [t[-1] for t in (turns or []) if not is_ack(t[-1].get("text"))]
        if since is not None:
            for r in [c for c in closings if (epoch(c.get("ts")) or 0) > since][-REPLY_ITEMS_PER_SEAT:]:
                t = epoch(r.get("ts"))
                src = f"reply:{seat}@{int(t)}"
                out.append(_item("away", src, section="away",
                                 title=_you(_safe(one_line(r.get("text")), scan)) or "(hidden: looked like a secret)",
                                 why=f"answer to your ask · {ck.ago(t)}", stakes=40, urgency=20, boosts=15,
                                 at=t, agent=seat, progress={"state": "ready", "line": "answered", "at": iso(t)},
                                 link={"kind": "chat", "id": seat, "url": None},
                                 actions=[_open("Open chat", f"/chat/{seat}"), _act(f"away:{src}", "dismiss", "Dismiss")]))
        row = rows.get(seat) or {}
        if closings or row.get("state") not in WORKING_STATES:
            continue                                     # answered, or not working: nothing in motion for him
        last = (turns or [[None]])[-1][-1] if turns else None
        line = one_line(last.get("text")) if last else (str(row.get("activity") or "").strip() or "working on it")
        at = (epoch(last.get("ts")) if last else None) or ask_at
        src = f"{seat}@{int(ask_at)}"
        out.append(_item("in_motion", src, title=f"{seat} is working on your ask",
                         why=f"working on your ask · {ck.since(ask_at)}", stakes=20, urgency=10, boosts=10,
                         at=at, agent=seat,
                         progress={"state": "working", "line": _you(_safe(_trim(line, ONE_LINE), scan)) or "working on it",
                                   "at": iso(at)},
                         link={"kind": "chat", "id": seat, "url": None},
                         actions=[_open("Open chat", f"/chat/{seat}"), _act(f"in_motion:{src}", "dismiss", "Dismiss")]))
    return out


# -- person rows (contract v1.6, person briefs step 4; schema locked with intake-dev msg_424a0bab) --------------------
#
# The obligations reach the tray as ONE row per person: the top PERSON_ROWS people by stakes_score from intake-dev's
# accountability.briefs.ranked() (the gateway imports it lazily and hands it in; None, or a briefs that raises, is the
# v1.5 tray exactly). title = brief.headline, why = brief.why verbatim, job_count = counts.jobs (the brief's lists are
# capped at 5: never len(jobs)). A pending card that is one of the person's jobs (jobs[].card_id, plus card_ids when a
# brief carries that uncapped list) folds into the row: never a card item, never in "Cards waiting (N)".
# The id and the open path carry the key with its spaces as "-" (person keys are lowercase words of [a-z0-9]), so an
# id stays one URL-safe token; the brief routes accept any spelling of a key, that one included. `person_key` on the
# item is the canonical key.

PERSON_ROWS = 3
RANKED_CACHE_S = 15.0                         # one ranked() per data dir this often: a peek, an act's id check, a
_RANKED_CACHE = {}                            # person list and a real read share it, so they agree (review #1033 r1)
_RANKED_LOCK = threading.Lock()
_RANKED_GEN = [0]                             # bumped by every clear: a ranked() read before it never writes back


def ranked_cache_clear():
    """Forget the cached ranked() (a brief was just refreshed: POST /brief/<key>/seen)."""
    with _RANKED_LOCK:
        _RANKED_CACHE.clear()
        _RANKED_GEN[0] += 1


def person_slug(key):
    """A person_key as one URL-safe token: its words joined by "-" ("dana reyes" -> "dana-reyes")."""
    return "-".join(str(key or "").split())


def _brief_ranked(briefs, n=PERSON_ROWS, data_dir=None):
    """briefs.ranked(n): the top n briefs by stakes, or [] when there is no module or it fails (the v1.5 tray). Kept
    RANKED_CACHE_S per (data dir, module), so the register is opened once for every build in that window."""
    if briefs is None:
        return []
    key = (str(data_dir), id(briefs), n)
    t = time.monotonic()
    with _RANKED_LOCK:
        hit = _RANKED_CACHE.get(key)
        if hit is not None and t - hit[0] < RANKED_CACHE_S and hit[2] is briefs:
            return hit[1]
        gen = _RANKED_GEN[0]
    try:
        got = briefs.ranked(n)
        got = [b for b in (got or []) if isinstance(b, dict) and b.get("person_key")][:n]
    except Exception:  # noqa: BLE001 -- the register failing never fails the tray
        got = []
    with _RANKED_LOCK:
        if _RANKED_GEN[0] == gen:             # a clear (seen) during the call: serve it, do not cache old data
            _RANKED_CACHE[key] = (t, got, briefs)
    return got


def job_cards(brief):
    """The card ids a person row folds: each job's card_id, and the brief's card_ids when it carries that list (every
    live job's card, uncapped; the jobs list stops at 5)."""
    ids = [j.get("card_id") for j in (brief.get("jobs") or []) if isinstance(j, dict)]
    extra = brief.get("card_ids")
    if isinstance(extra, list):
        ids += extra
    return {c for c in ids if isinstance(c, str) and c}     # strings only: never an unhashable entry


def _job_count(brief):
    """counts.jobs (the brief's jobs list is capped at 5); len(jobs) only for a brief with no counts.jobs at all."""
    n = (brief.get("counts") or {}).get("jobs") if isinstance(brief.get("counts"), dict) else None
    if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
        return n
    return len(brief.get("jobs") or [])


def _third_party(brief):
    """The headline job's third_party ("someone Tamsin mentioned"), else None: the row shows that text instead of
    implying the promise is to this person."""
    top = next((j for j in brief.get("jobs") or [] if isinstance(j, dict) and j.get("state") != "parked"), None)
    tp = (top or {}).get("third_party")
    return tp if isinstance(tp, str) and tp else None


def _text(v):
    return v if isinstance(v, str) else None


def person_score(stakes_score):
    """intake's stakes_score (stakes x urgency, 0..PERSON_STAKES_MAX, plus briefs' multi-job and human-priority lifts)
    on the tray's 0..100 score scale. It is the row's whole score: the stakes key already folds the due date in and
    owns its ageing, so the tray adds no second urgency (ONE URGENCY OWNER, gm msg_e2eef78f). Linear, with the max
    weight at the ceiling: a card tops out at 90 (high risk 45 + overdue decide-by 45), so a person row above ~68
    (a client's revenue promise due now) outranks every card, and the lifts above the max saturate at 100."""
    if not isinstance(stakes_score, (int, float)) or isinstance(stakes_score, bool):
        return 0.0                            # the column is REAL NOT NULL: anything else is a broken brief, never first
    v = float(stakes_score)
    if not math.isfinite(v) or v <= 0:        # NaN / inf: broken, not the top of the tray; or nothing at stake
        return 0.0
    return min(100.0, v * 100.0 / PERSON_STAKES_MAX)


def _person_item(b, scan):
    """One brief as a person row, or None when it cannot be one. Every field is checked here: a malformed brief is
    dropped alone (its cards stay cards), never a failed tray (review #1033 r1)."""
    key = _text(b.get("person_key"))
    slug = person_slug(key)
    iid = f"person:{slug}"
    if not key or not _ITEM_ID.match(iid):
        return None
    name = _safe(_trim(_text(b.get("display_name")) or key, 100), scan) or key
    stakes = person_score(b.get("stakes_score"))
    at = b.get("refreshed_at")
    at = at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
    pid = _text(b.get("person_id")) or slug
    tp = _third_party(b)
    it = _item("person", slug, title=_safe(_trim(_text(b.get("headline")) or name, 100), scan) or name,
               why=_safe(_text(b.get("why")) or "", scan) or "", stakes=stakes, urgency=0, at=at,
               person={"id": pid, "name": name, "relationship": _text(b.get("relationship")) or "other"},
               link={"kind": "person", "id": pid, "url": None},
               actions=[_open("Open", f"/brief/{slug}"), _act(iid, "snooze", "Later", until="1h")])
    it["person_key"] = key
    it["job_count"] = _job_count(b)
    it["third_party"] = _safe(tp, scan) if tp else None
    it["_cards"] = job_cards(b)
    return it


def _person_items(briefs, scan, data_dir=None):
    out = []
    for b in _brief_ranked(briefs, data_dir=data_dir):
        try:
            it = _person_item(b, scan)
        except Exception:  # noqa: BLE001 -- one malformed brief is dropped alone, never a failed tray
            it = None
        if it is not None:
            out.append(it)
    return out


# -- ordering ---------------------------------------------------------------------------------------------------

def _hard(it):
    return (it.get("score_parts") or {}).get("rule") in HARD_RULES


def _fold_why(members, now, tz):
    z = _zone(tz)
    end_of_day = _dt.datetime.fromtimestamp(now, z).replace(hour=23, minute=59, second=59).timestamp()
    overdue = today = 0
    for m in members:
        d = epoch(m.get("due_at"))
        if d is None:
            continue
        if d < now:
            overdue += 1
        elif d <= end_of_day:
            today += 1
    bits = ([f"{overdue} overdue"] if overdue else []) + ([f"{today} due today"] if today else [])
    return " · ".join(bits) or f"{len(members)} more"


def _fold_people(ranked, now, tz):
    """v1.3: a person contributes at most PERSON_MAX items; the rest fold into ONE person_more item at the rank of
    their 3rd-best row. A hard-rule item stands on its own (never folded), though it counts toward the two."""
    seen, folds, out = {}, {}, []
    for it in ranked:
        pid = (it.get("person") or {}).get("id")
        if not pid or it["type"] in LOW_TYPES + ("person_more",):
            out.append(it)
            continue
        seen[pid] = seen.get(pid, 0) + 1
        if seen[pid] <= PERSON_MAX or _hard(it):
            out.append(it)
            continue
        if pid not in folds:
            folds[pid] = {"_members": [], "_person": it["person"]}
            out.append(folds[pid])
        folds[pid]["_members"].append(it)
    for i, it in enumerate(out):
        if "_members" not in it:
            continue
        members, person = it["_members"], it["_person"]
        pid = person["id"]
        name = person.get("name") or pid
        # At the rank (and in the section) of the person's 3rd-best row: a fold anchored in the away section stays there.
        fold = _item("person_more", pid, title=f"{name}: +{len(members)} more", why=_fold_why(members, now, tz),
                     section=members[0]["section"],
                     stakes=members[0]["score_parts"]["stakes"], urgency=members[0]["score_parts"]["urgency"],
                     boosts=members[0]["score_parts"]["boosts"],
                     person={k: person.get(k) for k in ("id", "name", "relationship")},
                     actions=[_open("Show all", f"/away/tray/person/{pid}"),
                              _act(f"person_more:{pid}", "snooze", "Later", until="1h")])
        fold["score"] = members[0]["score"]
        fold["more"] = {"total": len(members), "item_ids": [m["id"] for m in members]}
        fold["new"] = any(m.get("new") for m in members)
        out[i] = fold
    return out


def _space_types(items):
    """Max TYPE_RUN_MAX of one type in a row: the best item that would not make a longer run goes next (when every
    remaining item would, the best one goes anyway)."""
    out, pool = [], list(items)
    while pool:
        run = out[-TYPE_RUN_MAX:]
        pick = next((it for it in pool if not (len(run) == TYPE_RUN_MAX and all(r["type"] == it["type"] for r in run))),
                    pool[0])
        out.append(pick)
        pool.remove(pick)
    return out


def rank(items, now=None, tz="UTC"):
    """The served order: the away section on top (present only on a return), then the now section; each best score
    first (ties by id, so the order is stable), people folded past PERSON_MAX (v1.3), max TYPE_RUN_MAX of one type in
    a row inside each section, and the low items always last at the lowest score: the card fold (gm 12-31), then the
    backlog item (v1.2). Every item keeps the place its score won: the cap's rank (_card_order: stuck > decide_by >
    told_you > waiting_seat) only decides which cards pass the cap, never lifts a card above a better score (ranking
    ticket, gm msg_0a315fa6; this replaced the slot refill of review #1023 r1)."""
    now = time.time() if now is None else now
    backlog = [next(it for it in items if it["type"] == t) for t in LOW_TYPES if any(it["type"] == t for it in items)]
    rest = sorted((it for it in items if it["type"] not in LOW_TYPES), key=lambda it: (-it["score"], it["id"]))
    rest = _fold_people([it for it in rest if it["section"] == "away"] + [it for it in rest if it["section"] != "away"],
                        now, tz)
    out = _space_types([it for it in rest if it["section"] == "away"]) + \
        _space_types([it for it in rest if it["section"] != "away"])
    for b in backlog:
        b["score"], b["score_parts"] = 0, dict(b.get("score_parts") or {}, rule=None)   # never raised by a hard rule
    return out + backlog


def _public(it):
    return {k: v for k, v in it.items() if not k.startswith("_")}


def _candidates(data_dir, agents, pending_cards, *, scan, now, replies_fn, tz, tz_label, write, min_away, gate_holds,
                hold_state_fn, extra_items, unknown=None, card_reads=True, briefs=None):
    """(every item the sources give now, acts not applied, open return, last look). `card_reads` False: the card rule's
    chat evidence comes from its cache alone (_card_items). `briefs`: accountability.briefs for the person rows (v1.6),
    None for none."""
    ret, last = return_window(data_dir, now, min_away, write=write)
    since = epoch(ret["since"]) if ret else None
    ck = _Clock(now, tz, tz_label)
    items = []
    if since is not None:
        items += _moved_items(data_dir, since, now, scan, ck)
        items += _down_items(data_dir, since, now, agents, ret["id"], ck)
    items += _ask_items(data_dir, agents, now, scan, replies_fn, since, ck, unknown)
    items += _card_items(pending_cards, agents, now, scan, tz, gate_holds, hold_state_fn, ck, replies_fn, data_dir,
                         card_reads)
    items += list(extra_items or [])          # step 2: meeting / obligation / backlog items, same shape
    items += _person_items(briefs, scan, data_dir)   # v1.6: one row per person, the top PERSON_ROWS by stakes
    return items, ret, last


def _visible(data_dir, agents, pending_cards, *, scan, now, replies_fn, tz, write, min_away, gate_holds,
             hold_state_fn, extra_items, tz_label="", card_reads=True, briefs=None, fold_jobs=True):
    """(every item not hidden by an act, open return, last look, acts): the tray before scope and ranking.
    `fold_jobs` (Home, where the person rows show): a card that is one of a person row's jobs is never a card item
    (v1.6) while that row is served or snoozed, so a snoozed person row never lets its cards out one by one; a row
    hidden for good folds nothing."""
    items, ret, last = _candidates(data_dir, agents, pending_cards, scan=scan, now=now, replies_fn=replies_fn, tz=tz,
                                   tz_label=tz_label, write=write, min_away=min_away, gate_holds=gate_holds,
                                   hold_state_fn=hold_state_fn, extra_items=extra_items, card_reads=card_reads,
                                   briefs=briefs)
    since = epoch(ret["since"]) if ret else None
    acts = _tray_read(data_dir, ACTS)
    ref = since if since is not None else last   # "new": since the return opened, else since the last look
    folded = set()
    for it in items:
        # Only under a row the tray serves or has snoozed: a row hidden for good (an act stored before person rows
        # took snooze only, or any later path) never swallows its person's cards (review #1033 r1).
        act = acts.get(it["id"])
        if fold_jobs and it["type"] == "person" and not (isinstance(act, dict) and act.get("action") in HIDING_ACTIONS):
            folded |= it.get("_cards") or set()
    if folded:
        items = [it for it in items if not (it["type"] == "card" and (it.get("refs") or {}).get("card_id") in folded)]
    out = []
    for it in items:
        act = acts.get(it["id"])
        if _hidden(act, now):
            continue
        it["new"] = ref is None or (it.get("_at") is not None and it["_at"] > ref)
        if isinstance(act, dict) and act.get("action") == "accept_offer" and it.get("progress") is None:
            it["progress"] = {"state": "in_progress", "line": f"in progress · {it.get('agent') or 'an agent'}",
                              "at": act.get("at")}
        out.append(it)
    return out, ret, last, acts


def item_ids(data_dir, agents, pending_cards, *, scan, now=None, replies_fn=None, tz="UTC", min_away=None,
             gate_holds=None, hold_state_fn=None, extra_items=None, expand=None, briefs=None):
    """Every id an act may name now: each source item (hidden or not, so a snoozed one can still be dismissed), the
    person_more id of each person with items, and "away:reply:<seat>@*" for a seat whose replies are unknown now (no
    read, no cache entry: its answer items are not positively gone). `expand` (a dict) is filled with each down fold's
    episode ids, for record_act. Opens no return."""
    now = time.time() if now is None else now
    unknown = []
    items, _, _ = _candidates(data_dir, agents, pending_cards, scan=scan, now=now, replies_fn=replies_fn, tz=tz,
                              tz_label="", write=False, min_away=min_away, gate_holds=gate_holds,
                              hold_state_fn=hold_state_fn, extra_items=extra_items, unknown=unknown,
                              card_reads=False,       # every card's id is present whatever rule admits it
                              briefs=briefs)          # and each person row's (v1.6)
    ids = {it["id"] for it in items}
    ids |= {f"person_more:{(it.get('person') or {}).get('id')}" for it in items if (it.get("person") or {}).get("id")}
    ids |= {f"away:reply:{seat}@*" for seat in unknown}
    if expand is not None:
        expand.update({it["id"]: list(it["_episodes"]) for it in items if it.get("_episodes")})
    return ids


def _is_present(item_id, present):
    return item_id in present or any(p.endswith("@*") and item_id.startswith(p[:-1]) for p in present)


def tray(data_dir, agents, pending_cards, *, scan, now=None, agent=None, replies_fn=None, tz="UTC", write=True,
         min_away=None, gate_holds=None, hold_state_fn=None, extra_items=None, tz_label="", card_reads=True,
         briefs=None):
    """The tray object (contract v1): GET /away/tray and GET /away's `tray` key. `agent` (?agent=<seat>): that seat's
    items plus the urgent global ones (a hard rule); None is Home, fleet-wide. `write` False computes the same list
    without opening a return (the gateway's fingerprint peek). `replies_fn` is GET /away's chat reader. `card_reads`
    False (the peek): the card rule reads no chat and uses the evidence the last real reads left (_card_chats).
    `briefs` (accountability.briefs, or None): the person rows (v1.6) and the job cards they fold, Home only (a person
    row is no seat's item, so a chat scope keeps those cards as cards). None, or a briefs that fails: the v1.5 tray."""
    now = time.time() if now is None else now
    items, ret, last, acts = _visible(data_dir, agents, pending_cards, scan=scan, now=now, replies_fn=replies_fn, tz=tz,
                                      write=write, min_away=min_away, gate_holds=gate_holds,
                                      hold_state_fn=hold_state_fn, extra_items=extra_items, tz_label=tz_label,
                                      card_reads=card_reads, briefs=None if agent else briefs,   # rows are Home's
                                      fold_jobs=not agent)
    scope = seat_root(agent) if agent else None
    if scope is not None:
        items = [it for it in items if it.get("agent") == scope or _hard(it)]
    items = _cap_cards(items, scope)
    # A fold exists only after ranking, so its own acts (person_more "Later") apply here; its rows stay folded.
    ranked = [it for it in rank(items, now, tz) if it["type"] != "person_more" or not _hidden(acts.get(it["id"]), now)]
    others = [it for it in ranked if it["type"] not in LOW_TYPES]
    count = len(others) if others else len(ranked)     # the low items count only when they are all there is
    hint = "minimized" if count == 0 else ("large" if ret else "small")
    return {"version": TRAY_VERSION, "now": iso(now), "last_look": None if last is None else iso(last),
            "returning": ret is not None, "return": None if ret is None else {"id": ret["id"], "since": ret["since"]},
            "state_hint": hint, "count": count, "scope": {"agent": scope}, "items": [_public(it) for it in ranked]}


def person_items(data_dir, agents, pending_cards, person_id, *, scan, now=None, replies_fn=None, tz="UTC",
                 min_away=None, gate_holds=None, hold_state_fn=None, extra_items=None, tz_label="", briefs=None):
    """GET /away/tray/person/<id>: that person's full ranked list (folded or not), same Item shape; a read that
    opens no return."""
    now = time.time() if now is None else now
    items, _, _, _ = _visible(data_dir, agents, pending_cards, scan=scan, now=now, replies_fn=replies_fn, tz=tz,
                              write=False, min_away=min_away, gate_holds=gate_holds, hold_state_fn=hold_state_fn,
                              extra_items=extra_items, tz_label=tz_label, card_reads=False,   # cards name no person
                              briefs=briefs)
    mine = sorted((it for it in items if (it.get("person") or {}).get("id") == person_id and it["type"] not in LOW_TYPES),
                  key=lambda it: (-it["score"], it["id"]))
    return [_public(it) for it in mine]


def backlog_page(offset=0, limit=5, groups=None):
    """GET /away/tray/backlog: intake-dev's stale overdue obligations grouped by person, paged by person (v1.2).
    TODO(step 2): read the groups from intake-dev's register; step 1 serves the empty list."""
    groups = list(groups or [])
    return {"total": sum(int(g.get("total") or 0) for g in groups), "people": len(groups),
            "offset": offset, "limit": limit, "groups": groups[offset:offset + limit]}


def fingerprint(t):
    """What the status stream pushes when the fleet-wide tray changes (the gateway adds changed_at). `card_fold` is the
    "Cards waiting (N)" number (0 without the item): off the badge count while other items exist, but a change of it is
    a change of the tray, so clients refetch and the title never goes stale (review #1023 r1)."""
    items = t.get("items") or []
    fold = next((it for it in items if it.get("type") == "card_fold"), None)
    return {"version": TRAY_VERSION, "top_id": items[0]["id"] if items else None, "count": int(t.get("count") or 0),
            "card_fold": int(((fold or {}).get("card_fold") or {}).get("total") or 0)}   # the contract's field (v1.7)
