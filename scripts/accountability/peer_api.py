"""Register peer API: an external peer (friday; later grok-bot) reads and writes the obligations register.

Contracts: .workspace/proposals/register-peer-api-spec.md rev 2 (congruence DEC-1797701730669262, gm GO
msg_1e194bac) and peer-api-read-profiles.md rev 3 (DEC-1797705195435238). Pure functions, no transport: the
watch gateway calls each one with the token's principal and returns its (status, dict) as JSON. Every function
refuses a principal outside PEERS.

Read profiles. A principal in READ_PROFILE as "full" (friday: the owner answered "Everything" on the read-scope
card, read literally) also gets message text: evidence excerpts from intake, call-recording postcall rows and
its own rows; raw intake items; every pending card's summary. Each text is capped at EXCERPT_CAP, and one
response spends at most RESPONSE_BUDGET characters of text. Every other peer is "narrow": no message text
ever (items.text, evidence.excerpt, card summaries).
Never returned or logged in either profile: classification reasons, evidence source_ref, item thread/url/
meta/source_id, contact-shaped senders, text from any other evidence source, postcall text from a recording
that is not a call (or is unknown, or deny-listed), anything from Progress/Fin or journal stores. The ledger
carries no private marker: keeping private text out of the register is upstream's job (private_scope).

A commission dedupes against OPEN rows like an intake or postcall sighting: a match attaches its evidence and
files no card, unless nobody was ever offered that row or the owner declined it before, in which case his
explicit commission cards it now. Unlike a sighting, a finished match is never absorbed as a follow-up (an
explicit new ask is new work): the new row names it as `prior`. A new row is recorded
with no offer, so the intake cron's needing_card cannot card it, then its card is filed --from the
principal, then one conditional write marks it offered. A peer moves rows whose FIRST evidence is its own;
on a row someone else logged that its commission carded, it may only mark the row handed (closing it is the
owner's call). Contract: register-peer-api-spec.md revision 3.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from types import MappingProxyType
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
READ_FNS = ("open_obligations", "pending_cards", "ingest_summary", "check", "obligation", "item",
            "find", "pull")
COMMISSIONS_PER_DAY = 100
SET_STATUS_PER_DAY = 300
FINAL_STATUSES = ("done", "dropped")
AUDIT_TAIL_BYTES = 2_000_000
READ_PROFILE = MappingProxyType({"friday": "full"})
EXCERPT_CAP = 2000
RESPONSE_BUDGET = 60000
EXCERPTS_PER_ROW = 3
SERVED_CATEGORIES = ("pitch-inbound",)          # plus every call-* category
ITEM_FIELDS = ("id", "source", "ts")
DEFAULT_POCKET_DIR = "~/pocket-recordings"
DEFAULT_DENYLIST = "~/.orchestra/state/peer-api/recording-denylist.txt"
GIST_LIMIT = 200
DEFAULT_AUDIT_LOG = "~/.orchestra/logs/register-peer-api.log"
DEFAULT_INTAKE_STORE = "~/.orchestra/state/message-intake/intake-store.db"
APPROVAL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "approval.py")

_SEAT = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_OBL_ID = re.compile(r"^obl_[0-9a-f]{12}$")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONEISH = re.compile(r"\+?\d[\d\s().-]{5,}\d")
_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)|\b\d{1,2}[./]\d{1,2}[./]\d{4}\b")
_POCKET_REF = re.compile(r"^pocket:([0-9a-fA-F-]{36})")
_HEAD = re.compile(r"^Decide by:\s*(?P<by>.*?)\s*·\s*If no answer:\s*(?P<default>.*?)\s*(?:·|$)")

Result = Tuple[int, Dict[str, Any]]


# --------------------------------------------------------------------------- audit + limits

def _audit_path() -> str:
    return os.path.expanduser(os.environ.get("REGISTER_PEER_AUDIT_LOG") or DEFAULT_AUDIT_LOG)


def _audit(principal: str, fn: str, status: int, ids: Optional[List[str]] = None, card: bool = False,
           text: bool = False, mode: Optional[str] = None, span: Optional[Dict[str, Any]] = None,
           filters: Optional[List[str]] = None) -> None:
    """One line per call: who, which function, which rows, what status, whether message text went out.
    Never the text itself. filters are kinds only (person, topic), never the search words."""
    p = _audit_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    line = {"ts": int(time.time()), "principal": principal, "fn": fn, "ids": ids or [], "status": status,
            "profile": profile_of(principal)}
    if card:
        line["card"] = True
    if text:
        line["text"] = True
    if mode:
        line["mode"] = mode
    if span:
        line["span"] = span
    if filters:
        line["filters"] = filters
    with open(p, "a") as f:
        f.write(json.dumps(line) + "\n")


def _audit_count(principal: str, since: int, fns, card: bool = False) -> int:
    """Counts from the audit log's tail only (a day of lines is far under AUDIT_TAIL_BYTES)."""
    try:
        f = open(_audit_path(), "rb")
    except FileNotFoundError:
        return 0
    n = 0
    with f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - AUDIT_TAIL_BYTES))
        if size > AUDIT_TAIL_BYTES:
            f.readline()     # drop the partial first line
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


def _done(principal: str, fn: str, result: Result, ids: Optional[List[str]] = None, card: bool = False,
          text: bool = False, mode: Optional[str] = None, span: Optional[Dict[str, Any]] = None,
          filters: Optional[List[str]] = None) -> Result:
    _audit(principal, fn, result[0], ids, card, text, mode=mode, span=span, filters=filters)
    return result


def profile_of(principal: str) -> str:
    return READ_PROFILE.get(principal, "narrow")


# --------------------------------------------------------------------------- text release (full profile)

class _Budget:
    """Characters of message text one response may still carry."""

    def __init__(self) -> None:
        self.left = RESPONSE_BUDGET
        self.cut = False

    def take(self, text: str) -> Optional[Tuple[str, bool]]:
        """(text capped at EXCERPT_CAP, truncated) or None when the budget is spent."""
        capped = text[:EXCERPT_CAP]
        if len(capped) > self.left:
            self.cut = True
            return None
        self.left -= len(capped)
        return capped, len(text) > EXCERPT_CAP


def _budget_note(budget: _Budget) -> str:
    return "response text budget reached: later entries carry metadata only" if budget.cut else ""


def _recording_categories() -> Dict[str, List[Optional[str]]]:
    """Lowercased recording id -> the category of every folder carrying it. Every meta.json is re-read on every
    call (797 small files, ~30 ms), so a recategorise drops out on the next read even when a sync or copy kept
    the old mtime. An unreadable or malformed meta.json, or a non-string id or category, counts as no category."""
    root = os.path.expanduser(os.environ.get("POCKET_RECORDINGS_DIR") or DEFAULT_POCKET_DIR)
    out: Dict[str, List[Optional[str]]] = {}
    try:
        entries = list(os.scandir(root))
    except OSError:
        return {}
    for e in entries:
        try:
            with open(os.path.join(e.path, "meta.json")) as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or not isinstance(m.get("recording_id"), str) or not m["recording_id"].strip():
            continue
        cat = m.get("category")
        out.setdefault(m["recording_id"].strip().lower(), []).append(cat if isinstance(cat, str) else None)
    return out


def _denylist() -> set:
    p = os.path.expanduser(os.environ.get("PEER_API_DENYLIST") or DEFAULT_DENYLIST)
    try:
        return {l.strip().lower() for l in open(p) if l.strip() and not l.lstrip().startswith("#")}
    except OSError:
        return set()


def _served_category(c: Optional[str]) -> bool:
    return isinstance(c, str) and bool(c) and (c.startswith("call-") or c in SERVED_CATEGORIES)


def _recording_served(source_ref: str, category: Optional[str], cats: Dict[str, List[Optional[str]]],
                      deny: set) -> bool:
    """Fail closed, the stricter of two checks (gm ruling): the category postcall stamped on the sighting
    (evidence.source_category) AND the live meta.json category of every folder carrying the recording must both be
    call categories, so a recategorise takes effect at once. A missing stamp, an unknown recording, any non-call
    copy, or a deny-listed recording means withheld."""
    m = _POCKET_REF.match(source_ref or "")
    if not m or not _served_category(category):
        return False
    rid = m.group(1).lower()
    copies = cats.get(rid)
    return bool(copies) and rid not in deny and all(_served_category(c) for c in copies)


def _excerpt_source_allowed(source: str, principal: str) -> bool:
    return (source.startswith("intake:") or source == "postcall" or source.startswith("postcall:")
            or source == principal)


def _evidence_view(con: sqlite3.Connection, oid: str, principal: str, budget: _Budget, ctx: Dict[str, Any],
                   limit: Optional[int] = None) -> Tuple[List[Dict[str, Any]], int]:
    """Newest first. Never source_ref. Text only where the source and recording allow it."""
    rows = con.execute("SELECT source, source_ref, sender, label, ts, added_at, excerpt, source_category FROM evidence"
                       " WHERE obligation_id=? ORDER BY COALESCE(ts, added_at) DESC, id DESC", (oid,)).fetchall()
    out = []
    for r in rows[:limit] if limit else rows:
        e: Dict[str, Any] = {"source": r["source"], "ts": r["ts"] or r["added_at"]}
        sender = _sender_name(r["sender"])
        if sender:
            e["sender"] = sender
        allowed = _excerpt_source_allowed(r["source"], principal)
        if allowed and r["source"].startswith("postcall"):
            if "cats" not in ctx:
                ctx["cats"], ctx["deny"] = _recording_categories(), _denylist()
            if not _recording_served(r["source_ref"], r["source_category"], ctx["cats"], ctx["deny"]):
                e.update(excerpt_withheld=True, reason="recording category")
                out.append(e)            # no label: it carries the recording title
                continue
        if r["label"]:
            e["label"] = r["label"]
        if not allowed:
            e["excerpt_withheld"] = True
        elif r["excerpt"]:
            got = budget.take(r["excerpt"])
            if got is None:
                e["excerpt_withheld"] = True
                e["reason"] = "response budget"
            else:
                e["excerpt"] = got[0]
                if got[1]:
                    e["truncated"] = True
                ctx["text"] = True
        out.append(e)
    return out, len(rows)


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


def _first_ref(con: sqlite3.Connection, oid: str) -> Optional[str]:
    r = con.execute("SELECT source_ref FROM evidence WHERE obligation_id=? ORDER BY id LIMIT 1", (oid,)).fetchone()
    return r[0] if r else None


def _first_source(con: sqlite3.Connection, oid: str) -> Optional[str]:
    r = con.execute("SELECT source FROM evidence WHERE obligation_id=? ORDER BY id LIMIT 1", (oid,)).fetchone()
    return r[0] if r else None


# --------------------------------------------------------------------------- reads

def open_obligations(principal: str) -> Result:
    denied = _gate(principal, "open_obligations", read=True)
    if denied:
        return denied
    rows = ledger.open_obligations()
    full = profile_of(principal) == "full"
    budget, ctx = _Budget(), {}
    con = ledger.connect()
    try:
        out = []
        for r in rows:
            o = {k: r.get(k) for k in OBLIGATION_FIELDS}
            o["person"], o["what"] = _person(o["person"]), _redact(o["what"])
            o["source"] = _first_source(con, r["id"])
            out.append(o)
        if full:   # spend the text budget newest row first, whatever the list order
            for o in sorted(out, key=lambda o: o.get("updated_at") or 0, reverse=True):
                o["evidence"], o["evidence_count"] = _evidence_view(con, o["id"], principal, budget, ctx,
                                                                    limit=EXCERPTS_PER_ROW)
    finally:
        con.close()
    body: Dict[str, Any] = {"obligations": out}
    if full:
        body["note"] = _budget_note(budget)
    return _done(principal, "open_obligations", (200, body), [o["id"] for o in out][:50], text=bool(ctx.get("text")))


def obligation(principal: str, oid: str) -> Result:
    """One row. Full: with all its evidence (text where allowed, budgeted). Narrow: no evidence key at all."""
    denied = _gate(principal, "obligation", read=True)
    if denied:
        return denied
    if not isinstance(oid, str) or not oid or len(oid) > 64:
        return _done(principal, "obligation", (400, {"error": "id is required"}))
    row = ledger.get(oid)
    if row is None:
        return _done(principal, "obligation", (404, {"error": "no such obligation"}), [oid])
    o = {k: row.get(k) for k in OBLIGATION_FIELDS}
    o["person"], o["what"] = _person(o["person"]), _redact(o["what"])
    budget, ctx = _Budget(), {}
    con = ledger.connect()
    try:
        o["source"] = _first_source(con, oid)
        if profile_of(principal) == "full":
            o["evidence"], o["evidence_count"] = _evidence_view(con, oid, principal, budget, ctx)
    finally:
        con.close()
    body: Dict[str, Any] = {"obligation": o}
    if profile_of(principal) == "full":
        body["note"] = _budget_note(budget)
    return _done(principal, "obligation", (200, body), [oid], text=bool(ctx.get("text")))


class CardsUnavailable(Exception):
    pass


def _live_cards() -> List[Dict[str, Any]]:
    proc = subprocess.run([sys.executable, APPROVAL, "pending", "--json"], capture_output=True, text=True,
                          timeout=60, env=_child_env())
    try:
        cards = json.loads(proc.stdout or "")
    except ValueError:
        cards = None
    if proc.returncode != 0 or not isinstance(cards, list):
        raise CardsUnavailable(f"approval.py pending rc {proc.returncode}")
    return cards


def _decide_by_and_default(summary: str) -> Tuple[Optional[str], Optional[str]]:
    """Only the two short fields of the fleet's first line, capped like a commission's, cut at the first
    sentence end: a summary line that runs on into quoted text never comes along."""
    m = _HEAD.match((summary or "").splitlines()[0] if summary else "")
    if not m:
        return None, None
    by = _redact(m.group("by").split(". ")[0][:CAPS["decide_by"]])
    default = _redact(m.group("default").split(". ")[0][:CAPS["default"]])
    return by, default


def pending_cards(principal: str, cards_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None) -> Result:
    """Narrow: pending cards linked to a register row or authored by the caller, never the summary (only the
    decide-by and default from its first line). Full: every pending card, each with its summary (capped,
    budgeted newest first): Friday may answer any card by voice and must be able to read it back."""
    denied = _gate(principal, "pending_cards", read=True)
    if denied:
        return denied
    full = profile_of(principal) == "full"
    out, summaries = [], {}
    try:
        cards = (cards_reader or _live_cards)()
    except CardsUnavailable:
        return _done(principal, "pending_cards", (503, {"error": "the card store could not be read"}))
    for c in cards:
        if c.get("status", "pending") != "pending":
            continue
        row = ledger.by_card(c["id"]) if c.get("id") else None
        if not full and row is None and c.get("from_agent") != principal:
            continue
        card = {k: c.get(k) for k in CARD_FIELDS}
        card["question"] = _redact(card["question"])
        card["decide_by"], card["default"] = _decide_by_and_default(c.get("summary") or "")
        card["obligation_id"] = row["id"] if row else None
        out.append(card)
        summaries[c.get("id")] = c.get("summary") or ""
    body: Dict[str, Any] = {"cards": out}
    budget, sent = _Budget(), False
    if full:
        for card in sorted(out, key=lambda c: c.get("created_at") or "", reverse=True):
            got = budget.take(summaries.get(card["id"], ""))
            if got is None:
                continue
            card["summary"] = got[0]
            sent = sent or bool(got[0])
            if got[1]:
                card["truncated"] = True
        body["note"] = _budget_note(budget)
    return _done(principal, "pending_cards", (200, body), [c["id"] for c in out][:50], text=sent)


def _is_phone(m: "re.Match") -> bool:
    t = m.group(0)
    return sum(ch.isdigit() for ch in _DATE.sub("", t)) >= 7


def _has_contact(text: str) -> bool:
    return "@" in text or any(_is_phone(m) for m in _PHONEISH.finditer(text))


def _redact(text: Optional[str]) -> Optional[str]:
    """Phone numbers (7+ digits, not a YYYY-MM-DD date) and emails become [contact]."""
    if not text:
        return text
    text = _EMAIL.sub("[contact]", text)
    return _PHONEISH.sub(lambda m: "[contact]" if _is_phone(m) else m.group(0), text)


def _person(name: Optional[str]) -> Optional[str]:
    """A counterpart shown by name only: a phone- or email-shaped name becomes "a contact"."""
    return "a contact" if name and _has_contact(name) else name


def _sender_name(sender: Optional[str]) -> Optional[str]:
    s = (sender or "").strip()
    return None if not s or _has_contact(s) else s[:80]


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
    since = int(time.time()) - hours * 3600
    con = _intake(store_path)
    try:
        rows = con.execute(
            "SELECT i.id, i.source, i.sender, i.ts, i.summary, i.text,"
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
                          "gist": _redact(r["summary"]), "ts": r["ts"]})
        else:
            without += 1
    note = f"{without} more without a summary" if without else ""
    if len(gists) > GIST_LIMIT:
        note = (note + "; " if note else "") + f"newest {GIST_LIMIT} of {len(gists)} gists shown"
        gists = gists[:GIST_LIMIT]
    body = {"window_hours": hours, "counts": {"by_source": by_source, "by_class": by_class},
            "gists": gists, "without_summary": without, "note": note}
    sent = False
    if profile_of(principal) == "full":   # every item in the window, newest first, text capped + budgeted
        budget, items = _Budget(), []
        for r in rows:
            it = _item_view(r, full=True)
            got = budget.take(r["text"] or "")
            if got is not None:
                it["text"] = got[0]
                sent = sent or bool(got[0])
                if got[1]:
                    it["truncated"] = True
            items.append(it)
        body["items"] = items
        if budget.cut:
            body["note"] = (note + "; " if note else "") + _budget_note(budget)
    return _done(principal, "ingest_summary", (200, body), text=sent)


def _intake(store_path: Optional[str]) -> sqlite3.Connection:
    path = os.path.expanduser(store_path or os.environ.get("INTAKE_STORE_DB") or DEFAULT_INTAKE_STORE)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _item_view(r: Any, full: bool) -> Dict[str, Any]:
    """Allow-listed fields only: never thread, url, meta, source_id or the classification reason."""
    it = {k: r[k] for k in ITEM_FIELDS}
    it["klass"], it["gist"] = r["klass"], _redact(r["summary"])
    if full:
        sender = _sender_name(r["sender"])
        if sender:
            it["sender"] = sender
    return it


def item(principal: str, item_id: str, store_path: Optional[str] = None) -> Result:
    """One ingested message. Full: with its text (capped). Narrow: metadata and the gist, never text."""
    denied = _gate(principal, "item", read=True)
    if denied:
        return denied
    if not isinstance(item_id, str) or not item_id or len(item_id) > 200:
        return _done(principal, "item", (400, {"error": "id is required"}))
    con = _intake(store_path)
    try:
        r = con.execute("SELECT i.id, i.source, i.sender, i.ts, i.summary, i.text,"
                        " (SELECT c.klass FROM classification c WHERE c.item_id=i.id"
                        "  ORDER BY c.classified_at DESC LIMIT 1) AS klass"
                        " FROM items i WHERE i.id=?", (item_id,)).fetchone()
    finally:
        con.close()
    if r is None:
        return _done(principal, "item", (404, {"error": "no such item"}), [item_id[:64]])
    full = profile_of(principal) == "full"
    it = _item_view(r, full)
    if full and r["text"]:
        got = _Budget().take(r["text"])
        it["text"] = got[0]
        if got[1]:
            it["truncated"] = True
    return _done(principal, "item", (200, {"item": it}), [item_id[:64]], text=bool(full and r["text"]))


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
    proc = subprocess.run(argv + ["--", question], capture_output=True, text=True, timeout=60, env=_child_env())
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


def _offer_if(oid: str, offer: str, seat: str, cid: str, expect_status: str = "open",
              expect_card: Optional[str] = None) -> bool:
    """Mark the row offered ONLY if it is still in the state the card was filed for (by default open with
    no card). New rows are recorded with no offer, so the intake cron cannot see them; this guard covers any
    other filer racing us."""
    con = ledger.connect()
    try:
        with con:
            n = con.execute("UPDATE obligations SET offer=?, owning_agent=?, card_id=?, status='offered',"
                            " updated_at=? WHERE id=? AND status=? AND card_id IS ?",
                            (offer, seat, cid, int(time.time()), oid, expect_status, expect_card)).rowcount
        return n == 1
    finally:
        con.close()


def _log_replaced_card(oid: str, principal: str, old_card: str) -> None:
    con = ledger.connect()
    try:
        with con:
            con.execute("INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                        " VALUES (?,?,?,?,NULL,?)", (oid, principal, f"card:{old_card}", "recard", int(time.time())))
    finally:
        con.close()


def _needs_our_card(row: Dict[str, Any]) -> bool:
    """Open with no offer and no card (nobody was ever offered it), or declined (the owner's explicit
    commission now overrides his earlier no)."""
    return ((row.get("status") == "open" and not row.get("card_id") and not row.get("offer"))
            or row.get("status") == "declined")


def _card_step(principal: str, oid: str, body: Dict[str, Any], out: Dict[str, Any], now: int,
               card_filer: Optional[Callable[..., str]], source_ref: str, expect_status: str = "open",
               expect_card: Optional[str] = None,
               card_closer: Optional[Callable[[str, str, str], bool]] = None) -> Result:
    """File the row's card --from the peer, then mark it offered. Held (row open, no card) on the daily cap
    or a filing failure; a retry of the same ref re-runs this step, and the same op_key makes approval.py
    hand back the card it already filed."""
    # A held open row retries on the same ref; a declined row is re-carded only by a NEW ref (item 5).
    retry = "resend with a new ref to retry" if expect_status == "declined" else "resend the same ref to retry"
    if _audit_count(principal, now - 86400, ("commission",), card=True) >= CARDS_PER_DAY:
        out["note"] = f"card held: daily cap; {retry}"
        return _done(principal, "commission", (201, out), [oid])
    seat = body["owner_seat"]
    what, person = body["what"].strip(), body["person"].strip()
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
        out["note"] = f"card held: filing failed, the row is recorded; {retry}"
        return _done(principal, "commission", (201, out), [oid])
    try:
        linked = _offer_if(oid, offer, seat, cid, expect_status, expect_card)
    except Exception:
        linked = False
    out["card_id"] = cid
    if not linked and (ledger.get(oid) or {}).get("card_id") == cid:
        # A same-ref resend inside approval.py got the same card (op_key dedupe) and linked it first: it is ours.
        return _done(principal, "commission", (201, out), [oid, cid], card=True)
    if not linked:   # someone else carded it meanwhile: take ours back off the owner's surface
        out["note"] = "card filed but the row changed meanwhile; our card was withdrawn"
        try:
            out["card_closed"] = bool((card_closer or _close_card_live)(cid, principal,
                                                                         "superseded: the row was carded meanwhile"))
        except Exception:
            out["card_closed"] = False
        return _done(principal, "commission", (409, out), [oid, cid], card=True)
    if expect_card:   # a declined row re-carded: keep the replaced card findable in the attach log
        _log_replaced_card(oid, principal, expect_card)
    return _done(principal, "commission", (201, out), [oid, cid], card=True)


def commission(principal: str, body: Dict[str, Any], card_filer: Optional[Callable[..., str]] = None,
               card_closer: Optional[Callable[[str, str, str], bool]] = None) -> Result:
    """File a commission Shaw gave the peer. Returns {"id", "attached", "card_id"} (+ "prior", "note")."""
    denied = _gate(principal, "commission")
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    err = _commission_error(body)
    if err:
        return _done(principal, "commission", (400, {"error": err}))
    now = int(time.time())
    if _audit_count(principal, now - 86400, ("commission",)) >= COMMISSIONS_PER_DAY:
        return _done(principal, "commission", (429, {"error": f"over {COMMISSIONS_PER_DAY} commissions per day"}))
    person, what, direction = body["person"].strip(), body["what"].strip(), body["direction"]
    source_ref = f"{principal}:{body['ref'].strip()}"
    con = ledger.connect()
    try:
        seen = con.execute("SELECT obligation_id FROM evidence WHERE source_ref=?", (source_ref,)).fetchone()
        # Attach only to an OPEN row: with no ts, find_match's _can_absorb accepts matchable statuses only,
        # so a better-scoring finished row can never push the commission past an open one.
        m = None if seen else ledger.find_match(con, person, what, direction, ts=None)
        prior = None if seen or m else _prior(con, person, what, direction)
        first = _first_ref(con, seen[0]) if seen else None
    finally:
        con.close()
    if seen:   # the same ref again: a no-op, except that a held row of ours retries its card
        row = ledger.get(seen[0]) or {}
        out = {"id": seen[0], "attached": first != source_ref, "card_id": row.get("card_id")}
        held = row.get("status") == "open" and not row.get("card_id") and not row.get("offer")
        if held:   # only a HELD card retries; a declined row is re-carded only by a NEW ref (the attach path)
            return _card_step(principal, seen[0], body, out, now, card_filer, source_ref,
                              expect_status=row["status"], expect_card=row.get("card_id"), card_closer=card_closer)
        return _done(principal, "commission", (200, out), [seen[0]])
    common = dict(person=person, what=what, direction=direction, source=principal, source_ref=source_ref,
                  ts=now, label=f"commissioned via {principal}", kind=body["kind"], by_when=body.get("by_when"))
    res = ledger.record(match_id=m["row"]["id"], similar=False, **common) if m \
        else ledger.record(similar=False, **common)
    if not res["new_evidence"]:   # the same ref landed between our check and record(): a no-op
        row = ledger.get(res["id"]) or {}
        return _done(principal, "commission", (200, {"id": res["id"], "attached": False,
                                                     "card_id": row.get("card_id")}), [res["id"]])
    oid = res["id"]
    if res["attached"]:
        row = ledger.get(oid) or {}
        if not _needs_our_card(row):   # someone is already on it, or its card is out
            return _done(principal, "commission", (200, {"id": oid, "attached": True, "card_id": None}), [oid])
        # Nobody was ever offered this row, or the owner said no earlier: his explicit commission cards it now.
        out = {"id": oid, "attached": True, "card_id": None}
        return _card_step(principal, oid, body, out, now, card_filer, source_ref,
                          expect_status=row["status"], expect_card=row.get("card_id"), card_closer=card_closer)
    out: Dict[str, Any] = {"id": oid, "attached": False, "card_id": None}
    if prior:
        out["prior"] = prior
    return _card_step(principal, oid, body, out, now, card_filer, source_ref, card_closer=card_closer)


def _card_author_live(card_id: str) -> Optional[str]:
    proc = subprocess.run([sys.executable, APPROVAL, "get", card_id], capture_output=True, text=True,
                          timeout=60, env=_child_env())
    try:
        d = json.loads(proc.stdout or "")
    except ValueError:
        return None
    d = d.get("row", d) if isinstance(d, dict) else {}
    return d.get("from_agent")


def _close_card_live(card_id: str, principal: str, reason: str) -> bool:
    """The author takes its own pending card off the owner's surface: close-menu for a menu row, retire
    otherwise."""
    for verb in ("close-menu", "retire"):
        proc = subprocess.run([sys.executable, APPROVAL, verb, "--id", card_id, "--from", principal,
                               "--reason", reason], capture_output=True, text=True, timeout=60, env=_child_env())
        if proc.returncode == 0:
            return True
    return False


def set_status(principal: str, body: Dict[str, Any], card_author: Optional[Callable[[str], Optional[str]]] = None,
               card_closer: Optional[Callable[[str, str, str], bool]] = None) -> Result:
    """Move a row the peer filed (its FIRST evidence is the peer's): handed, done or dropped. On a row someone
    else logged that the peer's commission carded (its evidence on the row AND it authored the current card),
    only handed. An attach alone never grants anything. The note is accepted and stored nowhere a read
    returns."""
    denied = _gate(principal, "set_status")
    if denied:
        return denied
    if _audit_count(principal, int(time.time()) - 86400, ("set_status",)) >= SET_STATUS_PER_DAY:
        return _done(principal, "set_status", (429, {"error": f"over {SET_STATUS_PER_DAY} status calls per day"}))
    body = body if isinstance(body, dict) else {}
    oid, status = body.get("id"), body.get("status")
    if not isinstance(oid, str) or not _OBL_ID.match(oid):   # checked before the id can reach the audit log
        return _done(principal, "set_status", (400, {"error": "id must be an obligation id"}))
    if status not in PEER_STATUSES:
        return _done(principal, "set_status", (400, {"error": "status must be handed, done or dropped"}), [oid])
    bad = _capped(body, ("note",))
    if bad:
        return _done(principal, "set_status", (400, {"error": bad}), [oid])
    row = ledger.get(oid)
    if row is None:
        return _done(principal, "set_status", (404, {"error": "no such obligation"}), [oid])
    con = ledger.connect()
    try:
        first = _first_source(con, oid)
        own_evidence = con.execute("SELECT 1 FROM evidence WHERE obligation_id=? AND source=? LIMIT 1",
                                   (oid, principal)).fetchone() is not None
    finally:
        con.close()
    # Ours = we filed the row, or our commission carded it (an uncarded or declined row). The second needs BOTH
    # our own evidence on the row and the card's author being us: an author field alone could be forged by an
    # off-pane caller of approval.py.
    mine_card = bool(row.get("card_id")) and (
        first == principal
        or (own_evidence and (card_author or _card_author_live)(row["card_id"]) == principal))
    if first != principal and not mine_card:
        return _done(principal, "set_status", (403, {"error": "only rows you filed"}), [oid])
    if first != principal and status != "handed":   # a row intake/postcall logged is the owner's to close
        return _done(principal, "set_status", (403, {"error": "only handed on a row you did not file"}), [oid])
    if row["status"] in FINAL_STATUSES:
        return _done(principal, "set_status", (409, {"error": f"the row is already {row['status']}"}), [oid])
    PEER_STATUSES[status](oid)
    out: Dict[str, Any] = {"id": oid, "status": status}
    if status in FINAL_STATUSES and mine_card and row["status"] in ("offered", "declined"):
        try:
            out["card_closed"] = bool((card_closer or _close_card_live)(row["card_id"], principal,
                                                                        f"marked {status} by {principal}"))
        except Exception:
            out["card_closed"] = False
    return _done(principal, "set_status", (200, out), [oid])
