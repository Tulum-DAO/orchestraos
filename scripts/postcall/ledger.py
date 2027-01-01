"""Post-call ledger (design §1). One sqlite file per mode."""
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  call_id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, content_hash TEXT,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS effects (
  effect_id TEXT PRIMARY KEY, call_id TEXT, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
  state TEXT NOT NULL, external_id TEXT, created_at TEXT NOT NULL, confirmed_at TEXT);
CREATE TABLE IF NOT EXISTS commitments (
  key TEXT PRIMARY KEY, cmt TEXT UNIQUE NOT NULL, state TEXT NOT NULL,
  decision TEXT, decision_src TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS due_changes (
  cmt TEXT NOT NULL, seq INTEGER NOT NULL, due_ts TEXT NOT NULL, due_source TEXT, task_due_ts TEXT,
  from_call TEXT, created_at TEXT NOT NULL, PRIMARY KEY (cmt, seq));
CREATE TABLE IF NOT EXISTS results (cmt TEXT PRIMARY KEY, text TEXT, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS card_items (
  card_id TEXT NOT NULL, q_n INTEGER NOT NULL, key TEXT NOT NULL, options_json TEXT NOT NULL,
  suggested_n INTEGER NOT NULL, flagged INTEGER NOT NULL, item_json TEXT, PRIMARY KEY (card_id, q_n));
CREATE TABLE IF NOT EXISTS voice_requests (
  call_id TEXT NOT NULL, content_hash TEXT NOT NULL, effect_id TEXT NOT NULL, q_n INTEGER, card_id TEXT,
  title TEXT, question_json TEXT NOT NULL, options_json TEXT NOT NULL, all_labels_json TEXT NOT NULL,
  candidates INTEGER, state TEXT NOT NULL, labels_json TEXT, last_error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (call_id, content_hash));
CREATE TABLE IF NOT EXISTS coverage (
  obligation_id TEXT NOT NULL, fp TEXT NOT NULL, decision_src TEXT NOT NULL, lead TEXT NOT NULL,
  covered_at TEXT NOT NULL, PRIMARY KEY (obligation_id, fp));
CREATE TABLE IF NOT EXISTS coverage_rewrites (
  obligation_id TEXT NOT NULL, fp TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (obligation_id, fp));
"""
# Identity of a commitment for cross-call linking (design §5), added to rows from before it existed.
_CMT_COLUMNS = (("owner", "TEXT"), ("counterpart", "TEXT"), ("action_type", "TEXT"), ("operation", "TEXT"),
                ("deliverable", "TEXT"), ("recurring", "INTEGER NOT NULL DEFAULT 0"), ("trust", "TEXT"),
                ("text", "TEXT"), ("due_ts", "TEXT"), ("due_source", "TEXT"), ("task_due_ts", "TEXT"),
                ("first_call", "TEXT"), ("first_call_date", "TEXT"), ("linked_cmt", "TEXT"),
                ("closed_at", "TEXT"), ("due_pending_patch", "INTEGER"), ("quote", "TEXT"))
_META = ("owner", "counterpart", "action_type", "operation", "deliverable", "recurring", "trust", "text",
         "due_ts", "due_source", "task_due_ts", "first_call", "first_call_date", "quote")
# The content hash a call's current-revision card was planned at (card_revision compares against it).
_CALL_COLUMNS = (("card_hash", "TEXT"),
                 # Why the call last failed (attribution | extractor | other) and how many items the
                 # failed extraction held, for the which-voice question (SPEC_which-voice-recovery.md).
                 ("error_kind", "TEXT"), ("candidates", "INTEGER"))
# A voice request still waiting on Shaw (or on its send); "applied" is an answer in force.
VOICE_OPEN = ("planned", "sent")
# Per-effect failure bookkeeping (run_pending), added to rows from before it existed.
_EFFECT_COLUMNS = (("attempts", "INTEGER NOT NULL DEFAULT 0"), ("last_error", "TEXT"), ("rerouted", "TEXT"),
                   ("released_at", "TEXT"))   # when a card was released to the outside (live hold)
MAX_EFFECT_ATTEMPTS = 5
MAX_CALL_ATTEMPTS = 3   # failed_retry(n) -> failed_final (design §1 states); the sweep skips it after
CLOSED_WINDOW = timedelta(days=14)
_APPLIABLE = ("submitted", "resumed")
_OPEN = ("planned", "sent")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Live hold (gm msg_56a3dfe7, corrected by msg_e9abc29d, 12-01): quiet hours are a hold, never a cap;
# there is no per-day count.
QUIET_START_MIN = 22 * 60          # 22:00 local
QUIET_END_MIN = 7 * 60 + 30        # 07:30 local
_THROTTLE_TZ = "America/Cancun"


def _throttle_now():
    """The throttle's clock (tests pin it; everything else keeps _now)."""
    return _now()


def _tulum(iso):
    from zoneinfo import ZoneInfo
    return datetime.fromisoformat(iso).astimezone(ZoneInfo(_THROTTLE_TZ))


class Ledger:
    def __init__(self, path):
        self.path = path
        self._failed_this_run = set()   # one Ledger per sweep: a failed effect is retried next sweep
        self.defer_kinds = set()        # kinds run_pending leaves planned for now (the sweep sets it)
        self.voice_seen = None          # {call_id: content_hash} loaded this sweep; None = no constraint
        with self._conn() as c:
            c.executescript(_SCHEMA)
            for table, columns in (("commitments", _CMT_COLUMNS), ("effects", _EFFECT_COLUMNS),
                                   ("calls", _CALL_COLUMNS)):
                have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns:
                    if name not in have:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def set_call_status(self, call_id, status, *, content_hash=None, error=None, error_kind=None, candidates=None):
        now = _now()
        with self._conn() as c:
            c.execute(
                "INSERT INTO calls(call_id, content_hash, status, attempts, last_error, error_kind, candidates, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(call_id) DO UPDATE SET "
                "error_kind=excluded.error_kind, candidates=COALESCE(excluded.candidates, calls.candidates), "
                # attempts count per transcript: a new content hash starts a fresh budget
                "status=CASE WHEN excluded.status='failed_retry' AND (CASE WHEN excluded.content_hash IS NOT "
                "calls.content_hash AND excluded.content_hash IS NOT NULL THEN 0 ELSE calls.attempts END) + 1 >= ? "
                "THEN 'failed_final' ELSE excluded.status END, "
                "attempts=(CASE WHEN excluded.content_hash IS NOT calls.content_hash AND excluded.content_hash "
                "IS NOT NULL THEN 0 ELSE calls.attempts END) + (excluded.status='failed_retry'), "
                "content_hash=COALESCE(excluded.content_hash, calls.content_hash), "
                "last_error=excluded.last_error, updated_at=excluded.updated_at",
                (call_id, content_hash, status, int(status == "failed_retry"), error, error_kind, candidates, now, now,
                 MAX_CALL_ATTEMPTS))

    # --- which voice is Shaw (SPEC_which-voice-recovery.md) -------------------------------------------

    def voice_override(self, call_id, content_hash):
        """Shaw's answered labels for exactly this transcript, or None. An answer given for another
        content hash never applies (a re-diarized transcript can reuse a label for someone else)."""
        with self._conn() as c:
            row = c.execute("SELECT labels_json FROM voice_requests WHERE call_id=? AND content_hash=? "
                            "AND state IN ('applied', 'applied_empty')", (call_id, content_hash)).fetchone()
        return tuple(json.loads(row[0])) if row and row[0] else None

    def voice_request(self, call_id, content_hash):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT * FROM voice_requests WHERE call_id=? AND content_hash=?",
                            (call_id, content_hash)).fetchone()
        return dict(row) if row else None

    def voice_rows(self, effect_id=None, states=None):
        sql, args = "SELECT * FROM voice_requests WHERE 1=1", []
        if effect_id is not None:
            sql += " AND effect_id=?"
            args.append(effect_id)
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args += list(states)
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(sql + " ORDER BY rowid", args)]

    @staticmethod
    def _voice_eligible(c, call_id, content_hash):
        """A call Shaw may be asked about: first ingest failed on attribution at this very transcript and
        nothing was ever planned for it (no card, no register row)."""
        row = c.execute("SELECT status, error_kind, content_hash FROM calls WHERE call_id=?", (call_id,)).fetchone()
        if not row or row[0] != "failed_final" or row[1] != "attribution" or row[2] != content_hash:
            return False
        return c.execute("SELECT 1 FROM effects WHERE call_id=? LIMIT 1", (call_id,)).fetchone() is None

    def voice_eligible(self, call_id, content_hash):
        with self._conn() as c:
            return self._voice_eligible(c, call_id, content_hash)

    def plan_voice_batch(self, effect, rows):
        """The batch's intent and one request row per call, in one transaction. A call already asked about
        at this transcript (any state) is never asked again; returns the rows actually planned."""
        planned = []
        with self._conn() as c:
            now = _now()
            for r in rows:
                if not self._voice_eligible(c, r["call_id"], r["content_hash"]):
                    continue
                cur = c.execute(
                    "INSERT OR IGNORE INTO voice_requests(call_id, content_hash, effect_id, title, question_json, "
                    "options_json, all_labels_json, candidates, state, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?, 'planned', ?, ?)",
                    (r["call_id"], r["content_hash"], effect.effect_id, r["title"], json.dumps(r["question"]),
                     json.dumps(r["options"]), json.dumps(r["all_labels"]), r["candidates"], now, now))
                if cur.rowcount:
                    planned.append(r)
            if planned:
                self.plan(effect, call_id=None, conn=c)
        return planned

    def set_voice_state(self, call_id, content_hash, state, *, error=None, card_id=None):
        with self._conn() as c:
            c.execute("UPDATE voice_requests SET state=?, last_error=?, card_id=COALESCE(?, card_id), updated_at=? "
                      "WHERE call_id=? AND content_hash=?", (state, error, card_id, _now(), call_id, content_hash))

    def voice_error(self, call_id, content_hash, error):
        with self._conn() as c:
            c.execute("UPDATE voice_requests SET last_error=?, updated_at=? WHERE call_id=? AND content_hash=?",
                      (str(error)[-500:], _now(), call_id, content_hash))

    def voice_obsolete(self, call_id):
        """The call went through without Shaw's answer: an open question about it is never asked or applied."""
        with self._conn() as c:
            c.execute(f"UPDATE voice_requests SET state='obsolete', updated_at=? WHERE call_id=? "
                      f"AND state IN ({','.join('?' * len(VOICE_OPEN))})", (_now(), call_id, *VOICE_OPEN))

    def apply_voice(self, call_id, content_hash, labels, qack=None):
        """Shaw's answer, in one transaction: the request applied, the questionnaire's ack intent, and the
        call back to pending with a fresh try budget (first-ingest scope: revision 0, no card planned).
        False (nothing written) when the call no longer qualifies or the answer was applied already."""
        with self._conn() as c:
            row = c.execute("SELECT state FROM voice_requests WHERE call_id=? AND content_hash=?",
                            (call_id, content_hash)).fetchone()
            if not row or row[0] != "sent" or not self._voice_eligible(c, call_id, content_hash):
                return False
            now = _now()
            c.execute("UPDATE voice_requests SET state='applied', labels_json=?, last_error=NULL, updated_at=? "
                      "WHERE call_id=? AND content_hash=?", (json.dumps(list(labels)), now, call_id, content_hash))
            c.execute("UPDATE calls SET status='pending', attempts=0, last_error=NULL, error_kind=NULL, updated_at=? "
                      "WHERE call_id=?", (now, call_id))
            if qack is not None:
                self.plan(qack, call_id=None, conn=c)
        return True

    def rearm_for_voice_backfill(self):
        """Calls that went failed_final before error kinds were kept get exactly one more extraction, so
        their real error kind and candidate count are known (SPEC backlog). Returns their ids."""
        with self._conn() as c:
            ids = [r[0] for r in c.execute("SELECT call_id FROM calls WHERE status='failed_final' AND error_kind IS NULL "
                                           "AND NOT EXISTS (SELECT 1 FROM effects e WHERE e.call_id=calls.call_id) "
                                           "ORDER BY rowid")]
            for cid in ids:
                c.execute("UPDATE calls SET status='failed_retry', attempts=?, updated_at=? WHERE call_id=?",
                          (MAX_CALL_ATTEMPTS - 1, _now(), cid))
        return ids

    def _voice_prepare(self, eff):
        """Right before a batch goes out: keep only the calls that still qualify (the rest become obsolete
        in the same transaction), number the questions, and rebuild the payload. None = nothing left."""
        from . import voices
        from .effects import Effect
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            rows = [dict(r) for r in c.execute("SELECT * FROM voice_requests WHERE effect_id=? AND state='planned' "
                                               "ORDER BY rowid", (eff.effect_id,))]
            keep, waiting = [], False
            for r in rows:
                if self.voice_seen is not None and r["call_id"] not in self.voice_seen:
                    waiting = True      # its transcript was not loaded this sweep (still syncing?): ask later
                elif (self.voice_seen is None or self.voice_seen[r["call_id"]] == r["content_hash"]) and \
                        self._voice_eligible(c, r["call_id"], r["content_hash"]):
                    keep.append(r)
                else:
                    c.execute("UPDATE voice_requests SET state='obsolete', updated_at=? WHERE call_id=? AND "
                              "content_hash=?", (_now(), r["call_id"], r["content_hash"]))
            if not keep:
                if not waiting:
                    c.execute("UPDATE effects SET state='obsolete' WHERE effect_id=? AND state='planned'",
                              (eff.effect_id,))
                return None
            if waiting:
                return None             # one questionnaire per batch: wait until every call is loaded
            for n, r in enumerate(keep, 1):
                c.execute("UPDATE voice_requests SET q_n=? WHERE call_id=? AND content_hash=?",
                          (n, r["call_id"], r["content_hash"]))
            payload = {**eff.payload, **voices.batch_payload(keep, decide_by=_decide_by_label())}
            c.execute("UPDATE effects SET payload_json=? WHERE effect_id=?",
                      (json.dumps(payload, sort_keys=True), eff.effect_id))
        return Effect(eff.effect_id, eff.kind, payload)

    def _voice_confirm(self, effect_id, card_id):
        """The batch is out: its effect confirmed and its numbered requests `sent`, in ONE transaction, so a
        crash can never leave a confirmed questionnaire whose answers nobody would read (codex #911 r1)."""
        with self._conn() as c:
            c.execute("UPDATE effects SET state='confirmed', external_id=COALESCE(?, external_id), confirmed_at=? "
                      "WHERE effect_id=?", (card_id, _now(), effect_id))
            self._voice_mark_sent(c, effect_id, card_id)

    @staticmethod
    def _voice_mark_sent(c, effect_id, card_id):
        c.execute("UPDATE voice_requests SET state='sent', card_id=?, updated_at=? WHERE effect_id=? AND "
                  "state='planned' AND q_n IS NOT NULL", (card_id, _now(), effect_id))

    def voice_heal(self, effect_id, card_id):
        """Requests of a confirmed batch still `planned` (written before the confirm was atomic) become sent."""
        with self._conn() as c:
            self._voice_mark_sent(c, effect_id, card_id)

    def calls_with_status(self, status):
        with self._conn() as c:
            return [r[0] for r in c.execute("SELECT call_id FROM calls WHERE status=? ORDER BY rowid", (status,))]

    def card_revision(self, call_id, content_hash):
        """The revision a card for this content goes under (design §1 "Revisions"): the call's current
        one, bumped once when the content changed after a card was planned at it. It compares with the
        hash the card was planned at, never the call's last-seen hash: a failed attempt stores that one
        first, and comparing with it would re-use the old revision's card id (review round 2, B1)."""
        with self._conn() as c:
            row = c.execute("SELECT revision, COALESCE(card_hash, content_hash) FROM calls WHERE call_id=?",
                            (call_id,)).fetchone()
            if row is None:
                return 0
            rev, old_hash = row
            carded = c.execute("SELECT 1 FROM effects WHERE kind='card' AND effect_id LIKE ? LIMIT 1",
                               (f"card:{call_id}:r{rev}:p%",)).fetchone()
            if carded and old_hash != content_hash:
                rev += 1
                c.execute("UPDATE calls SET revision=? WHERE call_id=?", (rev, call_id))
            return rev

    def known(self, key):
        """True when this source identity already has a commitments row (asked, linked or decided)."""
        with self._conn() as c:
            return c.execute("SELECT 1 FROM commitments WHERE key=?", (key,)).fetchone() is not None

    def has_card(self, call_id):
        with self._conn() as c:
            return c.execute("SELECT 1 FROM effects WHERE kind='card' AND call_id=? LIMIT 1",
                             (call_id,)).fetchone() is not None

    def call_row(self, call_id):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
        return dict(row) if row else None

    def plan(self, effect, *, call_id, conn=None):
        """Durable intent, committed before any external write. Same effect_id twice = one row."""
        sql = ("INSERT OR IGNORE INTO effects(effect_id, call_id, kind, payload_json, state, created_at) "
               "VALUES(?,?,?,?,'planned',?)")
        args = (effect.effect_id, call_id, effect.kind, json.dumps(effect.payload, sort_keys=True), _now())
        if conn is not None:
            conn.execute(sql, args)
            return
        with self._conn() as c:
            c.execute(sql, args)

    def plan_card(self, effect, *, call_id, frozen, meta=None):
        self.plan_cards([(effect, frozen)], call_id=call_id, meta=meta)

    def plan_cards(self, pages, *, call_id, meta=None, content_hash=None):
        """Every page of one card revision: its intent, frozen options and a commitment row per item,
        all in one transaction, so a crash between pages never leaves a half-planned card. meta[key]
        is the item's linking identity (design §5), stored on its commitment row."""
        meta = meta or {}
        with self._conn() as c:
            for effect, frozen in pages:
                self._plan_page(c, effect, call_id, frozen, meta)
            if content_hash is not None:   # the call row may not exist yet on a first ingest
                now = _now()
                c.execute("INSERT INTO calls(call_id, content_hash, card_hash, status, created_at, updated_at) "
                          "VALUES(?,?,?, 'carding', ?,?) ON CONFLICT(call_id) DO UPDATE SET "
                          "card_hash=excluded.card_hash", (call_id, content_hash, content_hash, now, now))

    def plan_obligations(self, planned, *, call_id, meta, content_hash):
        """Register mode (DESIGN_postcall-register-switch.md): each new item's `obl:` intent and its
        commitment row (state `recorded`, undecided) in one transaction, like plan_cards."""
        with self._conn() as c:
            for effect, key in planned:
                self.plan(effect, call_id=call_id, conn=c)
                if key is None:          # an auto-linked occurrence: its commitment row already exists
                    continue
                m = meta.get(key) or {}
                c.execute(f"INSERT OR IGNORE INTO commitments(key, cmt, state, {', '.join(_META)}) "
                          f"VALUES (?,?, 'recorded', {', '.join('?' * len(_META))})",
                          (key, "cmt_" + secrets.token_hex(6), *[_meta_value(m, k) for k in _META]))
            now = _now()
            c.execute("INSERT INTO calls(call_id, content_hash, card_hash, status, created_at, updated_at) "
                      "VALUES(?,?,?, 'recording', ?,?) ON CONFLICT(call_id) DO UPDATE SET "
                      "card_hash=excluded.card_hash", (call_id, content_hash, content_hash, now, now))

    def obligation_effect(self, *, key=None, obligation=None, any_state=False):
        """The confirmed (or, with any_state, any) `obl:` effect for a commitment key or a register row
        id (oldest first)."""
        for e in self.effects():
            if e["kind"] != "obligation" or (e["state"] != "confirmed" and not any_state):
                continue
            if (key and e["effect_id"] == f"obl:{key}") or (obligation and e["external_id"] == obligation):
                return {**e, "payload": json.loads(e["payload_json"])}
        return None

    def due_of(self, cmt):
        with self._conn() as c:
            row = c.execute("SELECT due_ts FROM commitments WHERE cmt=?", (cmt,)).fetchone()
        return row[0] if row else None

    def occurrences(self, call_id):
        """This call's earlier occurrences (asked or linked), for re-extraction (design §5)."""
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(
                "SELECT key, owner, action_type, operation, deliverable, quote, text, first_call_date, "
                "COALESCE(linked_cmt, cmt) AS cmt FROM commitments WHERE first_call=? ORDER BY rowid", (call_id,))]

    def _plan_page(self, c, effect, call_id, frozen, meta):
        if c.execute("SELECT 1 FROM card_items WHERE card_id=? LIMIT 1", (effect.effect_id,)).fetchone():
            raise ValueError(f"{effect.effect_id} already has items; a card's frozen items never change")
        self.plan(effect, call_id=call_id, conn=c)
        for f in frozen:
            c.execute("INSERT OR IGNORE INTO card_items VALUES (?,?,?,?,?,?,?)",
                      (effect.effect_id, f["q_n"], f["key"], json.dumps(f["options"]), f["suggested_n"],
                       int(bool(f.get("flagged"))), json.dumps(f.get("item"))))
            m = meta.get(f["key"]) or {}
            c.execute(f"INSERT OR IGNORE INTO commitments(key, cmt, state, {', '.join(_META)}) "
                      f"VALUES (?,?, 'asked', {', '.join('?' * len(_META))})",
                      (f["key"], "cmt_" + secrets.token_hex(6), *[_meta_value(m, k) for k in _META]))

    # --- cross-call linking (design §5) ------------------------------------------------------------

    def link_candidates(self, *, counterpart, deliverable, exclude_call, at):
        """Commitments from other calls with this normalized counterpart + deliverable that are open,
        or closed (done / dropped) less than 14 days before `at`. Oldest first."""
        cutoff = _parse(at) - CLOSED_WINDOW
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM commitments WHERE counterpart=? AND deliverable=? AND first_call IS NOT ? "
                "AND decision IS NOT 'same_as' ORDER BY rowid", (counterpart, deliverable, exclude_call)).fetchall()
        return [dict(r) for r in rows if not r["closed_at"] or _parse(r["closed_at"]) > cutoff]

    def link(self, key, cmt, *, call_id, meta):
        """An occurrence auto-linked to an existing commitment: recorded, never asked (design §5)."""
        with self._conn() as c:
            c.execute(f"INSERT OR IGNORE INTO commitments(key, cmt, state, decision, decision_src, decided_at, "
                      f"linked_cmt, {', '.join(_META)}) VALUES (?,?, 'linked', 'same_as', ?, ?, ?, "
                      f"{', '.join('?' * len(_META))})",
                      (key, "cmt_" + secrets.token_hex(6), f"auto:{call_id}", _now(), cmt,
                       *[_meta_value(meta, k) for k in _META]))

    def due_changes(self, cmt):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM due_changes WHERE cmt=? ORDER BY seq", (cmt,))]

    def due_pending_patch(self, cmt):
        with self._conn() as c:
            row = c.execute("SELECT due_pending_patch FROM commitments WHERE cmt=?", (cmt,)).fetchone()
        return row[0] if row else None

    def record_due_change(self, cmt, due_ts, due_source, from_call, task_due_ts=None, *, conn=None):
        """An immutable due_changes row with the next seq, plus what the commitment's state calls for
        (design §5 table). Older open patch/duenote effects for the commitment become obsolete, so a
        stale retry can never overwrite a newer date. Returns the seq."""
        if conn is None:
            with self._conn() as c:
                return self.record_due_change(cmt, due_ts, due_source, from_call, task_due_ts, conn=c)
        from .effects import Effect
        c = conn
        row = c.execute("SELECT key, decision, decision_src, owner FROM commitments WHERE cmt=?", (cmt,)).fetchone()
        key, decision, decision_src, owner = row
        task_due_ts = task_due_ts or due_ts
        seq = c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM due_changes WHERE cmt=?", (cmt,)).fetchone()[0]
        c.execute("INSERT INTO due_changes VALUES (?,?,?,?,?,?,?)",
                  (cmt, seq, due_ts, due_source, task_due_ts, from_call, _now()))
        c.execute("UPDATE commitments SET due_ts=?, due_source=?, task_due_ts=? WHERE cmt=?",
                  (due_ts, due_source, task_due_ts, cmt))
        c.execute("UPDATE effects SET state='obsolete' WHERE state IN ('planned', 'sent') AND kind IN "
                  "('patch', 'duenote') AND (effect_id LIKE ? OR effect_id LIKE ?)",
                  (f"patch:{cmt}:s%", f"duenote:{cmt}:s%"))
        base = {"cmt": cmt, "key": key, "seq": seq, "due_ts": task_due_ts, "due_source": due_source,
                "decision_src": decision_src}
        if decision == "assign":
            d = c.execute("SELECT payload_json, rerouted FROM effects WHERE effect_id=?", (f"dispatch:{cmt}",)).fetchone()
            seat = "gm" if not d or d[1] else json.loads(d[0])["seat"]   # follows the work if it went to gm
            self.plan(Effect(f"duenote:{cmt}:s{seq}", "duenote",
                             {**base, "to": seat, "dispatch": f"dispatch:{cmt}"}), call_id=from_call, conn=c)
        elif decision in ("take", "track"):
            if _patch_enabled():
                self.plan(Effect(f"patch:{cmt}:s{seq}", "patch", base), call_id=from_call, conn=c)
                c.execute("UPDATE commitments SET due_pending_patch=NULL WHERE cmt=?", (cmt,))
            else:
                c.execute("UPDATE commitments SET due_pending_patch=? WHERE cmt=?", (seq, cmt))
        return seq

    def record_result(self, cmt, text, *, now=None):
        """A seat's result for a dispatched (or otherwise finished) commitment: it is done (design §6)."""
        at = now or _now()
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO results VALUES (?,?,?)", (cmt, text, at))
            c.execute("UPDATE commitments SET state='done', closed_at=COALESCE(closed_at, ?) WHERE cmt=?", (at, cmt))

    def plan_retire(self, card_id, effect, *, call_id):
        """The retire intent and its undecided items marked `unreviewed`: one transaction."""
        with self._conn() as c:
            self.plan(effect, call_id=call_id, conn=c)
            c.execute("UPDATE commitments SET state='unreviewed' WHERE decision IS NULL AND state='asked' "
                      "AND key IN (SELECT key FROM card_items WHERE card_id=?)", (card_id,))

    def dispatched_without_result(self):
        """Commitment ids with a delivered dispatch and no recorded result yet."""
        with self._conn() as c:
            done = {r[0] for r in c.execute("SELECT cmt FROM results")}
            rows = c.execute("SELECT payload_json FROM effects WHERE kind='dispatch' AND state='confirmed' "
                             "ORDER BY rowid").fetchall()
        return [cmt for cmt in (json.loads(r[0]).get("cmt") for r in rows) if cmt and cmt not in done]

    @staticmethod
    def _cover(c, fps, src, lead, now):
        """The register rows one dispatch carried (issue #1027): {row id: fingerprint it was covered on}, the
        decision that sent it (card id, or prep:<lead>) and the job's lead row. Written in the decision's own
        transaction (_decide cover=), so a dispatch never exists without it. Every work a row was ever dispatched on
        stays covered (a row rewritten back to earlier work is still covered on it, codex #1030 r8)."""
        c.executemany("INSERT OR REPLACE INTO coverage (obligation_id, fp, decision_src, lead, covered_at)"
                      " VALUES (?,?,?,?,?)", [(i, fp, src, lead, now) for i, fp in fps.items() if fp])

    def cover(self, fps, src, lead):
        with self._conn() as c:
            self._cover(c, fps, src, lead, _now())

    def coverage(self):
        """{row id: {fp, src, lead, fps}} for every row a dispatch covered: the latest dispatch's fingerprint, source
        and lead, and `fps` = {every fingerprint the row was dispatched on: the decision that carried it}."""
        out = {}
        with self._conn() as c:
            for oid, fp, src, lead in c.execute("SELECT obligation_id, fp, decision_src, lead FROM coverage"
                                                " ORDER BY covered_at, rowid"):
                prev = out.get(oid, {}).get("fps", {})
                out[oid] = {"fp": fp, "src": src, "lead": lead, "fps": {**prev, fp: src}}
        return out

    def rewrite_seen(self, oid, fp):
        """A covered row's rewrite to `fp` was already undone from its old grouping decision (_not_covered)."""
        with self._conn() as c:
            return c.execute("SELECT 1 FROM coverage_rewrites WHERE obligation_id=? AND fp=?", (oid, fp)).fetchone() \
                is not None

    def mark_rewrite_seen(self, oid, fp):
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO coverage_rewrites (obligation_id, fp, seen_at) VALUES (?,?,?)",
                      (oid, fp, _now()))

    def rework_commitment(self, key, base_key):
        """A fresh commitment for a covered row's rewritten work (issue #1027): the old job used the row's own, so
        the new work gets one of its own, with the same owner/counterpart/due. Same key twice = one row."""
        with self._conn() as c:
            c.execute(f"INSERT OR IGNORE INTO commitments(key, cmt, state, {', '.join(_META)}) "
                      f"SELECT ?, ?, 'recorded', {', '.join(_META)} FROM commitments WHERE key=?",
                      (key, "cmt_" + secrets.token_hex(6), base_key))
        return self.known(key)

    def decided_by(self, src, keys, prefix):
        """The commitment among `keys` (or whose key starts with `prefix`) that decision `src` assigned, or None."""
        marks = ",".join("?" * len(keys)) or "NULL"
        with self._conn() as c:
            r = c.execute(f"SELECT key FROM commitments WHERE decision='assign' AND decision_src=? AND (key IN ({marks})"
                          f" OR substr(key, 1, ?)=?) ORDER BY rowid LIMIT 1", (src, *keys, len(prefix), prefix)).fetchone()
        return r[0] if r else None

    def _commitment(self, key):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT * FROM commitments WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None

    def _commitment_by_cmt(self, cmt):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT * FROM commitments WHERE cmt=?", (cmt,)).fetchone()
        return dict(row) if row else None

    def decision(self, key):
        return (self._commitment(key) or {}).get("decision")

    def item_state(self, key):
        return (self._commitment(key) or {}).get("state")

    def commitment_of(self, key):
        row = self._commitment(key) or {}
        return row.get("linked_cmt") or row.get("cmt")

    def apply_answers(self, card_id, *, status, answers):
        """Resolve each frozen item (explicit final answer > Q1 rule), then decide it: first applied
        answer wins per commitment, and its effect is planned in the same transaction."""
        if status not in _APPLIABLE:
            return "not_submitted"
        q1 = answers.get(1) or {}
        bulk = q1.get("option_n") if q1.get("final") else None
        with self._conn() as c:
            rows = c.execute("SELECT q_n, key, options_json, suggested_n, flagged, item_json FROM card_items "
                             "WHERE card_id=? ORDER BY q_n", (card_id,)).fetchall()
        for q_n, key, options_json, suggested_n, flagged, item_json in rows:
            options = json.loads(options_json)
            a = answers.get(q_n) or {}
            if a.get("final") and a.get("option_n"):
                action = options[int(a["option_n"]) - 1]
            elif bulk == 1 and not flagged:
                action = options[suggested_n - 1]
            elif bulk == 3:
                action = {"action": "drop"}
            else:
                with self._conn() as c:
                    c.execute("UPDATE commitments SET state='unreviewed' WHERE key=? AND decision IS NULL", (key,))
                continue
            self._decide(key, action, f"{card_id}#{q_n}", json.loads(item_json) if item_json else None)
        return "applied"

    def obsolete(self, effect_id):
        """A planned effect that must never go out now (its reason went away)."""
        with self._conn() as c:
            c.execute("UPDATE effects SET state='obsolete' WHERE effect_id=? AND state='planned'", (effect_id,))

    def _reopen_not_now(self, key, src, *, any_card=False):
        """Undo a "not_now" that card `src` itself recorded, so a later answer on that same (re-pushed)
        card decides afresh. With `any_card`, a "not_now" from an earlier card for the same row gives way too (a
        Yes on the row's new card after a hand reopen, #1030 r7). Any other decision stays."""
        with self._conn() as c:
            c.execute("UPDATE commitments SET decision=NULL, decision_src=NULL, decided_at=NULL, state='unreviewed' "
                      "WHERE key=? AND decision='not_now' AND (decision_src=? OR ?)", (key, src, int(any_card)))

    def _decide(self, key, action, src, item=None, *, cover=None):
        """`cover` = ({row id: fingerprint}, lead): the rows this decision's dispatch carries, recorded in the same
        transaction (issue #1027)."""
        from .effects import Effect
        kind = action["action"]
        now = _now()
        with self._conn() as c:
            cur = c.execute("UPDATE commitments SET decision=?, decision_src=?, decided_at=?, "
                            "state=CASE ? WHEN 'drop' THEN 'dropped' ELSE 'decided' END, "
                            "closed_at=CASE ? WHEN 'drop' THEN ? ELSE closed_at END "
                            "WHERE key=? AND decision IS NULL", (kind, src, now, kind, kind, now, key))
            if cur.rowcount != 1:
                return False
            if cover:
                self._cover(c, cover[0], src, cover[1], now)
            cmt, due_ts, due_source, task_due_ts, first_call = c.execute(
                "SELECT cmt, due_ts, due_source, task_due_ts, first_call FROM commitments WHERE key=?",
                (key,)).fetchone()
            if kind == "same_as":
                # Shaw said this item IS that commitment: link it and carry its due over as a change.
                c.execute("UPDATE commitments SET linked_cmt=? WHERE key=?", (action["cmt"], key))
                if due_ts:
                    old = c.execute("SELECT due_ts FROM commitments WHERE cmt=?", (action["cmt"],)).fetchone()
                    if old and old[0] != due_ts:
                        self.record_due_change(action["cmt"], due_ts, due_source, first_call, task_due_ts, conn=c)
                return True
            latest = c.execute("SELECT due_ts, due_source, task_due_ts FROM due_changes WHERE cmt=? "
                               "ORDER BY seq DESC LIMIT 1", (cmt,)).fetchone()
            if latest:  # a later call moved the date before Shaw decided: the latest seq is the date
                item = {**(item or {}), "due_ts": latest[0], "due_source": latest[1]}
                if kind == "track":
                    action = {**action, "chase_date": latest[2]}
            base = {"cmt": cmt, "key": key, "decision_src": src, "item": item}
            if action["action"] in ("take", "track"):
                self.plan(Effect(f"task:{cmt}", "task", {**base, **action}), call_id=None, conn=c)
            elif action["action"] == "assign":
                self.plan(Effect(f"dispatch:{cmt}", "dispatch", {**base, "seat": action["seat"],
                                                                  "agent_work": action["agent_work"],
                                                                  **({"route": True} if action.get("route") else {}),
                                                                  **({"obligation": action["obligation"]}
                                                                     if action.get("obligation") else {})}),
                          call_id=None, conn=c)
        return True

    def _dispatch_authorized(self, effect):
        p = effect.payload
        row = self._commitment(p.get("key")) if p.get("key") else None
        if row is None:
            with self._conn() as c:
                c.row_factory = sqlite3.Row
                r = c.execute("SELECT * FROM commitments WHERE cmt=?", (p.get("cmt"),)).fetchone()
            row = dict(r) if r else None
        return bool(row) and row["decision"] == "assign" and row["decision_src"] == p.get("decision_src") \
            and effect.effect_id == f"dispatch:{row['cmt']}"

    def effects(self):
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM effects ORDER BY rowid")]

    def _set_effect(self, effect_id, state, external_id=None):
        with self._conn() as c:
            c.execute("UPDATE effects SET state=?, external_id=COALESCE(?, external_id), "
                      "confirmed_at=CASE WHEN ?='confirmed' THEN ? ELSE confirmed_at END WHERE effect_id=?",
                      (state, external_id, state, _now(), effect_id))

    def run_pending(self, adapter):
        """Reconcile, then send. An effect already visible outside is confirmed, never re-sent.
        Each effect is tried on its own: a failure is recorded on its row and never blocks the rest.
        It is retried on the next sweep (not again in this one); after MAX_EFFECT_ATTEMPTS it is
        `failed` and skipped. A crash (SystemExit, KeyboardInterrupt) still propagates."""
        from .effects import Effect
        for row in [r for r in self.effects() if r["state"] in _OPEN]:
            if row["effect_id"] in self._failed_this_run:
                continue
            eff = Effect(row["effect_id"], row["kind"], json.loads(row["payload_json"]))
            try:
                self._run_one(eff, adapter)
            except Exception as e:
                self._effect_failed(eff.effect_id, e)

    def _run_one(self, eff, adapter):
        from .effects import CardGone, Dropped, Effect
        if eff.kind == "dispatch" and not self._dispatch_authorized(eff):
            self._set_effect(eff.effect_id, "refused")
            return
        if eff.kind == "dispatch":
            # The seat must be live right now (design §6 check 4). If not, no silent reroute: the same
            # dispatch goes to gm, asking gm to route it, and the effect records `rerouted`.
            from . import seats
            seat = eff.payload.get("seat")
            rerouted = seat if seat != "gm" and not seats.is_live(seat) else None
            with self._conn() as c:
                c.execute("UPDATE effects SET rerouted=? WHERE effect_id=?", (rerouted, eff.effect_id))
            if rerouted:
                eff = Effect(eff.effect_id, eff.kind, {**eff.payload, "seat": "gm", "rerouted_from": rerouted})
        if eff.kind == "obligation":
            # A register write, not an outside one: record() is idempotent by source_ref, so a crash
            # anywhere here re-records the same row on the next sweep.
            self._obligation_effect_id = eff.effect_id
            try:
                external = self._record_obligation(adapter.register_path, eff.payload)
            finally:
                self._obligation_effect_id = None
            self._set_effect(eff.effect_id, "confirmed", external)
            return
        found = adapter.find(eff)
        if found:
            self._release(eff)
            if eff.kind == "voiceq":
                self._voice_confirm(eff.effect_id, found)
            else:
                self._set_effect(eff.effect_id, "confirmed", found)
            return
        if eff.kind in ("repush", "remind"):
            # A reminder never re-pushes a card (gm msg_cfa1b79f) and an owed row never gets one (gm msg_d65b9593):
            # one still open from before never goes out.
            self._set_effect(eff.effect_id, "obsolete")
            return
        if eff.kind in self.defer_kinds:
            return                  # held for later in this sweep (voice questions: after calls are loaded)
        if eff.kind == "promises":
            from . import promise_push
            if promise_push.mode() != "live":
                self.obsolete(eff.effect_id)    # switched off (or back to shadow) while it waited: never sent
                return
        if eff.kind in ("offer", "remind", "voiceq", "promises") and getattr(adapter, "throttled", False) \
                and self._quiet():
            return                  # quiet hours hold an offer, reminder, voice question or call push; never a cap
        if eff.kind == "voiceq":
            eff = self._voice_prepare(eff)
            if eff is None:
                return              # every call in it went through meanwhile: nothing to ask
        if eff.kind == "card" and getattr(adapter, "throttled", False) and self._card_held(eff):
            return                  # stays planned, no attempt counted; a later sweep sends it
        self._release(eff)          # stamped before the write, so a lost ack still marks the card out
        self._set_effect(eff.effect_id, "sent")
        try:
            ext = adapter.send(eff)
        except Dropped:
            # The outside world refused because the reason went away (a repush whose card was answered
            # after the read). Drop it: the next sweep applies the answer. Not a failure, so no retry.
            self._set_effect(eff.effect_id, "dropped")
            return
        except CardGone:
            # The card can never be re-pushed (retired, closed elsewhere). Not a failure, so no retry;
            # file_register plans no further repush for it.
            self._set_effect(eff.effect_id, "gone")
            return
        if eff.kind == "voiceq":
            self._voice_confirm(eff.effect_id, ext)
        else:
            self._set_effect(eff.effect_id, "confirmed", ext)

    def _release(self, eff):
        if eff.kind == "card":
            with self._conn() as c:
                c.execute("UPDATE effects SET released_at=COALESCE(released_at, ?) WHERE effect_id=?",
                          (_throttle_now(), eff.effect_id))

    def _record_obligation(self, register, payload):
        from accountability import ledger as acct
        p = {k: v for k, v in payload.items() if k not in ("dispatch", "match_key", "any_person")}
        if payload.get("any_person") and not payload.get("match_key"):
            # No known counterpart: its own row. Text similarity across people merged different work
            # ("proposal to the landlord" / "to the investor"), and the neutral label shared by every
            # such row is never a match key.
            p["similar"] = False
        replace_person = False
        if payload.get("match_key"):
            earlier = self.obligation_effect(key=payload["match_key"], any_state=True)
            if earlier and earlier["state"] in _OPEN:
                # The row it restates is not on the register yet: retry next sweep, never a second row.
                raise RuntimeError(f"obl:{payload['match_key']} not recorded yet")
            p["match_id"] = earlier["external_id"] if earlier and earlier["state"] == "confirmed" else None
            target = acct.get(p["match_id"], path=register) if p["match_id"] else None
            if target is not None and target["status"] not in acct.MATCHABLE_STATUSES:
                return target["id"]       # it was settled meanwhile: record nothing (no second row or card)
            if target is None:
                p["offer"], p["owning_agent"] = None, None
            elif self._same_call_reingest(earlier):
                # This call is the authority for its own counterpart. A later ingest may correct
                # the name it stored. Other sources never get that (record() only fills the placeholder).
                replace_person = True
        p.pop("replace_person", None)
        p["event"] = acct.is_event(p.get("what"), p.get("by_when"))
        return acct.record(path=register, replace_person=replace_person, **p)["id"]

    def _effect_call_id(self, effect_id):
        with self._conn() as c:
            row = c.execute("SELECT call_id FROM effects WHERE effect_id=?", (effect_id,)).fetchone()
        return row[0] if row else None

    def _same_call_reingest(self, earlier):
        """True when the effect being recorded is a later ingest of the call that owns the row."""
        effect_id = getattr(self, "_obligation_effect_id", None)
        call_id = earlier.get("call_id") if earlier else None
        if not effect_id or not call_id or earlier.get("effect_id") == effect_id:
            return False
        if earlier.get("state") != "confirmed":
            return False
        return self._effect_call_id(effect_id) == call_id

    def _quiet(self):
        now = _tulum(_throttle_now())
        minute = now.hour * 60 + now.minute
        return minute >= QUIET_START_MIN or minute < QUIET_END_MIN

    def _card_held(self, eff):
        """True when a live card must wait: local quiet hours (22:00-07:30). A further page of a card
        revision that is already out (released or confirmed) is never held. No per-day count."""
        revision = eff.effect_id.rsplit(":p", 1)[0]
        with self._conn() as c:
            prefix = revision + ":p"
            out = c.execute("SELECT 1 FROM effects WHERE kind='card' AND substr(effect_id, 1, ?)=? "
                            "AND effect_id<>? AND COALESCE(released_at, confirmed_at) IS NOT NULL",
                            (len(prefix), prefix, eff.effect_id)).fetchone()
        if out:
            return False
        return self._quiet()

    def _effect_failed(self, effect_id, error):
        self._failed_this_run.add(effect_id)
        with self._conn() as c:
            c.execute("UPDATE effects SET attempts=attempts+1, last_error=?, "
                      "state=CASE WHEN attempts+1 >= ? THEN 'failed' ELSE state END WHERE effect_id=?",
                      (repr(error)[-500:], MAX_EFFECT_ATTEMPTS, effect_id))

    def gone_effects(self):
        """Repushes refused for good (the card was retired or closed elsewhere): their rows get no more
        reminders, so the sweep reports them for a look."""
        return [{"effect_id": r["effect_id"], "kind": r["kind"], "error": r["last_error"]}
                for r in self.effects() if r["state"] == "gone"]

    def failed_effects(self):
        return [{"effect_id": r["effect_id"], "kind": r["kind"], "attempts": r["attempts"], "error": r["last_error"]}
                for r in self.effects() if r["state"] == "failed"]

    # --- results notice (design §6) -------------------------------------------------------------------

    def results_due(self, now):
        """Plan one `results:<card>` notice to gm per card whose dispatches are all confirmed with a
        result each, or whose first dispatch is 48 h old (partial); a card with nothing dispatched but
        unreviewed items gets one too. Returns the newly planned ids."""
        from .effects import Effect
        now = _parse(now)
        planned = []
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            done = {r[0] for r in c.execute("SELECT effect_id FROM effects WHERE kind='results'")}
            results = {r[0] for r in c.execute("SELECT cmt FROM results")}
            dispatches = [dict(r) for r in c.execute("SELECT * FROM effects WHERE kind='dispatch'")]
            cards = [dict(r) for r in c.execute("SELECT * FROM effects WHERE kind='card'")]
            for card in cards:
                eid = f"results:{card['effect_id']}"
                if eid in done:
                    continue
                mine = [d for d in dispatches
                        if (json.loads(d["payload_json"]).get("decision_src") or "").startswith(card["effect_id"] + "#")]
                u = c.execute("SELECT COUNT(*) FROM card_items ci JOIN commitments cm ON cm.key=ci.key "
                              "WHERE ci.card_id=? AND cm.state='unreviewed'", (card["effect_id"],)).fetchone()[0]
                if not mine and not u:
                    continue
                cmts = [json.loads(d["payload_json"])["cmt"] for d in mine]
                k = sum(cm in results for cm in cmts)
                complete = k == len(mine) and all(d["state"] == "confirmed" for d in mine)
                if mine and not complete:
                    first = min(_parse(d["confirmed_at"] or d["created_at"]) for d in mine)
                    if now - first < timedelta(hours=48):
                        continue
                # Due changes waiting on the gated patch (design §5 table), for this card's commitments.
                p = c.execute("SELECT COUNT(DISTINCT cm.cmt) FROM card_items ci JOIN commitments cm "
                              "ON cm.key=ci.key OR cm.cmt=(SELECT linked_cmt FROM commitments WHERE key=ci.key) "
                              "WHERE ci.card_id=? AND cm.due_pending_patch IS NOT NULL",
                              (card["effect_id"],)).fetchone()[0]
                title = _call_title(c, card)
                body = (f"{title}: {k}/{len(mine)} done, unreviewed {u}, due_pending_patch {p}"
                        + ("" if complete else " (partial, 48 h)"))
                self.plan(Effect(eid, "results", {"to": "gm", "subject": f"Post-call results ready: {title}",
                                                  "body": body, "card": card["effect_id"]}),
                          call_id=card["call_id"], conn=c)
                planned.append(eid)
        return planned

    def call_status(self, call_id):
        with self._conn() as c:
            row = c.execute("SELECT status FROM calls WHERE call_id=?", (call_id,)).fetchone()
        return row[0] if row else None


def _parse(at):
    if isinstance(at, datetime):
        t = at
    else:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _decide_by_label():
    """24 h from now, on Shaw's clock: a voice question's Decide-by, fixed when it goes out."""
    import time

    from accountability import card_shape

    from . import sources
    try:
        tz = sources.shaw_location().get("tz") or _THROTTLE_TZ
    except (OSError, ValueError):
        tz = _THROTTLE_TZ
    return card_shape.when_label(time.time() + 86400, tz)


def _meta_value(meta, k):
    v = meta.get(k)
    return int(bool(v)) if k == "recurring" else v


def _patch_enabled():
    """Live reschedule patching waits on the owner's guarded-UPDATE fix (design §5, §7 step 6)."""
    return (os.environ.get("POSTCALL_RESCHEDULE_PATCH") or "").strip().lower() in ("1", "true", "on", "yes")


def _call_title(c, card):
    for (item_json,) in c.execute("SELECT item_json FROM card_items WHERE card_id=? ORDER BY q_n", (card["effect_id"],)):
        title = (json.loads(item_json) or {}).get("call_title") if item_json else None
        if title:
            return title
    return json.loads(card["payload_json"]).get("title") or card["effect_id"]
