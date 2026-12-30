"""Quotes as first-class records (plan step 2): the sidecar store $ORCHESTRA_DIR/state/brain/quotes.db.

A quote is one turn somebody said or typed, kept word for word with where it came from: a CLI user turn, a voice
turn (both sides), or a recording segment. facts.db, the ingest and the brain's write paths are not touched;
dropping this file is the rollback. Nothing in a live path reads it yet (step 4/7 serves it).

BINDING RULE for every reader of this store (the gate ruling after step 2): a quote whose speaker_how is
'by-elimination' (a CLI turn or a session-lost day row) is never presented as the operator's verbatim words. The
transcripts cannot prove who typed a turn, and machine text can still pass every rule, so such a quote is at most
"a turn in the operator's session" and its machine_suspect score (quote_scores) travels with it. It ranks below
voice quotes and recording quotes with a named speaker, whose speakers come from the source itself.

Tables
  conversations  one row per CLI session, session-lost CLI day, voice thread/conversation, or recording.
  quotes         one row per turn. Provenance never changes (C2): SQLite triggers refuse an UPDATE of any
                 provenance column and refuse every DELETE. `speaker` and `speaker_how` are the only mutable
                 columns, and they change only through `speaker_map`; every change lands in `speaker_history`.
  speaker_map    per recording and label: who that label is, and how we know. A generic label
                 (`Unknown Speaker N`, `SPEAKER_N`) is refused unless how='manual' (a person said so).
  speaker_history  append-only log of every speaker change on a quote.
  checkpoints    per-source sync marks (what quotes_sync has already read).

Stable ids (C1): quote_id = sha256(source 0x1F source_ref 0x1F turn_key), hex. Where the text is part of the key
(cli-day, and voice log rows without a message id) it is hashed through key_text: text_norm with redaction
placeholders folded, so a source scrubbed after a sync keeps the id it had. One key function per source
below (key_cli, key_cli_day, key_voice_thread, key_voice_log, key_recording); the same input always gives the
same id, so a re-run inserts nothing (INSERT OR IGNORE).
"""
import datetime as _dt
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

SOURCES = ("cli", "cli-day", "voice", "recording")

# The generic-label rule (C2), as the spec writes it: ^(Unknown Speaker|SPEAKER_)\s*\d+$. ASCII digits and ASCII
# whitespace only, matched in full, so the Python check and the SQL trigger below agree on every input.
GENERIC_RE = re.compile(r"(Unknown Speaker|SPEAKER_)[ \t\n\v\f\r]*[0-9]+")
_WS = "char(32, 9, 10, 11, 12, 13)"
_REST = ("(CASE WHEN {col} GLOB 'Unknown Speaker*' THEN ltrim(substr({col}, 16), " + _WS + ") "
         "WHEN {col} GLOB 'SPEAKER_*' THEN ltrim(substr({col}, 9), " + _WS + ") END)")
SQL_IS_GENERIC = "COALESCE((" + _REST + " GLOB '[0-9]*' AND NOT " + _REST + " GLOB '*[^0-9]*'), 0)"


def is_generic(label):
    return bool(label) and GENERIC_RE.fullmatch(label) is not None


# --- C1: normalisation and keys -----------------------------------------------------------------------------

_FOLD = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"', "\u00ab": '"', "\u00bb": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-"})


def text_norm(text):
    """Whitespace runs collapsed to one space (ends trimmed), curly quotes and dashes folded; case kept."""
    return " ".join((text or "").translate(_FOLD).split())


def norm_hash(text):
    return hashlib.sha256(text_norm(text).encode("utf-8")).hexdigest()


# Redaction placeholders: ours ([REDACTED:<kind>]), the fleet redactor's (<REDACTED>) and the older
# "[redacted: ...]" form. A source can be scrubbed AFTER a sync (a secret replaced by <REDACTED> in place); every
# hash that keys or de-dups a turn folds a run of placeholders to one token, so the scrubbed copy keeps its id.
_PLACEHOLDERS = re.compile(r"(?:\[REDACTED:[A-Za-z0-9_-]+\]|<REDACTED>|\[redacted[^\]\n]{0,60}\])+", re.IGNORECASE)


def key_text(text):
    """text_norm with every run of redaction placeholders folded to one '<REDACTED>'."""
    return text_norm(_PLACEHOLDERS.sub("<REDACTED>", text or ""))


def key_hash(text):
    """The hash text-keyed ids and de-dup use: norm_hash of key_text (equal to norm_hash with no placeholder)."""
    return hashlib.sha256(key_text(text).encode("utf-8")).hexdigest()


def quote_id(source, source_ref, turn_key):
    return hashlib.sha256("\x1f".join((str(source), str(source_ref), str(turn_key))).encode("utf-8")).hexdigest()


def iso_utc(value):
    """A timestamp (epoch seconds, or ISO with Z / an offset / none = UTC) as 'YYYY-MM-DDTHH:MM:SS.mmmZ' UTC."""
    if isinstance(value, (int, float)):
        d = _dt.datetime.fromtimestamp(float(value), tz=_dt.timezone.utc)
    else:
        s = str(value).strip()
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        m = re.match(r"^(.*T\d\d:\d\d:\d\d)\.(\d+)(.*)$", s)
        if m:                                     # fromisoformat before 3.11 wants exactly 3 or 6 digits
            s = f"{m.group(1)}.{(m.group(2) + '000000')[:6]}{m.group(3)}"
        d = _dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        d = d.astimezone(_dt.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def epoch(iso):
    """Seconds since the epoch for an iso_utc() string."""
    return _dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=_dt.timezone.utc).timestamp()


def key_cli(session_id, uuid):
    """CLI transcript turn: source_ref = sessionId, turn_key = message uuid."""
    return ("cli", str(session_id), str(uuid))


def key_cli_day(agent, day, ts, text):
    """Session-lost CLI turn from a dream day file: `<agent>:<YYYY-MM-DD>`, `<ts ISO>:<sha256(text_norm)[:16]>`."""
    return ("cli-day", f"{agent}:{day}", f"{iso_utc(ts)}:{key_hash(text)[:16]}")


def key_voice_thread(thread_id, seq):
    """threads.db turn: source_ref = thread id, turn_key = seq."""
    return ("voice", str(thread_id), str(int(seq)))


def key_voice_log(conversation_id, channel, ts, message_id, role, text):
    """Unified-log row: conversation_id else `<channel>:<UTC day>`; message_id else `<ts ISO>:<role>:<hash16>`."""
    iso = iso_utc(ts)
    ref = conversation_id or f"{channel}:{iso[:10]}"
    key = message_id or f"{iso}:{role}:{key_hash(text)[:16]}"
    return ("voice", str(ref), str(key))


def key_recording(recording_id, index, start):
    """Recording segment: source_ref = meta.recording_id, turn_key = `<segment index>:<start in ms>`."""
    return ("recording", str(recording_id), f"{int(index)}:{int(round(float(start or 0) * 1000))}")


def conv_id_for(key_source, source_ref):
    return f"{key_source}:{source_ref}"


# --- schema -------------------------------------------------------------------------------------------------

_IMMUTABLE = ("n", "quote_id", "source", "turn_key", "conv_id", "seq", "ts", "text", "text_norm_hash", "locator",
              "speaker_raw", "pasted", "meta")
_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_MAP_FOR_NEW = ("FROM speaker_map m JOIN conversations c ON c.source = 'recording' AND c.source_ref = m.recording_id "
                "WHERE c.conv_id = NEW.conv_id AND m.label = NEW.speaker_raw")

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS checkpoints (source TEXT NOT NULL, key TEXT NOT NULL, sig TEXT NOT NULL, "
    "PRIMARY KEY (source, key))",
    "CREATE TABLE IF NOT EXISTS conversations (conv_id TEXT PRIMARY KEY, source TEXT NOT NULL, "
    "source_ref TEXT NOT NULL, title TEXT, started_at TEXT, ended_at TEXT, project TEXT, company TEXT, "
    "link_how TEXT, session_lost INTEGER NOT NULL DEFAULT 0, meta TEXT NOT NULL DEFAULT '{}')",
    "CREATE INDEX IF NOT EXISTS idx_conv_ref ON conversations(source, source_ref)",
    "CREATE TABLE IF NOT EXISTS quotes (n INTEGER PRIMARY KEY AUTOINCREMENT, quote_id TEXT NOT NULL UNIQUE, "
    "source TEXT NOT NULL, turn_key TEXT NOT NULL, conv_id TEXT NOT NULL, seq INTEGER, ts TEXT, speaker TEXT, "
    "speaker_raw TEXT, speaker_how TEXT NOT NULL, text TEXT NOT NULL, text_norm_hash TEXT NOT NULL, "
    "locator TEXT NOT NULL, pasted INTEGER NOT NULL DEFAULT 0, project TEXT, company TEXT, "
    "meta TEXT NOT NULL DEFAULT '{}')",
    "CREATE INDEX IF NOT EXISTS idx_quotes_conv ON quotes(conv_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_quotes_hash ON quotes(text_norm_hash)",
    "CREATE INDEX IF NOT EXISTS idx_quotes_key ON quotes(source, turn_key)",
    "CREATE TABLE IF NOT EXISTS speaker_map (recording_id TEXT NOT NULL, label TEXT NOT NULL, speaker TEXT, "
    "how TEXT NOT NULL, mapped_at TEXT NOT NULL, PRIMARY KEY (recording_id, label))",
    "CREATE TABLE IF NOT EXISTS speaker_history (id INTEGER PRIMARY KEY AUTOINCREMENT, quote_id TEXT NOT NULL, "
    "old_speaker TEXT, new_speaker TEXT, old_how TEXT, new_how TEXT, changed_at TEXT NOT NULL)",
    # round 2, mutable side tables (never part of a quote's provenance):
    #   quote_scores  machine_suspect per by-elimination quote, rescored on every sync (quotes_score)
    #   text_convs / text_days / prefix_convs  the conversations and UTC days a long text (or its 60-char
    #                 prefix) appeared in: the template rule's corpus-wide counts
    #   conv_text_turns  which turns of one conversation share a long text (template-repeat)
    #   quote_near    a kept quote's max cosine to the machine corpus, when >= the soft threshold (quotes_near)
    #   scan_cache    what each transcript file yielded, by file signature (quotes_sources.ScanCache)
    #   cli_seen      every transcript user turn seen, skipped ones included: the cli-day horizon and de-dup
    "CREATE TABLE IF NOT EXISTS quote_scores (quote_id TEXT PRIMARY KEY, machine_suspect REAL NOT NULL, "
    "rules TEXT NOT NULL, scored_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS text_convs (text_hash TEXT NOT NULL, conv_id TEXT NOT NULL, "
    "PRIMARY KEY (text_hash, conv_id)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS text_days (text_hash TEXT NOT NULL, day TEXT NOT NULL, "
    "PRIMARY KEY (text_hash, day)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS prefix_convs (prefix_hash TEXT NOT NULL, conv_id TEXT NOT NULL, "
    "PRIMARY KEY (prefix_hash, conv_id)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS conv_text_turns (conv_id TEXT NOT NULL, text_hash TEXT NOT NULL, "
    "quote_id TEXT NOT NULL, PRIMARY KEY (conv_id, text_hash, quote_id)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS quote_near (quote_id TEXT PRIMARY KEY, max_cos REAL NOT NULL, ref_hash TEXT, "
    "ref_locator TEXT)",
    "CREATE TABLE IF NOT EXISTS scan_cache (path TEXT PRIMARY KEY, sig TEXT NOT NULL, rules_key TEXT NOT NULL, "
    "payload BLOB NOT NULL)",
    "CREATE TABLE IF NOT EXISTS cli_seen (uuid TEXT PRIMARY KEY, raw_hash TEXT, ts TEXT, skipped INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_cli_seen_hash ON cli_seen(raw_hash)",
    # C2: provenance is immutable, quotes are never deleted
    f"CREATE TRIGGER IF NOT EXISTS quotes_immutable BEFORE UPDATE OF {', '.join(_IMMUTABLE)} ON quotes BEGIN "
    "SELECT RAISE(ABORT, 'quotes: immutable column, provenance never changes'); END",
    "CREATE TRIGGER IF NOT EXISTS quotes_no_delete BEFORE DELETE ON quotes BEGIN "
    "SELECT RAISE(ABORT, 'quotes: append-only, DELETE refused'); END",
    # a generic label never arrives with a speaker; a recording's speaker only ever comes from speaker_map
    "CREATE TRIGGER IF NOT EXISTS quotes_insert_speaker BEFORE INSERT ON quotes BEGIN SELECT CASE "
    f"WHEN NEW.speaker IS NOT NULL AND {SQL_IS_GENERIC.format(col='NEW.speaker_raw')} "
    "THEN RAISE(ABORT, 'quotes: a generic label never gets a speaker by inference') "
    "WHEN NEW.source = 'recording' AND NEW.speaker IS NOT NULL "
    "THEN RAISE(ABORT, 'quotes: a recording speaker is set only through speaker_map') END; END",
    # speaker / speaker_how change only to what speaker_map says for this recording and label
    "CREATE TRIGGER IF NOT EXISTS quotes_speaker_via_map BEFORE UPDATE OF speaker, speaker_how ON quotes "
    f"WHEN NOT EXISTS (SELECT 1 {_MAP_FOR_NEW} AND m.speaker IS NEW.speaker AND m.how = NEW.speaker_how) BEGIN "
    "SELECT RAISE(ABORT, 'quotes: speaker changes only through speaker_map'); END",
    "CREATE TRIGGER IF NOT EXISTS quotes_speaker_history AFTER UPDATE OF speaker, speaker_how ON quotes "
    "WHEN OLD.speaker IS NOT NEW.speaker OR OLD.speaker_how IS NOT NEW.speaker_how BEGIN "
    "INSERT INTO speaker_history(quote_id, old_speaker, new_speaker, old_how, new_how, changed_at) "
    f"VALUES (NEW.quote_id, OLD.speaker, NEW.speaker, OLD.speaker_how, NEW.speaker_how, {_NOW}); END",
    # a recording turn that arrives after its label was mapped takes the mapping (and leaves history)
    "CREATE TRIGGER IF NOT EXISTS quotes_take_map AFTER INSERT ON quotes WHEN NEW.source = 'recording' "
    f"AND EXISTS (SELECT 1 {_MAP_FOR_NEW}) BEGIN "
    f"UPDATE quotes SET speaker = (SELECT m.speaker {_MAP_FOR_NEW}), "
    f"speaker_how = (SELECT m.how {_MAP_FOR_NEW}) WHERE n = NEW.n; END",
    # speaker_map: generic labels only by a person; never deleted; every change flows to the quotes
    "CREATE TRIGGER IF NOT EXISTS speaker_map_generic_ins BEFORE INSERT ON speaker_map "
    f"WHEN {SQL_IS_GENERIC.format(col='NEW.label')} AND NEW.how IS NOT 'manual' BEGIN "
    "SELECT RAISE(ABORT, 'speaker_map: a generic label is mapped only manually'); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_map_generic_upd BEFORE UPDATE ON speaker_map "
    f"WHEN {SQL_IS_GENERIC.format(col='NEW.label')} AND NEW.how IS NOT 'manual' BEGIN "
    "SELECT RAISE(ABORT, 'speaker_map: a generic label is mapped only manually'); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_map_no_delete BEFORE DELETE ON speaker_map BEGIN "
    "SELECT RAISE(ABORT, 'speaker_map: append-only, DELETE refused (remap instead)'); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_map_apply_ins AFTER INSERT ON speaker_map BEGIN "
    "UPDATE quotes SET speaker = NEW.speaker, speaker_how = NEW.how WHERE conv_id IN (SELECT conv_id FROM "
    "conversations WHERE source = 'recording' AND source_ref = NEW.recording_id) AND speaker_raw = NEW.label "
    "AND (speaker IS NOT NEW.speaker OR speaker_how IS NOT NEW.how); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_map_apply_upd AFTER UPDATE ON speaker_map BEGIN "
    "UPDATE quotes SET speaker = NEW.speaker, speaker_how = NEW.how WHERE conv_id IN (SELECT conv_id FROM "
    "conversations WHERE source = 'recording' AND source_ref = NEW.recording_id) AND speaker_raw = NEW.label "
    "AND (speaker IS NOT NEW.speaker OR speaker_how IS NOT NEW.how); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_history_no_update BEFORE UPDATE ON speaker_history BEGIN "
    "SELECT RAISE(ABORT, 'speaker_history: append-only, UPDATE refused'); END",
    "CREATE TRIGGER IF NOT EXISTS speaker_history_no_delete BEFORE DELETE ON speaker_history BEGIN "
    "SELECT RAISE(ABORT, 'speaker_history: append-only, DELETE refused'); END",
)


def orchestra_dir():
    return Path(os.environ.get("ORCHESTRA_DIR", str(_REPO_ROOT)))


def default_db_path():
    return str(orchestra_dir() / "state" / "brain" / "quotes.db")


def open_db(path=None):
    path = path or default_db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    with con:
        for s in SCHEMA:
            con.execute(s)
        cols = {r[1] for r in con.execute("PRAGMA table_info(quote_near)")}
        if "ref_locator" not in cols:                     # a store made before round 6
            con.execute("ALTER TABLE quote_near ADD COLUMN ref_locator TEXT")
    return con


def open_ro(path=None):
    path = path or default_db_path()
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    con.execute("PRAGMA query_only=ON")
    return con


# --- writes (quotes_sync is the only writer) ----------------------------------------------------------------

def _json(v):
    return json.dumps(v or {}, sort_keys=True, ensure_ascii=False)


def add_conversation(con, conv):
    """Insert the conversation if it is new. Returns True when a row was added."""
    cur = con.execute(
        "INSERT OR IGNORE INTO conversations(conv_id, source, source_ref, title, started_at, ended_at, project, "
        "company, link_how, session_lost, meta) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conv["conv_id"], conv["source"], conv["source_ref"], conv.get("title"), conv.get("started_at"),
         conv.get("ended_at"), conv.get("project"), conv.get("company"), conv.get("link_how"),
         int(bool(conv.get("session_lost"))), _json(conv.get("meta"))))
    return cur.rowcount == 1


def widen_bounds(con, conv_id, first_ts, last_ts):
    """started_at / ended_at grow to cover the turns seen; unchanged bounds write nothing."""
    con.execute("UPDATE conversations SET started_at = ? WHERE conv_id = ? AND (started_at IS NULL OR started_at > ?)",
                (first_ts, conv_id, first_ts))
    con.execute("UPDATE conversations SET ended_at = ? WHERE conv_id = ? AND (ended_at IS NULL OR ended_at < ?)",
                (last_ts, conv_id, last_ts))


def set_link(con, conv_id, project, company, how):
    """Record a conversation's project/company link and pass it to its quotes. Writes only what differs."""
    con.execute("UPDATE conversations SET project = ?, company = ?, link_how = ? WHERE conv_id = ? AND "
                "(project IS NOT ? OR company IS NOT ? OR link_how IS NOT ?)",
                (project, company, how, conv_id, project, company, how))
    con.execute("UPDATE quotes SET project = ?, company = ? WHERE conv_id = ? AND (project IS NOT ? OR company IS NOT ?)",
                (project, company, conv_id, project, company))


def add_quote(con, q):
    """INSERT OR IGNORE one quote (the id is stable, so a re-run adds nothing). Returns True when added."""
    cur = con.execute(
        "INSERT OR IGNORE INTO quotes(quote_id, source, turn_key, conv_id, seq, ts, speaker, speaker_raw, "
        "speaker_how, text, text_norm_hash, locator, pasted, project, company, meta) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (q["quote_id"], q["source"], q["turn_key"], q["conv_id"], q.get("seq"), q.get("ts"), q.get("speaker"),
         q.get("speaker_raw"), q.get("speaker_how") or "unattributed", q["text"], norm_hash(q["text"]),
         q["locator"], int(bool(q.get("pasted"))), q.get("project"), q.get("company"), _json(q.get("meta"))))
    return cur.rowcount == 1


def map_speaker(con, recording_id, label, speaker, how):
    """Say who a recording's label is. The quotes follow through the speaker_map triggers, with history.

    Refuses (ValueError) to name a generic label unless how='manual'. Never replaces a manual mapping with an
    automatic one. Returns True when the mapping changed."""
    if is_generic(label) and how != "manual":
        raise ValueError(f"refusing to infer a speaker for generic label {label!r} (only how='manual' may)")
    old = con.execute("SELECT speaker, how FROM speaker_map WHERE recording_id = ? AND label = ?",
                      (recording_id, label)).fetchone()
    if old is not None:
        if old == (speaker, how) or (old[1] == "manual" and how != "manual"):
            return False
        con.execute(f"UPDATE speaker_map SET speaker = ?, how = ?, mapped_at = {_NOW} "
                    "WHERE recording_id = ? AND label = ?", (speaker, how, recording_id, label))
        return True
    con.execute(f"INSERT INTO speaker_map(recording_id, label, speaker, how, mapped_at) VALUES (?, ?, ?, ?, {_NOW})",
                (recording_id, label, speaker, how))
    return True


# --- read API (not wired into any live path) ----------------------------------------------------------------

_COLS = ("quote_id", "source", "conv_id", "seq", "ts", "speaker", "speaker_raw", "speaker_how", "text",
         "text_norm_hash", "locator", "pasted", "project", "company", "meta")


def _row(r):
    d = dict(zip(_COLS, r))
    d["meta"] = json.loads(d["meta"] or "{}")
    return d


def for_conversation(conv_id, db_path=None):
    """Every quote of one conversation, in source order."""
    db_path = db_path or default_db_path()
    if not os.path.exists(db_path):
        return []
    con = open_ro(db_path)
    try:
        return [_row(r) for r in con.execute(f"SELECT {', '.join(_COLS)} FROM quotes WHERE conv_id = ? "
                                             "ORDER BY seq, n", (conv_id,))]
    finally:
        con.close()


def get_quotes(quote_ids, db_path=None):
    """The quotes with these ids, in the order given (unknown ids are left out)."""
    db_path = db_path or default_db_path()
    if not quote_ids or not os.path.exists(db_path):
        return []
    con = open_ro(db_path)
    try:
        found = {}
        ids = list(quote_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in con.execute(f"SELECT {', '.join(_COLS)} FROM quotes WHERE quote_id IN "
                                 f"({', '.join('?' * len(chunk))})", chunk):
                found[r[0]] = _row(r)
        return [found[q] for q in ids if q in found]
    finally:
        con.close()


def search(query, k=10, db_path=None, index_path=None, embed=None, max_suspect=None):
    """The k quotes that best match `query`: FTS5 bm25 and MiniLM vectors from quotes_index.db, rank-fused the
    way facts_index does it. [] while the index is missing or still being built.

    max_suspect: leave out quotes whose machine_suspect (quote_scores) is above it. Quotes with no score (not
    by elimination: voice, recordings) are never left out by it."""
    from services.arturo import quotes_index  # noqa: PLC0415 — numpy/fastembed only when a search runs
    if max_suspect is None:
        return get_quotes(quotes_index.search_ids(query, k=k, index_path=index_path, embed=embed), db_path)
    ids = quotes_index.search_ids(query, k=k * 4, index_path=index_path, embed=embed)
    if not ids:
        return []
    con = open_ro(db_path)
    try:
        high = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            high.update(r[0] for r in con.execute(
                f"SELECT quote_id FROM quote_scores WHERE machine_suspect > ? AND quote_id IN "
                f"({', '.join('?' * len(chunk))})", [max_suspect] + chunk))
    finally:
        con.close()
    return get_quotes([q for q in ids if q not in high][:k], db_path)
