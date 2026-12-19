"""Register peer API: an external peer (friday; later grok-bot) reads and writes the obligations register.

Contract: .workspace/proposals/register-peer-api-spec.md rev 2 (congruence DEC-1797701730669262, gm GO
msg_1e194bac). Pure functions, no transport: the watch gateway calls each one with the token's principal
and returns its (status, dict) as JSON. Every function refuses a principal outside PEERS.

Never returned or logged: items.text, evidence.excerpt, card summaries, email bodies, classification
reasons, counterpart phone numbers or emails, anything from Progress/Fin or journal stores. Reads return
allow-listed fields only, never a whole row.

A commission dedupes exactly like an intake or postcall sighting: an open match attaches its evidence and
files no card; a finished match is not absorbed (the new row names it as `prior`). A new row is recorded
with no offer, so the intake cron's needing_card cannot card it, then its card is filed --from the
principal, then one write marks it offered. A peer moves only rows whose FIRST evidence is its own.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from accountability import ledger

PEERS = frozenset({"friday"})
READS_PER_HOUR = 120
CARDS_PER_DAY = 25
CAPS = {"person": 80, "what": 300, "default": 200, "decide_by": 60, "note": 300, "cost": 200,
        "ref": 120, "owner_seat": 64}
COMMISSION_REQUIRED = ("person", "what", "direction", "kind", "owner_seat", "decide_by", "default", "ref")
PEER_STATUSES = {"handed": ledger.mark_handed, "done": ledger.mark_done, "dropped": ledger.mark_dropped}
OBLIGATION_FIELDS = ("id", "person", "what", "direction", "kind", "by_when", "status", "owning_agent",
                     "card_id", "result_card_id", "updated_at")
CARD_FIELDS = ("id", "from_agent", "question", "created_at")
READ_FNS = ("open_obligations", "pending_cards", "ingest_summary", "check")
GIST_LIMIT = 200
DEFAULT_AUDIT_LOG = "~/.orchestra/logs/register-peer-api.log"
DEFAULT_INTAKE_STORE = "~/.orchestra/state/message-intake/intake-store.db"
APPROVAL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "approval.py")

_SEAT = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_CONTACT = re.compile(r"@|^\+?[\d\s().-]{6,}$")
_HEAD = re.compile(r"^Decide by:\s*(?P<by>.*?)\s*·\s*If no answer:\s*(?P<default>.*?)\s*(?:·|$)")

Result = Tuple[int, Dict[str, Any]]


# --------------------------------------------------------------------------- audit + limits

def _audit_path() -> str:
    return os.path.expanduser(os.environ.get("REGISTER_PEER_AUDIT_LOG") or DEFAULT_AUDIT_LOG)


def _audit(principal: str, fn: str, status: int, ids: Optional[List[str]] = None, card: bool = False) -> None:
    """One line per call: who, which function, which rows, what status. Never payload text."""
    p = _audit_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    line = {"ts": int(time.time()), "principal": principal, "fn": fn, "ids": ids or [], "status": status}
    if card:
        line["card"] = True
    with open(p, "a") as f:
        f.write(json.dumps(line) + "\n")


def _audit_count(principal: str, since: int, fns, card: bool = False) -> int:
    try:
        f = open(_audit_path())
    except FileNotFoundError:
        return 0
    n = 0
    with f:
        for raw in f:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if (e.get("ts", 0) >= since and e.get("principal") == principal and e.get("fn") in fns
                    and e.get("status") != 429 and (not card or e.get("card"))):
                n += 1
    return n


def _gate(principal: str, fn: str, read: bool = False) -> Optional[Result]:
    """403 for anyone outside PEERS; 429 past the hourly read budget."""
    if principal not in PEERS:
        _audit(str(principal)[:64], fn, 403)
        return 403, {"error": "forbidden"}
    if read and _audit_count(principal, int(time.time()) - 3600, READ_FNS) >= READS_PER_HOUR:
        _audit(principal, fn, 429)
        return 429, {"error": f"over {READS_PER_HOUR} reads per hour"}
    return None


def _done(principal: str, fn: str, result: Result, ids: Optional[List[str]] = None, card: bool = False) -> Result:
    _audit(principal, fn, result[0], ids, card)
    return result


def _prior(con: sqlite3.Connection, person: str, what: str, direction: str) -> Optional[Dict[str, Any]]:
    """The closest FINISHED row for the same person and side, whatever its age: shown, never absorbed."""
    pk = ledger.person_key(person)
    marks = ",".join("?" * len(ledger.FINISHED_STATUSES))
    best, best_score = None, 0.0
    for r in con.execute(f"SELECT id, person_key, what, direction, status FROM obligations WHERE status IN ({marks})",
                         ledger.FINISHED_STATUSES):
        if not ledger._same_person(pk, r["person_key"]) or not ledger._same_side(direction, r["direction"]):
            continue
        s = ledger.similarity(what, r["what"])
        if s >= ledger.MATCH_RATIO and s > best_score:
            best, best_score = {"id": r["id"], "status": r["status"]}, s
    return best


def _first_source(con: sqlite3.Connection, oid: str) -> Optional[str]:
    r = con.execute("SELECT source FROM evidence WHERE obligation_id=? ORDER BY id LIMIT 1", (oid,)).fetchone()
    return r[0] if r else None


# --------------------------------------------------------------------------- reads

def open_obligations(principal: str) -> Result:
    denied = _gate(principal, "open_obligations", read=True)
    if denied:
        return denied
    rows = ledger.open_obligations()
    con = ledger.connect()
    try:
        out = []
        for r in rows:
            o = {k: r.get(k) for k in OBLIGATION_FIELDS}
            o["source"] = _first_source(con, r["id"])
            out.append(o)
    finally:
        con.close()
    return _done(principal, "open_obligations", (200, {"obligations": out}), [o["id"] for o in out][:50])


def _live_cards() -> List[Dict[str, Any]]:
    proc = subprocess.run([sys.executable, APPROVAL, "pending", "--json"], capture_output=True, text=True,
                          timeout=60, env=_child_env())
    return json.loads(proc.stdout or "[]")


def _decide_by_and_default(summary: str) -> Tuple[Optional[str], Optional[str]]:
    m = _HEAD.match((summary or "").splitlines()[0] if summary else "")
    return (m.group("by"), m.group("default")) if m else (None, None)


def pending_cards(principal: str, cards_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None) -> Result:
    """Pending cards linked to a register row, or authored by the caller. Never the summary body:
    only the decide-by and default parsed from its first line."""
    denied = _gate(principal, "pending_cards", read=True)
    if denied:
        return denied
    out = []
    for c in (cards_reader or _live_cards)():
        if c.get("status", "pending") != "pending":
            continue
        row = ledger.by_card(c["id"]) if c.get("id") else None
        if row is None and c.get("from_agent") != principal:
            continue
        card = {k: c.get(k) for k in CARD_FIELDS}
        card["decide_by"], card["default"] = _decide_by_and_default(c.get("summary") or "")
        card["obligation_id"] = row["id"] if row else None
        out.append(card)
    return _done(principal, "pending_cards", (200, {"cards": out}), [c["id"] for c in out][:50])


def _sender_name(sender: Optional[str]) -> Optional[str]:
    s = (sender or "").strip()
    return None if not s or _CONTACT.search(s) else s[:80]


def ingest_summary(principal: str, hours: int = 24, store_path: Optional[str] = None) -> Result:
    """Counts by source and class over the window, plus the stored one-line gists. An item with no gist is
    only counted, and the response says how many."""
    denied = _gate(principal, "ingest_summary", read=True)
    if denied:
        return denied
    try:
        hours = max(1, min(int(hours), 24 * 7))
    except (TypeError, ValueError):
        return _done(principal, "ingest_summary", (400, {"error": "hours must be a number"}))
    path = os.path.expanduser(store_path or os.environ.get("INTAKE_STORE_DB") or DEFAULT_INTAKE_STORE)
    since = int(time.time()) - hours * 3600
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT i.source, i.sender, i.ts, i.summary,"
            " (SELECT c.klass FROM classification c WHERE c.item_id=i.id"
            "  ORDER BY c.classified_at DESC LIMIT 1) AS klass"
            " FROM items i WHERE i.ts >= ? ORDER BY i.ts DESC", (since,)).fetchall()
    finally:
        con.close()
    by_source: Dict[str, int] = {}
    by_class: Dict[str, int] = {}
    gists, without = [], 0
    for r in rows:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
        k = r["klass"] or "unclassified"
        by_class[k] = by_class.get(k, 0) + 1
        if r["summary"]:
            gists.append({"source": r["source"], "sender_name": _sender_name(r["sender"]), "klass": r["klass"],
                          "gist": r["summary"], "ts": r["ts"]})
        else:
            without += 1
    note = f"{without} more without a summary" if without else ""
    if len(gists) > GIST_LIMIT:
        note = (note + "; " if note else "") + f"newest {GIST_LIMIT} of {len(gists)} gists shown"
        gists = gists[:GIST_LIMIT]
    body = {"window_hours": hours, "counts": {"by_source": by_source, "by_class": by_class},
            "gists": gists, "without_summary": without, "note": note}
    return _done(principal, "ingest_summary", (200, body))


def _capped(body: Dict[str, Any], fields) -> Optional[str]:
    for f in fields:
        v = body.get(f)
        if v is not None and not isinstance(v, str):
            return f"{f} must be text"
        if v is not None and len(v) > CAPS[f]:
            return f"{f} is longer than {CAPS[f]} characters"
    return None


def check(principal: str, person: str = "", what: str = "", direction: str = "promised") -> Result:
    """Already logged? The same key intake and postcall use: ledger.find_match."""
    denied = _gate(principal, "check", read=True)
    if denied:
        return denied
    bad = _capped({"person": person, "what": what}, ("person", "what"))
    if bad or not person or not what or direction not in ("promised", "asked"):
        return _done(principal, "check", (400, {"error": bad or "person, what and direction (promised|asked) are required"}))
    con = ledger.connect()
    try:
        m = ledger.find_match(con, person, what, direction, ts=int(time.time()))
    finally:
        con.close()
    if not m:
        return _done(principal, "check", (200, {"match": None}))
    hit = {"id": m["row"]["id"], "status": m["row"]["status"], "score": round(m["score"], 3)}
    return _done(principal, "check", (200, {"match": hit}), [hit["id"]])


# --------------------------------------------------------------------------- writes

def _child_env() -> Dict[str, str]:
    """No TMUX_PANE: the authorship guard fails open only off-pane, and a gateway worker is no pane."""
    return {k: v for k, v in os.environ.items() if k != "TMUX_PANE"}


def file_card_live(*, from_agent: str, question: str, summary: str, options: Optional[List[str]] = None,
                   op_key: Optional[str] = None) -> str:
    argv = [sys.executable, APPROVAL, "request", "--from", from_agent, "--worker-kind", "node",
            "--options", json.dumps(options or ["Yes, go ahead", "No"]), "--risk", "low",
            "--reversibility", "easy", "--feature", "obligations", "--summary", summary]
    if op_key:
        argv += ["--op-key", op_key]
    proc = subprocess.run(argv + [question], capture_output=True, text=True, timeout=60, env=_child_env())
    for line in reversed((proc.stdout or "").splitlines()):
        if line.strip().startswith("apr_"):
            return line.strip()
    raise RuntimeError(f"no apr id from approval.py (rc {proc.returncode})")


def _commission_error(body: Dict[str, Any]) -> Optional[str]:
    missing = [f for f in COMMISSION_REQUIRED if not (isinstance(body.get(f), str) and body[f].strip())]
    if missing:
        return "missing: " + ", ".join(missing)
    bad = _capped(body, ("person", "what", "default", "decide_by", "ref", "owner_seat", "cost"))
    if bad:
        return bad
    if body["direction"] not in ("promised", "asked"):
        return "direction must be promised or asked"
    if body["kind"] not in ("work", "personal"):
        return "kind must be work or personal"
    if not _SEAT.match(body["owner_seat"]):
        return "owner_seat must be a seat id"
    if body.get("by_when") is not None:
        try:
            ledger._require_due_date(body["by_when"])
        except ValueError:
            return "by_when must be YYYY-MM-DD"
    return None


def commission(principal: str, body: Dict[str, Any], card_filer: Optional[Callable[..., str]] = None) -> Result:
    """File a commission Shaw gave the peer. Returns {"id", "attached", "card_id"} (+ "prior", "note")."""
    denied = _gate(principal, "commission")
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    err = _commission_error(body)
    if err:
        return _done(principal, "commission", (400, {"error": err}))
    person, what, direction = body["person"].strip(), body["what"].strip(), body["direction"]
    source_ref = f"{principal}:{body['ref'].strip()}"
    now = int(time.time())
    con = ledger.connect()
    try:
        seen = con.execute("SELECT obligation_id FROM evidence WHERE source_ref=?", (source_ref,)).fetchone()
        m = None if seen else ledger.find_match(con, person, what, direction, ts=now)
        prior = None if seen or (m and m["row"]["status"] in ledger.MATCHABLE_STATUSES) \
            else _prior(con, person, what, direction)
    finally:
        con.close()
    if seen:   # the same ref again is a no-op
        row = ledger.get(seen[0]) or {}
        return _done(principal, "commission", (200, {"id": seen[0], "attached": False,
                                                     "card_id": row.get("card_id")}), [seen[0]])
    common = dict(person=person, what=what, direction=direction, source=principal, source_ref=source_ref,
                  ts=now, label=f"commissioned via {principal}", kind=body["kind"], by_when=body.get("by_when"))
    if m and m["row"]["status"] in ledger.MATCHABLE_STATUSES:
        res = ledger.record(match_id=m["row"]["id"], similar=False, **common)   # attach: no offer, no card
        return _done(principal, "commission", (200, {"id": res["id"], "attached": True, "card_id": None}), [res["id"]])
    res = ledger.record(similar=False, **common)
    oid = res["id"]
    out: Dict[str, Any] = {"id": oid, "attached": False, "card_id": None}
    if prior:
        out["prior"] = prior
    if _audit_count(principal, now - 86400, ("commission",), card=True) >= CARDS_PER_DAY:
        out["note"] = "card held: daily cap"
        return _done(principal, "commission", (201, out), [oid])
    seat = body["owner_seat"]
    offer = f"want {seat} to {what}?"
    question = f"{person}: {offer}"
    cost = (body.get("cost") or "").strip() or "the work waits"
    summary = (f"Decide by: {body['decide_by'].strip()} · If no answer: {body['default'].strip()} · "
               f"Cost of waiting: {cost}\n\nYou gave this to {principal}. Yes hands it to {seat}.")
    try:
        cid = (card_filer or file_card_live)(from_agent=principal, question=question, summary=summary,
                                             op_key=f"peer:{source_ref}")
    except Exception:
        cid = None
    if not cid:
        out["note"] = "card held: filing failed, the row is recorded and open"
        return _done(principal, "commission", (201, out), [oid])
    ledger._set(oid, offer=offer, owning_agent=seat, card_id=cid, status="offered")
    out["card_id"] = cid
    return _done(principal, "commission", (201, out), [oid, cid], card=True)


def set_status(principal: str, body: Dict[str, Any]) -> Result:
    """Move a row the peer filed (its FIRST evidence is the peer's). An attach never grants this.
    The note is accepted for the caller's record and stored nowhere a read returns."""
    denied = _gate(principal, "set_status")
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    oid, status = body.get("id"), body.get("status")
    if not isinstance(oid, str) or not oid:
        return _done(principal, "set_status", (400, {"error": "id is required"}))
    if status not in PEER_STATUSES:
        return _done(principal, "set_status", (400, {"error": "status must be handed, done or dropped"}), [oid])
    bad = _capped(body, ("note",))
    if bad:
        return _done(principal, "set_status", (400, {"error": bad}), [oid])
    if ledger.get(oid) is None:
        return _done(principal, "set_status", (404, {"error": "no such obligation"}), [oid])
    con = ledger.connect()
    try:
        first = _first_source(con, oid)
    finally:
        con.close()
    if first != principal:
        return _done(principal, "set_status", (403, {"error": "only rows you filed"}), [oid])
    PEER_STATUSES[status](oid)
    return _done(principal, "set_status", (200, {"id": oid, "status": status}), [oid])
