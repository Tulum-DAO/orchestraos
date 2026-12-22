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

Phase 1b (decide, obligation_action, card; DECIDERS only): see the section at the end of this module.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Optional, Tuple

from accountability import ledger

PEERS = frozenset({"friday"})
READS_PER_HOUR = 120
CARDS_PER_DAY = 25
CARD_FNS = ("commission", "card")   # one daily card budget: commission cards and decision cards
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
DEFAULT_STATE_DIR = "~/.orchestra/state/peer-api"
DEFAULT_REGISTRY_DB = "~/.orchestra/state/orchestra-registry.db"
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
           filters: Optional[List[str]] = None, extra: Optional[Dict[str, Any]] = None) -> None:
    """One line per call: who, which function, which rows, what status, whether message text went out.
    Never the text itself. filters are kinds only (person, topic), never the search words. extra carries a
    voice route's hashes and references (never a quote, never a card summary)."""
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
    if extra:
        line.update({k: v for k, v in extra.items() if k not in line})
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
          filters: Optional[List[str]] = None, extra: Optional[Dict[str, Any]] = None) -> Result:
    _audit(principal, fn, result[0], ids, card, text, mode=mode, span=span, filters=filters, extra=extra)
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
        if full:   # friday reads a card back before deciding it: its kind and option labels, nothing more
            card["kind"], card["options"] = c.get("kind"), _card_labels(c)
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
    if _audit_count(principal, now - 86400, CARD_FNS, card=True) >= CARDS_PER_DAY:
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
        linked = ledger.mark_offered_if(oid, cid, offer=offer, owning_agent=seat, expect_status=expect_status,
                                        expect_card=expect_card)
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


# --------------------------------------------------------------------------- phase 1b: decide, rows, cards
#
# Contract: phase-1b contract revision 3 (16 items; congruence with friday-bridge-claude-review and grok-gm).
# friday relays the owner's spoken decision: it answers any card he asked it to (decide), moves any register row
# he decided by voice (obligation_action), and puts a decision to him on a card (card). Only DECIDERS may call
# these. The quote itself is stored only by the core (--quote on the answer row); this module logs its hash.
# Order of checks on all three routes (item 16): 403 unknown principal -> 403 not a decider -> rate counters ->
# 400 input -> (a durable ref replay) -> 422 quote/said_at -> 404 -> 409 -> 403 card class -> 503 core not
# ready -> the core call. Every card check runs on the card as re-read now, never on what friday cached.

DECIDERS = frozenset({"friday"})
DECIDES_PER_HOUR = 20
DECIDES_PER_DAY = 60
OBLIGATION_ACTIONS_PER_DAY = 50
QUOTE_CAP = 500
SAID_AT_MAX_AGE_S = 600
SAID_AT_SKEW_S = 60
VOICE_SURFACE = "friday_voice"
CARD_REQUIRED = ("question", "decide_by", "default", "cost_of_waiting", "ref")
CARD_CAPS = {"question": 200, "decide_by": 60, "default": 200, "cost_of_waiting": 200, "ref": 64}
OPTION_CAP = 60
DEFAULT_OPTIONS = ("Yes, go ahead", "No")      # file_card_live's default: a Yes/No menu (plus the write-in)
# approval.py request's own write-in test (a label it treats as free text gets no appended write-in), plus "...".
FREE_TEXT_CLASSES = ("type something", "write-in", "write in", "custom answer", "other")
DECISIONS = ("approve", "deny", "hold")
OBLIGATION_ACTIONS = ("done", "dropped", "reassign", "set_by_when")
REASSIGN_STATUSES = ("open", "offered", "declined")   # finished work is never re-pointed; handed is gm's or a tap
# Seats that are not working seats: never a reassign target (intake-dev, register owner). Plus every "gm-" root.
INFRA_SEATS = frozenset({"gm", "lineage-daemon", "identity-store", "card-hygiene", "bg-beat", "approval-loop",
                         "orchestraos-builder", "intake-dev", "postcall-dev", "friday", "friday-bridge",
                         "questionnaire-loop"})
RESULT_CARD_NOTE = "the result card is still on your phone"
VOICE_KINDS = ("approval", "menu")             # every other card kind is refused (fail closed)
REF_CAP = 64
UTTERANCE_CAP = 128
DECIDE_KEYS = ("card_id", "option_n", "option_label", "answer", "text", "shaw_quote", "said_at", "utterance_id")
OBLIGATION_KEYS = ("id", "action", "value", "shaw_quote", "said_at", "utterance_id")
CARD_REFS = "card-refs.json"
DECIDE_REFS = "decide-refs.json"

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CARD_ID = re.compile(r"^[a-z]{2,8}_[0-9A-Za-z_-]{1,64}$")
_SENDS = re.compile(r"\b(send|sends|sending|reply)\b", re.I)


class StateUnreadable(Exception):
    pass


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _norm(text: str) -> str:
    """The one-quote key and the free-text check: NFKC, no format characters (zero-width and the like), no
    punctuation, case and whitespace folded. A quote with a zero-width space or a comma more is the same quote."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(" " if unicodedata.category(ch).startswith("P") else ch
                for ch in t if unicodedata.category(ch) != "Cf")
    return " ".join(t.casefold().split())


def _state_path(name: str) -> str:
    return os.path.join(os.path.expanduser(os.environ.get("REGISTER_PEER_STATE_DIR") or DEFAULT_STATE_DIR), name)


@contextlib.contextmanager
def _locked(name: str):
    """One writer at a time per state file (the gateway may serve two calls at once)."""
    p = _state_path(name + ".lock")
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _load(name: str) -> Dict[str, Any]:
    """A state file that exists but cannot be read means a used ref or quote cannot be ruled out: refuse."""
    try:
        with open(_state_path(name)) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise StateUnreadable(name) from e
    if not isinstance(d, dict):
        raise StateUnreadable(name)
    return d


def _save(name: str, data: Dict[str, Any]) -> None:
    p = _state_path(name)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _json_field(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _menu_options(row: Dict[str, Any]) -> Optional[List[Any]]:
    m = _json_field(row.get("menu"))
    opts = m.get("options") if isinstance(m, dict) else None
    return opts if isinstance(opts, list) else None


def _card_labels(row: Dict[str, Any]) -> Optional[List[str]]:
    """A card's option labels as stored: the menu's when it has one, else the flat options column."""
    mo = _menu_options(row)
    if mo is not None:
        return [str(o.get("label", "")) if isinstance(o, dict) else str(o) for o in mo]
    flat = _json_field(row.get("options"))
    return [str(x) for x in flat] if isinstance(flat, list) else None


def _looks_free_text(label: str) -> bool:
    low = label.strip().rstrip(".").lower()
    return (any(low.startswith(c) for c in FREE_TEXT_CLASSES) or "write-in" in low or "write in" in low
            or label.strip().endswith("...") or "\u2026" in label)


def _parse_iso(v: Any) -> Optional[float]:
    """Epoch seconds for an ISO-8601 time WITH a zone; None for anything else (a naive time is ambiguous)."""
    if not isinstance(v, str) or not v.strip() or len(v) > 64:
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None or d.utcoffset() is None:
        return None
    return d.timestamp()


def _decider(principal: str, fn: str) -> Optional[Result]:
    if principal not in DECIDERS:
        return _done(principal, fn, (403, {"error": "only a decider may call this"}))
    return None


def _rate(principal: str, fn: str) -> Optional[Result]:
    now = int(time.time())
    if fn == "card":
        caps = [(86400, CARDS_PER_DAY, CARD_FNS, True, "cards per day")]
    elif fn == "decide":
        caps = [(3600, DECIDES_PER_HOUR, ("decide",), False, "decisions per hour"),
                (86400, DECIDES_PER_DAY, ("decide",), False, "decisions per day")]
    else:
        caps = [(86400, OBLIGATION_ACTIONS_PER_DAY, ("obligation_action",), False, "row actions per day")]
    for window, cap, fns, card_only, what in caps:
        if _audit_count(principal, now - window, fns, card=card_only) >= cap:
            return _done(principal, fn, (429, {"error": f"over {cap} {what}"}))
    return None


def _id_error(body: Dict[str, Any]) -> Optional[str]:
    """ref (friday's idempotency key) and utterance_id (its transcript reference): required, one line, capped."""
    for f, cap in (("ref", REF_CAP), ("utterance_id", UTTERANCE_CAP)):
        v = body.get(f)
        if not isinstance(v, str) or not v.strip():
            return f"missing: {f}"
        if len(v) > cap:
            return f"{f} is longer than {cap} characters"
        if _CONTROL.search(v):
            return f"{f} may not hold line breaks or control characters"
    return None


def _quote_error(body: Dict[str, Any]) -> Optional[str]:
    """422: the owner's words and when he said them (items 5 and 12)."""
    q = body.get("shaw_quote")
    if not isinstance(q, str) or not q.strip() or len(q) > QUOTE_CAP or _CONTROL.search(q):
        return f"shaw_quote is required: 1..{QUOTE_CAP} characters of Shaw's own words, on one line"
    t = _parse_iso(body.get("said_at"))
    if t is None:
        return "said_at must be an ISO-8601 time with a zone"
    now = time.time()
    if t > now + SAID_AT_SKEW_S:
        return "said_at is in the future"
    if t < now - SAID_AT_MAX_AGE_S:
        return "said_at is more than 10 minutes old: read it back to Shaw again"
    text = body.get("text")
    if isinstance(text, str) and _norm(text) not in _norm(q):
        return "a free-text answer must be Shaw's own words, inside shaw_quote"
    return None


def _voice_extra(principal: str, route: str, target: Optional[str], choice: str,
                 body: Dict[str, Any]) -> Dict[str, Any]:
    """What a voice route logs (item 10): hashes and references, never the quote and never a card's text."""
    q, said = body.get("shaw_quote"), body.get("said_at")
    extra: Dict[str, Any] = {"route": route, "choice": choice, "relayed_by": principal,
                             "utterance_id": body.get("utterance_id")}
    if isinstance(said, str) and _parse_iso(said) is not None:
        extra["said_at"] = said
    if isinstance(q, str) and q:
        extra["quote_sha256"] = _sha(q)
        extra["verify_sha256"] = _sha(f"{target}|{choice}|{said}|{q}")
    return extra


def _ref_hit(state: Dict[str, Any], principal: str, ref: str, route: str, target: str, req: str) -> Optional[Result]:
    """Item 13: the same ref, target and request -> the first result, no second call; the same ref on another
    target or with another request -> 409, never the first answer reported as this one."""
    e = (state.get("refs") or {}).get(f"{principal}:{ref}")
    if not e:
        return None
    if e.get("route") != route or e.get("target") != target or e.get("req") != req:
        return 409, {"error": "this ref was used for a different request; nothing was done"}
    return int(e["status"]), dict(e["body"])


def _core_quote_form(quote: str) -> str:
    """The quote as the core stores it (#974 approval_schema.voice_line): ONE line, whitespace runs as one space, a
    double quote as a single one. QUOTE_CAP is far under the core's 2000 cut, so no "…" here."""
    return " ".join(quote.split()).replace('"', "'")


def _quote_used(state: Dict[str, Any], quote: str) -> bool:
    """One spoken quote decides ONE thing, across decide and obligation_action (a replay returned earlier)."""
    return _sha(_norm(quote)) in (state.get("quotes") or {})


def _remember(state: Dict[str, Any], principal: str, body: Dict[str, Any], route: str, target: str, req: str,
              result: Optional[Result]) -> bool:
    """Binds the quote to this target (and the ref to its result when there is one) and writes the file. False
    when the write failed: the act already happened, so the caller reports it (state_saved false), never a 500."""
    key = f"{principal}:{body['ref']}"
    state.setdefault("quotes", {})[_sha(_norm(body["shaw_quote"]))] = {"route": route, "target": target,
                                                                         "ref": key, "at": int(time.time())}
    if route == "decide":
        state.setdefault("answered", {})[target] = key
    if result is not None:
        state.setdefault("refs", {})[key] = {"route": route, "target": target, "req": req, "status": result[0],
                                             "body": result[1], "at": int(time.time())}
    try:
        _save(DECIDE_REFS, state)
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- live seams (approval.py and the fleet registry)

def _get_card_live(card_id: str) -> Optional[Dict[str, Any]]:
    """`approval.py get <id>` (positional). None = not found; CardsUnavailable = the store could not be read."""
    proc = subprocess.run([sys.executable, APPROVAL, "get", card_id], capture_output=True, text=True,
                          timeout=60, env=_child_env())
    try:
        d = json.loads(proc.stdout or "")
    except ValueError:
        raise CardsUnavailable(f"approval.py get rc {proc.returncode}") from None
    if isinstance(d, dict) and d.get("error") == "not found":
        return None
    if proc.returncode != 0 or not isinstance(d, dict):
        raise CardsUnavailable(f"approval.py get rc {proc.returncode}")
    return d


def _answer_live(card_id: str, *, answer: str, option_n: Optional[str] = None, answer_text: Optional[str] = None,
                 surface: str, answered_by: str, quote: str) -> bool:
    """The core's one answer path. Free text rides as --flag=value so a leading '-' is never read as a flag."""
    argv = [sys.executable, APPROVAL, "answer", "--id", card_id, "--answer", answer, "--surface", surface,
            "--answered-by", answered_by, f"--quote={quote}"]
    if option_n is not None:
        argv += ["--option-n", str(option_n)]
    if answer_text is not None:
        argv.append(f"--answer-text={answer_text}")
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=_child_env())
    return proc.returncode == 0


def _core_ready_live() -> bool:
    """Item 11: the core takes --quote and knows the friday_voice surface, or nothing is answered."""
    try:
        proc = subprocess.run([sys.executable, APPROVAL, "answer", "--help"], capture_output=True, text=True,
                              timeout=60, env=_child_env())
    except Exception:
        return False
    h = proc.stdout or ""
    return proc.returncode == 0 and "--quote" in h and VOICE_SURFACE in h


def _seat_in_fleet_live(seat: str) -> bool:
    """Read-only: the seat is a lineage root in the fleet registry."""
    p = os.path.expanduser(os.environ.get("ORCHESTRA_REGISTRY_DB") or DEFAULT_REGISTRY_DB)
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        return con.execute("SELECT 1 FROM canonical WHERE root=?", (seat,)).fetchone() is not None
    finally:
        con.close()


# ---------------------------------------------------------------- card()

def _card_error(body: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
    missing = [f for f in CARD_REQUIRED if not (isinstance(body.get(f), str) and body[f].strip())]
    if missing:
        return "missing: " + ", ".join(missing), []
    for f in CARD_REQUIRED:
        v = body[f]
        if len(v) > CARD_CAPS[f]:
            return f"{f} is longer than {CARD_CAPS[f]} characters", []
        if _CONTROL.search(v):
            return f"{f} may not hold line breaks or control characters", []
        if f != "ref" and "·" in v:
            return f"{f} may not hold '·' (it separates the card's first line)", []
    opts = body.get("options")
    if opts is None:
        sent = list(DEFAULT_OPTIONS)
    else:
        if not isinstance(opts, list):
            return "options must be a JSON list of labels, never text", []
        if not 2 <= len(opts) <= 6:
            return "options must hold 2 to 6 labels", []
        sent = []
        for o in opts:
            if not isinstance(o, str) or not o.strip():
                return "each option must be non-empty text", []
            if len(o) > OPTION_CAP:
                return f"each option must be at most {OPTION_CAP} characters", []
            if _CONTROL.search(o):
                return "an option may not hold line breaks or control characters", []
            if _looks_free_text(o):
                return "an option may not look like a write-in: the card gets one write-in of its own", []
            sent.append(o.strip())
        if len({o.casefold() for o in sent}) != len(sent):
            return "options must be distinct", []
    oid = body.get("obligation_id")
    if oid is not None and (not isinstance(oid, str) or not _OBL_ID.fullmatch(oid)):
        return "obligation_id must be an obligation id", []
    return None, sent


def _options_read_back(row: Dict[str, Any], sent: List[str]) -> bool:
    """Item 14: the stored labels are the sent labels in order, plus exactly one trailing write-in (the core
    appends it to a custom list). Both the menu and the flat column must say so."""
    labels = _card_labels(row)
    if row.get("kind") != "menu" or labels is None or len(labels) != len(sent) + 1:
        return False
    if labels[:-1] != list(sent) or not _looks_free_text(labels[-1]):
        return False
    flat = _json_field(row.get("options"))
    if isinstance(flat, list) and [str(x) for x in flat] != labels:
        return False
    kinds = [o.get("input_kind") if isinstance(o, dict) else None for o in (_menu_options(row) or [])]
    return kinds[-1:] == ["free_text"] and "free_text" not in kinds[:-1]


def card(principal: str, body: Dict[str, Any], card_filer: Optional[Callable[..., str]] = None,
         card_getter: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
         card_closer: Optional[Callable[[str, str, str], bool]] = None) -> Result:
    """Put a decision to the owner on a card he asked friday to file. 201 {card_id, options}."""
    fn = "card"
    denied = _gate(principal, fn) or _decider(principal, fn) or _rate(principal, fn)
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    err, sent = _card_error(body)
    if err:
        return _done(principal, fn, (400, {"error": err}))
    oid = body.get("obligation_id")
    if oid is not None and ledger.get(oid) is None:
        return _done(principal, fn, (404, {"error": "no such obligation"}), [oid])
    q, by, default, cost, ref = (body[f].strip() for f in CARD_REQUIRED)
    content = _sha(json.dumps([q, by, default, cost, sent, oid]))
    key = f"{principal}:{ref}"
    try:
        with _locked(CARD_REFS):
            refs = _load(CARD_REFS)
            seen = refs.get(key)
            if seen and seen.get("content") != content:
                return _done(principal, fn, (409, {"error": "this ref was used for a different card"}))
            if seen:
                return _done(principal, fn, (200, {"card_id": seen["card_id"], "options": seen["options"]}),
                             [seen["card_id"]])
            summary = (f"Decide by: {by} · If no answer: {default} · Cost of waiting: {cost}\n\n"
                       f"Shaw asked {principal} to put this to him." + (f" About {oid}." if oid else ""))
            try:
                cid = (card_filer or file_card_live)(from_agent=principal, question=q, summary=summary,
                                                     options=list(sent), op_key=f"peer-card:{principal}:{ref}")
            except Exception:
                cid = None
            if not cid:
                return _done(principal, fn, (502, {"error": "the card could not be filed"}), [oid] if oid else None)
            ids = [cid] + ([oid] if oid else [])
            try:
                row = (card_getter or _get_card_live)(cid)
            except Exception:
                row = None
            if row is not None and (row.get("status") != "pending" or row.get("from_agent") != principal):
                # approval.py hands back any recent card with this op_key, whatever its status (900 s): a card
                # we withdrew, or one that is not ours, is never reported filed. Nothing is closed here.
                return _done(principal, fn, (502, {"error": "this ref's card is no longer waiting: use a new ref"}),
                             ids, card=True)
            if row is None or not _options_read_back(row, sent):
                # Withdrawn as its author. A card that reads back as someone else's is never touched; one that
                # cannot be read at all is closed --from us, which the core refuses on anyone else's card.
                if row is None or row.get("from_agent") == principal:
                    try:
                        (card_closer or _close_card_live)(cid, principal, "withdrawn: its options did not read back")
                    except Exception:
                        pass
                return _done(principal, fn, (502, {"error": "options did not read back"}), ids, card=True)
            labels = _card_labels(row) or []
            refs[key] = {"content": content, "card_id": cid, "options": labels, "at": int(time.time())}
            out: Dict[str, Any] = {"card_id": cid, "options": labels}
            try:
                _save(CARD_REFS, refs)
            except OSError:
                out["state_saved"] = False
    except StateUnreadable:
        return _done(principal, fn, (503, {"error": "the card refs could not be read"}))
    return _done(principal, fn, (201, out), ids, card=True,
                 extra={"state_saved": False} if "state_saved" in out else None)


# ---------------------------------------------------------------- decide()

def _decide_error(b: Dict[str, Any]) -> Optional[str]:
    cid = b.get("card_id")
    if not isinstance(cid, str) or not _CARD_ID.fullmatch(cid):
        return "card_id must be a card id"
    err = _id_error(b)
    if err:
        return err
    picks = [k for k in ("option_n", "answer", "text") if b.get(k) is not None]
    if len(picks) != 1:
        return "exactly one of option_n, answer or text"
    if picks == ["option_n"]:
        n, label = b["option_n"], b.get("option_label")
        if not isinstance(n, int) or isinstance(n, bool):
            return "option_n must be a whole number"
        if not isinstance(label, str) or not label.strip():
            return "option_label is required with option_n: the label read back to Shaw"
        if len(label) > OPTION_CAP or _CONTROL.search(label):
            return "option_label is not an option label"
    elif b.get("option_label") is not None:
        return "option_label goes with option_n only"
    if picks == ["answer"] and b["answer"] not in DECISIONS:
        return "answer must be approve, deny or hold"
    if picks == ["text"]:
        t = b["text"]
        if not isinstance(t, str) or not t.strip() or len(t) > QUOTE_CAP or _CONTROL.search(t):
            return f"text must be 1..{QUOTE_CAP} characters on one line"
    return None


def _choice(b: Dict[str, Any]) -> str:
    if b.get("option_n") is not None:
        return f"option:{b['option_n']}"
    return b["answer"] if b.get("answer") is not None else "text"


def _chosen_label(row: Dict[str, Any], b: Dict[str, Any]) -> Optional[str]:
    n, opts = b.get("option_n"), _menu_options(row) or []
    if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(opts) and isinstance(opts[n - 1], dict):
        return str(opts[n - 1].get("label", ""))
    return None


def _is_gate_card(row: Dict[str, Any]) -> bool:
    """Permission-class cards: approval_schema.is_gate_row's predicate (origin 'gate', or a menu bridge of kind
    gate / gate_grant, replicated read-only), a headless card (origin 'headless'), an attention-style permission
    (bridge.permission true), a permission-shaped pane menu (menu.perm_shaped), a 'perm:' id, or a kind naming one."""
    kind = str(row.get("kind") or "").lower()
    if row.get("origin") in ("gate", "headless") or str(row.get("id") or "").startswith("perm:"):
        return True
    if any(w in kind for w in ("gate", "grant", "permission")):
        return True
    m = _json_field(row.get("menu"))
    if not isinstance(m, dict):
        return False
    if m.get("perm_shaped"):
        return True
    b = m.get("bridge")
    return isinstance(b, dict) and (b.get("permission") is True
                                    or any(w in str(b.get("kind") or "").lower() for w in ("gate", "grant")))


def _is_send_card(row: Dict[str, Any], b: Dict[str, Any]) -> bool:
    kind = str(row.get("kind") or "").lower()
    if "send" in kind or "reply" in kind:
        return True
    ev = _json_field(row.get("evidence"))
    if isinstance(ev, dict) and (ev.get("send") is not None or ev.get("send_approval") is not None):
        return True
    label = _chosen_label(row, b)
    return bool(label and _SENDS.search(label))


def _reopened(row: Dict[str, Any], state: Dict[str, Any]) -> bool:
    """Reopened after a voice answer: the core's marker, or a card this module answered that is pending again."""
    if any(row.get(k) for k in ("reopened_from_surface", "reopened_at", "reopened_by", "reopen")):
        return True
    ev = _json_field(row.get("evidence"))
    if isinstance(ev, dict) and any("reopen" in str(k).lower() for k in ev):
        return True
    return row.get("id") in (state.get("answered") or {})


def _refused_class(principal: str, row: Dict[str, Any], b: Dict[str, Any], state: Dict[str, Any]) -> Optional[str]:
    """Item 3 + 4: the cards this module refuses (the gateway is not an agent, so the core's person-only
    checks cannot be relied on here)."""
    kind = row.get("kind") or "approval"
    if kind == "secret_form":
        return "a secret is entered in the secure form, never answered by voice"
    if kind == "human_task":
        return "an offline task is done by Shaw, not answered by voice"
    if kind == "completion":
        return "a completion card is Shaw's to accept by tap"
    if _is_gate_card(row):
        return "a permission or grant card is answered by a person's tap"
    if _is_send_card(row, b):
        return "a card that sends to someone is answered by tap"
    if kind not in VOICE_KINDS:
        return f"a {kind} card is not answered by voice"
    if str(row.get("from_agent") or "").strip().lower() == principal.lower():
        return f"{principal} may not decide a card it filed"
    if _reopened(row, state):
        return "Shaw reopened this card after a voice answer: it is his to answer by tap"
    return None


def _resolve(row: Dict[str, Any], b: Dict[str, Any]) -> Tuple[Optional[Result], Tuple[str, Optional[str], Optional[str]]]:
    """(refusal, (answer, option_n, answer_text)) against the card as stored now."""
    kind = row.get("kind") or "approval"
    none = ("", None, None)
    if b.get("answer") is not None:
        if kind != "approval":
            return (400, {"error": "this card is a menu: answer with option_n and option_label"}), none
        return None, (b["answer"], None, None)
    if kind != "menu":
        return (400, {"error": "this card takes approve, deny or hold"}), none
    opts = _menu_options(row) or []
    if b.get("text") is not None:
        n = next((o.get("n") for o in opts if isinstance(o, dict) and o.get("input_kind") == "free_text"), None)
        if n is None:
            return (400, {"error": "this card has no write-in: pick one of its options"}), none
        return None, ("option", str(n), b["text"].strip())
    n = b["option_n"]
    if not 1 <= n <= len(opts) or not isinstance(opts[n - 1], dict):
        return (400, {"error": f"option_n must be 1..{len(opts)} on this card as it stands now"}), none
    o = opts[n - 1]
    if (o.get("input_kind") or "direct") == "free_text":
        return (400, {"error": "the write-in takes text, not option_n"}), none
    if str(o.get("n", n)) != str(n) or str(o.get("label", "")).strip() != b["option_label"].strip():
        return (409, {"error": "the option at option_n is not the label Shaw heard: read the card back again"}), none
    return None, ("option", str(n), None)


def _answered_as(row: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"answer": row.get("answer"), "option_n": row.get("option_n")}
    n = row.get("option_n")
    for o in _menu_options(row) or []:
        if isinstance(o, dict) and n is not None and str(o.get("n")) == str(n):
            out["label"] = o.get("label")
    return out


def decide(principal: str, body: Dict[str, Any],
           card_getter: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
           card_answerer: Optional[Callable[..., bool]] = None,
           core_probe: Optional[Callable[[], bool]] = None) -> Result:
    """Answer a card with the owner's spoken decision. 200 {card_id, answered_as}."""
    fn = "decide"
    denied = _gate(principal, fn) or _decider(principal, fn) or _rate(principal, fn)
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    err = _decide_error(body)
    if err:
        ok_id = isinstance(body.get("card_id"), str) and _CARD_ID.fullmatch(body["card_id"])
        return _done(principal, fn, (400, {"error": err}), [body["card_id"]] if ok_id else None)
    cid, q = body["card_id"], body.get("shaw_quote")
    choice = _choice(body)
    extra = _voice_extra(principal, "/register/decide", cid, choice, body)
    req = _sha(json.dumps({k: body.get(k) for k in DECIDE_KEYS}, sort_keys=True))

    def done(result: Result) -> Result:
        return _done(principal, fn, result, [cid], extra=extra)

    try:
        with _locked(DECIDE_REFS):
            state = _load(DECIDE_REFS)
            hit = _ref_hit(state, principal, body["ref"], fn, cid, req)
            if hit:
                return done(hit)
            bad = _quote_error(body)
            if bad:
                return done((422, {"error": bad}))
            getter = card_getter or _get_card_live
            try:
                row = getter(cid)
            except CardsUnavailable:
                return done((503, {"error": "the card store could not be read"}))
            if row is None:
                return done((404, {"error": "no such card"}))
            created = _parse_iso(row.get("created_at"))
            if created is None or _parse_iso(body["said_at"]) <= created:
                return done((422, {"error": "said_at is not after the card was asked"}))
            if row.get("status") != "pending":
                return done((409, {"error": f"the card is already {row.get('status')}"}))
            if cid.startswith("qnr_"):
                return done((409, {"error": "a questionnaire is not answered by voice yet: answer this one by tap"}))
            if _quote_used(state, q):
                return done((409, {"error": "this quote already decided something else"}))
            why = _refused_class(principal, row, body, state)
            if why:
                return done((403, {"error": why}))
            refusal, (answer, option_n, answer_text) = _resolve(row, body)
            if refusal:
                return done(refusal)
            if not (core_probe or _core_ready_live)():
                return done((503, {"error": "voice answers not available yet"}))
            try:
                ok = bool((card_answerer or _answer_live)(cid, answer=answer, option_n=option_n,
                                                          answer_text=answer_text, surface=VOICE_SURFACE,
                                                          answered_by="operator", quote=q))
            except Exception:
                ok = False
            try:
                after = getter(cid)
            except Exception:
                after = None
            # Item 15: a call that did not land is never reported answered, and is not the ref's first result.
            if after is None:
                return done((502, {"error": "the card could not be read back after the answer"}))
            if after.get("status") == "pending":
                return done((403, {"error": "the core refused this answer; the card is still waiting for Shaw"}))
            if after.get("answer_surface") != VOICE_SURFACE:
                return done((409, {"error": "the card was answered on another surface first"}))
            answered_as = _answered_as(after)
            if not ok:
                if not _remember(state, principal, body, fn, cid, req, None):
                    extra["state_saved"] = False
                return done((502, {"error": "the core reported a failure, yet the card reads answered by voice",
                                   "card_id": cid, "answered_as": answered_as}))
            stored = after.get("quote") if after.get("quote") is not None else after.get("answer_quote")
            if stored != _core_quote_form(q):
                result: Result = (502, {"error": "answered, but surface friday_voice and the quote did not read back",
                                        "card_id": cid, "answered_as": answered_as})
            else:
                result = (200, {"card_id": cid, "answered_as": answered_as})
            if not _remember(state, principal, body, fn, cid, req, result):
                extra["state_saved"] = False
                result[1]["state_saved"] = False
            return done(result)
    except StateUnreadable:
        return done((503, {"error": "the decision refs could not be read"}))


# ---------------------------------------------------------------- obligation_action()

def _obligation_error(b: Dict[str, Any]) -> Optional[str]:
    oid = b.get("id")
    if not isinstance(oid, str) or not _OBL_ID.fullmatch(oid):
        return "id must be an obligation id"
    if b.get("action") not in OBLIGATION_ACTIONS:
        return "action must be done, dropped, reassign or set_by_when"
    err = _id_error(b)
    if err:
        return err
    action, value = b["action"], b.get("value")
    if action == "reassign":
        if not isinstance(value, str) or not _SEAT.fullmatch(value):
            return "value must be a seat name"
    elif action == "set_by_when":
        try:
            ledger._require_due_date(value)
        except ValueError:
            return "value must be YYYY-MM-DD"
    elif value is not None:
        return f"{action} takes no value"
    return None


def obligation_action(principal: str, body: Dict[str, Any],
                      card_getter: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
                      card_closer: Optional[Callable[[str, str, str], bool]] = None,
                      seat_checker: Optional[Callable[[str], bool]] = None) -> Result:
    """Move ANY register row the owner decided by voice: done, dropped, reassign or set_by_when. 200 {id, status}."""
    fn = "obligation_action"
    denied = _gate(principal, fn) or _decider(principal, fn) or _rate(principal, fn)
    if denied:
        return denied
    body = body if isinstance(body, dict) else {}
    err = _obligation_error(body)
    ok_id = isinstance(body.get("id"), str) and _OBL_ID.fullmatch(body["id"])
    if err:
        return _done(principal, fn, (400, {"error": err}), [body["id"]] if ok_id else None)
    oid, action, value = body["id"], body["action"], body.get("value")
    choice = f"{action}:{value}" if value is not None else action
    extra = _voice_extra(principal, "/register/obligation", oid, choice, body)

    def done(result: Result) -> Result:
        return _done(principal, fn, result, [oid], extra=extra)

    if action == "reassign":
        if value in INFRA_SEATS or value.startswith("gm-"):
            return done((400, {"error": "not a working seat"}))
        try:
            in_fleet = (seat_checker or _seat_in_fleet_live)(value)
        except Exception:
            return done((503, {"error": "the fleet registry could not be read"}))
        if not in_fleet:
            return done((400, {"error": "value must be a seat in the fleet registry"}))
    req = _sha(json.dumps({k: body.get(k) for k in OBLIGATION_KEYS}, sort_keys=True))
    try:
        with _locked(DECIDE_REFS):
            state = _load(DECIDE_REFS)
            hit = _ref_hit(state, principal, body["ref"], fn, oid, req)
            if hit:
                return done(hit)
            bad = _quote_error(body)
            if bad:
                return done((422, {"error": bad}))
            row = ledger.get(oid)
            if row is None:
                return done((404, {"error": "no such obligation"}))
            if row["status"] not in ledger.OPEN_STATUSES:
                return done((409, {"error": f"the row is already {row['status']}"}))
            if _quote_used(state, body["shaw_quote"]):
                return done((409, {"error": "this quote already decided something else"}))
            getter = card_getter or _get_card_live
            out: Dict[str, Any] = {"id": oid}
            if action == "reassign":
                if row["status"] == "handed":
                    return done((409, {"error": "already handed; reassign by tap or ask gm"}))
                if row["status"] not in REASSIGN_STATUSES:
                    return done((409, {"error": f"the row is {row['status']}: finished work is never re-pointed"}))
                if row.get("card_id"):
                    try:
                        c = getter(row["card_id"])
                    except Exception:
                        c = None
                    if c is None or c.get("status") == "pending":
                        return done((409, {"error": "the row's offer card is still waiting for its owner"}))
                # ledger.reassign is conditional on the card we checked AND on REASSIGN_STATUSES (#971), so a row
                # that turns handed between our read and the write is not re-pointed.
                if not ledger.reassign(oid, value, expect_card=row.get("card_id"), statuses=REASSIGN_STATUSES):
                    return done((409, {"error": "the row changed meanwhile; nothing was done"}))
            elif action == "set_by_when":
                try:
                    changed = ledger.update_due(oid, value, evidence=f"by voice via {principal}")
                except (KeyError, ValueError):
                    changed = None
                if not changed:
                    now_row = ledger.get(oid)
                    if changed is None or now_row is None or now_row["status"] not in ledger.OPEN_STATUSES:
                        # update_due refuses a row that is no longer open (it moved after our read): never a 500
                        return done((409, {"error": "the row is no longer open; nothing was done"}))
                    out["note"] = "the date was already set"
            else:
                try:
                    (ledger.mark_done if action == "done" else ledger.mark_dropped)(oid)
                except KeyError:
                    return done((409, {"error": "the row changed meanwhile; nothing was done"}))
                _close_own_cards(principal, oid, row, action, getter, card_closer, out)
            out["status"] = (ledger.get(oid) or {}).get("status")
            result: Result = (200, out)
            if not _remember(state, principal, body, fn, oid, req, result):
                extra["state_saved"] = False
                out["state_saved"] = False
            return done(result)
    except StateUnreadable:
        return done((503, {"error": "the decision refs could not be read"}))


def _close_own_cards(principal: str, oid: str, row: Dict[str, Any], action: str, getter: Callable,
                     card_closer: Optional[Callable[[str, str, str], bool]], out: Dict[str, Any]) -> None:
    """A finished row's pending cards (its offer card and its result card) are closed only when friday authored
    them AND has its own evidence on the row (an author field alone could be forged); any other author's card is
    left for that author, and the response says so (a pending result card: friday tells the owner)."""
    con = ledger.connect()
    try:
        own_evidence = con.execute("SELECT 1 FROM evidence WHERE obligation_id=? AND source=? LIMIT 1",
                                   (oid, principal)).fetchone() is not None
    finally:
        con.close()
    notes = []
    for field, other_note, out_key in (
            ("card_id", "the row's card was filed by another author; it is left for its author", "card_closed"),
            ("result_card_id", RESULT_CARD_NOTE, "result_card_closed")):
        cid = row.get(field)
        if not cid:
            continue
        try:
            c = getter(cid)
        except Exception:
            c = None
        if not c or c.get("status") != "pending":
            continue
        if c.get("from_agent") == principal and own_evidence:
            try:
                out[out_key] = bool((card_closer or _close_card_live)(cid, principal,
                                                                      f"marked {action} by voice via {principal}"))
            except Exception:
                out[out_key] = False
        else:
            notes.append(other_note)
    if row.get("status") == "handed" and row.get("owning_agent"):
        # No stop path yet: the seat keeps working until told, so friday says who was on it.
        notes.append(f"{row['owning_agent']} was already on it")
    if notes:
        out["note"] = "; ".join(notes)
