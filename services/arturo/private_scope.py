"""private_scope.py — a turn or a call in one of the owner's PRIVATE apps (his Progress app) leaves no words behind.

A turn is PRIVATE when its host app is a private app (the page context says app="progress") OR it calls a private
app's tool (progress_*). A conversation or call is private from its first private turn on, and stays private.

What "private" means, on every path (relay text, relay call, native call), each with a test:
  S1  NOT IN THE SHARED STORES: no line in threads.db, the unified conversation log, voice memory, the
      voice-transcripts store, a call journal's words, the semantic-recall query log, or a fact/note extraction.
  S2  MEMORY ONLY: the conversation is kept in this process's memory (EphemeralThreads) so the next turn can follow
      on, for PRIVATE_TTL_S after its last turn (default 2 h), and is gone on a restart. It is never written to disk.
  S3  NO CROSS-APP RECALL: nothing private is offered to another conversation, app or call as context.
  S4  A CALL THAT TURNS PRIVATE MID-WAY stops writing at once; what it wrote before is removed at hang-up
      (thread_delete's purge functions).
Which apps and tools are private, and the TTL, are configuration (ARTURO_PRIVATE_APPS, ARTURO_PRIVATE_TOOL_PREFIXES,
ARTURO_PRIVATE_TTL_S), never a literal at a call site, so a later separation (another OS user with its own store)
changes config and the store behind EphemeralThreads, not the callers.
"""
import contextlib
import fcntl
import logging
import os
import shutil
import threading
import time

APPS_ENV = "ARTURO_PRIVATE_APPS"        # read by host_page.private_apps(), the one list
TOOL_PREFIXES_ENV = "ARTURO_PRIVATE_TOOL_PREFIXES"
TTL_ENV = "ARTURO_PRIVATE_TTL_S"
DEFAULT_TOOL_PREFIXES = "progress_"
DEFAULT_TTL_S = 2 * 3600.0
HISTORY_MAX = 40                     # turns kept per private conversation (the brain sees the last few)


def _csv(env, default):
    return tuple(x.strip() for x in (os.environ.get(env) or default).split(",") if x.strip())


def apps():
    from services.arturo import host_page
    return host_page.private_apps()


def tool_prefixes():
    return _csv(TOOL_PREFIXES_ENV, DEFAULT_TOOL_PREFIXES)


def ttl_s():
    try:
        v = float(os.environ.get(TTL_ENV) or DEFAULT_TTL_S)
    except ValueError:
        return DEFAULT_TTL_S
    return v if v > 0 and v == v and v != float("inf") else DEFAULT_TTL_S


def private_app(app):
    return isinstance(app, str) and app in apps()


def private_tool(name):
    return isinstance(name, str) and any(name.startswith(p) for p in tool_prefixes())


def private_context(ctx):
    """A text turn's context (or a call frame / host record) says the owner is in a private app."""
    if not isinstance(ctx, dict):
        return False
    host = ctx.get("host") if isinstance(ctx.get("host"), dict) else {}
    return private_app(ctx.get("app")) or private_app(host.get("app"))


class Registry:
    """Conversation / call ids that are private (S1-S4). An id stays private for ttl after its last touch; a private
    conversation that is touched again (a new turn) stays private. In memory: a restart forgets the ids, and the
    words were never written anywhere to be found again."""

    def __init__(self, clock=time.monotonic, ttl=None):
        self._clock, self._ttl = clock, ttl
        self._mu = threading.Lock()
        self._at = {}                    # id -> last touch
        self._why = {}                   # id -> "app" | "tool" (for a log line: never words)

    def _gc(self, now):
        ttl = self._ttl if self._ttl is not None else ttl_s()
        for k in [k for k, t in self._at.items() if now - t >= ttl]:
            self._at.pop(k, None)
            self._why.pop(k, None)

    def mark(self, cid, why):
        """Returns True when `cid` was not private before (the first private turn: the caller purges what the
        conversation already wrote, S4)."""
        if not cid:
            return False
        with self._mu:
            now = self._clock()
            self._gc(now)
            new = cid not in self._at
            self._at[cid] = now
            self._why.setdefault(cid, why)
            return new

    def has(self, cid):
        if not cid:
            return False
        with self._mu:
            self._gc(self._clock())
            if cid in self._at:
                self._at[cid] = self._clock()
                return True
            return False

    def why(self, cid):
        with self._mu:
            return self._why.get(cid)


class EphemeralThreads:
    """A private conversation's turns, in memory only (S2): enough for the next turn to follow on, dropped
    PRIVATE_TTL_S after the last turn, gone on restart. Same shape as thread_store's history rows."""

    def __init__(self, clock=time.monotonic, ttl=None, max_turns=HISTORY_MAX):
        self._clock, self._ttl, self._max = clock, ttl, max_turns
        self._mu = threading.Lock()
        self._rows = {}                  # id -> [{"role", "content", "ts"}]
        self._at = {}

    def _gc(self, now):
        ttl = self._ttl if self._ttl is not None else ttl_s()
        for k in [k for k, t in self._at.items() if now - t >= ttl]:
            self._at.pop(k, None)
            self._rows.pop(k, None)

    def append(self, cid, role, text):
        if not cid or not isinstance(text, str) or not text.strip():
            return
        with self._mu:
            now = self._clock()
            self._gc(now)
            rows = self._rows.setdefault(cid, [])
            rows.append({"role": role, "content": text, "ts": time.time()})
            del rows[:-self._max]
            self._at[cid] = now

    def history(self, cid, n=None):
        with self._mu:
            self._gc(self._clock())
            rows = list(self._rows.get(cid) or [])
        return rows if n is None else rows[-n:]

    def drop(self, cid):
        with self._mu:
            self._rows.pop(cid, None)
            self._at.pop(cid, None)

    def ids(self):
        with self._mu:
            self._gc(self._clock())
            return set(self._rows)


CONTENT_MAX = 300                    # arturo-proxy capture_mid_call_turns keeps this much of a message
SLACK_S = 2.0


def purge_turn(unified_path, live_path, cid, since, user_text=None, now=None):
    """S4 for one turn that turned private mid-way: remove what it already wrote to the shared stores - the unified
    log's lines of this conversation since the turn began (or, for an unstamped line, this turn's own words in that
    window) and the live-call file when it is this conversation's (or holds these words). Returns lines removed."""
    import json
    from pathlib import Path

    from services.arturo import thread_delete as _td
    since = (float(since) if since else (now or time.time()) - 600.0) - SLACK_S
    said = (user_text or "").strip()[:CONTENT_MAX]
    if len(said) < _td.MATCH_MIN:
        said = ""                    # "yes" is anyone's: an unstamped line or another call's live file is not ours
    removed = 0
    up = Path(unified_path)
    if up.exists():
        with _td._locked(up):
            keep = []
            for line in up.read_text().splitlines(keepends=True):
                try:
                    e = json.loads(line)
                except ValueError:
                    keep.append(line)
                    continue
                t = _td._epoch(e.get("ts")) if isinstance(e, dict) else None
                mine = isinstance(e, dict) and t is not None and t >= since and (
                    (cid and e.get("conversation_id") == cid)
                    or ("conversation_id" not in e and said and (e.get("content") or "").strip() == said))
                if mine:
                    removed += 1
                else:
                    keep.append(line)
            if removed:
                _td._replace(up, "".join(keep))
    lp = Path(live_path)
    try:
        live = json.loads(lp.read_text())
    except (OSError, ValueError):
        live = None
    if isinstance(live, dict):
        texts = {(t.get("text") or "").strip() for t in live.get("turns") or [] if isinstance(t, dict)}
        if (cid and live.get("conversation_id") == cid) or (said and said in texts):
            lp.unlink(missing_ok=True)
            removed += 1
    return removed


def purge_call(call_id, unified_path, trace_path, live_path, user_texts=(), recall_db=None):
    """S4 for a relay CALL that turned private mid-way: every line any of its turns wrote, by its call id stamp (the
    unified log, the call trace), the live-call file if it is this call's, and the recall-query rows its caller's own
    words made. Returns what was removed."""
    import json
    from pathlib import Path

    from services.arturo import thread_delete as _td
    if not call_id:
        return 0
    removed = 0
    for path in (Path(unified_path), Path(trace_path)):
        if not path.exists():
            continue
        with _td._locked(path):
            keep, n = [], 0
            for line in path.read_text().splitlines(keepends=True):
                try:
                    e = json.loads(line)
                except ValueError:
                    keep.append(line)
                    continue
                if isinstance(e, dict) and e.get("call_id") == call_id:
                    n += 1
                else:
                    keep.append(line)
            if n:
                _td._replace(path, "".join(keep))
                removed += n
    lp = Path(live_path)
    try:
        live = json.loads(lp.read_text())
    except (OSError, ValueError):
        live = None
    if isinstance(live, dict) and live.get("call_id") == call_id:
        lp.unlink(missing_ok=True)
        removed += 1
    texts = [t for t in user_texts or () if isinstance(t, str) and t.strip()]
    if texts and recall_db:
        removed += _td.purge_recall_queries(recall_db, {"messages": [{"role": "user", "content": t} for t in texts]})
    return removed


# ---- private CALLS across processes: an id-only marker -------------------------------------------------------------
# The native voice server, the relay and the gateway are separate processes; a call that is private in one must be
# private in the others (its journal, its gm digest, its card). They share this file: journal ids only, never words.
#   {"<journal id vc_client_<sha1(conv)[:12]> or a call id>": {"since": <epoch>, "why": "app"|"tool"}}
MARKER_ENV = "ARTURO_PRIVATE_CALLS_FILE"
MARKER_KEEP_S = 7 * 24 * 3600.0      # iOS can post call-ended days late (offline queue, retry)


def marker_path():
    p = os.environ.get(MARKER_ENV)
    if p:
        return p
    root = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    return os.path.join(root, "state", "arturo", "private-calls.json")


def journal_id(conversation_id):
    """The id a call's journal carries (relay_live_bridge.journal_call_id; the gateway computes the same)."""
    import hashlib
    return "vc_client_" + hashlib.sha1(str(conversation_id).encode()).hexdigest()[:12]


_MARKER_LOCK = threading.Lock()
_UNREADABLE = object()               # the file is there but could not be read now (EMFILE, permissions): transient
_CORRUPT = object()                  # the file was read but is not a marker
RECOVERED_KEY = "__unknown_before__"  # set when a corrupt marker was moved aside: older calls are UNKNOWN, not ordinary
LOCK_WAIT_S = 0.5                    # a writer never blocks longer than this (the gateway writes on its event loop)
_log = logging.getLogger("arturo.private_scope")
_ERR_AT = [0.0]


def _error(msg):
    """An ERROR line, at most once a minute (a broken marker would otherwise log on every turn). Never words."""
    now = time.monotonic()
    if now - _ERR_AT[0] >= 60.0:
        _ERR_AT[0] = now
        _log.error(msg)


@contextlib.contextmanager
def _marker_locked(path, wait_s=LOCK_WAIT_S):
    """The marker's cross-process lock (path + '.lock', fcntl), waited for at most wait_s (OSError past that)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    end = time.monotonic() + wait_s
    if not _MARKER_LOCK.acquire(timeout=wait_s):          # this process's other writers are bounded too
        raise OSError("private marker lock busy")
    try:
        with open(path + ".lock", "a") as fh:
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise OSError("private marker lock busy")
                    time.sleep(0.01)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        _MARKER_LOCK.release()


def _a_mark(v):
    """A marker entry is {"since": <finite epoch>, ...}; anything else makes the whole file corrupt (set aside)."""
    if not isinstance(v, dict):
        return False
    t = v.get("since")
    try:
        return isinstance(t, (int, float)) and not isinstance(t, bool) and abs(float(t)) < float("inf")
    except OverflowError:
        return False


def _read_marker(path):
    """{} for no file; _UNREADABLE when it could not be read now; _CORRUPT when it is not a marker. Logged."""
    import json
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        _error(f"PRIVATE-MARKER-UNREADABLE {type(e).__name__}: private status of calls is UNKNOWN (journals held)")
        return _UNREADABLE
    try:
        d = json.loads(raw.decode("utf-8"))   # bytes that are not UTF-8 are a corrupt marker too (ValueError)
    except (ValueError, RecursionError):
        d = None
    if not isinstance(d, dict) or not all(_a_mark(v) for v in d.values()):
        _error("PRIVATE-MARKER-CORRUPT: private status of calls is UNKNOWN until it is set aside (recover_corrupt)")
        return _CORRUPT
    return d


def _write_marker(path, d):
    import json
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)                     # a new marker replaces the old one only once it is written


def _set_aside(path, now):
    """A corrupt marker, under the lock: copied aside for a person FIRST (a failed copy raises and leaves it), and
    the fresh marker it is replaced with says every call from before is UNKNOWN (held, never stripped or sent)."""
    aside = f"{path}.corrupt-{int(now)}"
    try:
        shutil.copyfile(path, aside)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(aside)                  # a half copy (disk full) is not left behind, one per retry
        raise
    return aside, {RECOVERED_KEY: {"since": now, "why": "corrupt"}}


def recover_corrupt(path=None, now=None, wait_s=LOCK_WAIT_S):
    """A corrupt marker is repaired at once, without waiting for a call to be marked: set aside and replaced with
    one that holds only the calls started before now. Turns and calls from then on read their real state. True
    when it repaired one. Never raises."""
    path = path or marker_path()
    now = now or time.time()
    try:
        with _marker_locked(path, wait_s):
            if _read_marker(path) is not _CORRUPT:
                return False
            aside, fresh = _set_aside(path, now)
            _write_marker(path, fresh)
        _log.error(f"PRIVATE-MARKER-CORRUPT kept as {os.path.basename(aside)}; calls started before UNKNOWN")
        return True
    except (OSError, ValueError, TypeError):
        return False


def mark_calls(ids, why, path=None, now=None):
    """Mark call / journal ids private (idempotent; the first `since` stays). Never raises; False = NOT recorded
    (the caller must then treat the call as private itself and say so in its log). A marker that cannot be read now
    is never overwritten; a corrupt one is set aside (_set_aside) first. The recovery entry is never pruned: a call
    from before it stays unknown, then 'expired', never ordinary."""
    ids = [i for i in ids if isinstance(i, str) and i]
    if not ids:
        return False
    path = path or marker_path()
    now = now or time.time()
    try:
        with _marker_locked(path):
            old = _read_marker(path)
            if old is _UNREADABLE:
                return False
            aside = None
            if old is _CORRUPT:
                aside, old = _set_aside(path, now)
            d = {k: v for k, v in old.items()
                 if isinstance(v, dict) and (k == RECOVERED_KEY or now - float(v.get("since") or 0) < MARKER_KEEP_S)}
            for i in ids:
                d.setdefault(i, {"since": now, "why": why})
            _write_marker(path, d)
            if aside:
                _log.error(f"PRIVATE-MARKER-CORRUPT kept as {os.path.basename(aside)}; calls started before UNKNOWN")
        return True
    except (OSError, ValueError, TypeError):
        return False


MARK_RETRY_S, MARK_RETRY_FOR_S = 5.0, 24 * 3600.0
_SURE_MU = threading.Lock()
_PENDING = {}                        # (marker path, id) -> [why, monotonic first failure, log]: the ONE worker's queue
_WORKER = [None]


def _fresh(entry):
    """A marker entry another mark will not prune yet (a private conversation's own turn refreshes an old one)."""
    try:
        return isinstance(entry, dict) and time.time() - float(entry.get("since") or 0) < MARKER_KEEP_S
    except (TypeError, ValueError):
        return False


def mark_calls_sure(ids, why, log=None, tries=3):
    """mark_calls, retried; on a final failure an ERROR line (ids only) and the ids join the process's ONE retry
    worker (_retry_pass), so the miss is seen, never silent. Ids the marker already holds (a read, no lock), or ones
    already waiting for the worker, are not marked again inline (a private call marks on every turn). The caller's own
    process keeps the call private either way; only the OTHER processes could miss it."""
    ids = [i for i in ids if isinstance(i, str) and i]
    if not ids:
        return False
    path = marker_path()
    held = _read_marker(path)
    if isinstance(held, dict) and all(_fresh(held.get(i)) for i in ids):
        return True
    with _SURE_MU:
        if all((path, i) in _PENDING for i in ids):
            return False
    for n in range(tries):
        if mark_calls(ids, why, path=path):
            return True
        time.sleep(0.05 * (n + 1))
    if log is not None:
        log.error(f"PRIVATE-MARK-FAILED ids={ids} why={why}: retrying")
    with _SURE_MU:
        now = time.monotonic()
        for i in ids:
            _PENDING.setdefault((path, i), [why, now, log])
        if _WORKER[0] is None or not _WORKER[0].is_alive():
            _WORKER[0] = threading.Thread(target=_retry_worker, daemon=True, name="private-mark-retry")
            _WORKER[0].start()
    return False


def _retry_pass(now=None):
    """One pass of the retry worker: every pending id is tried again (one mark per reason), and an id waiting longer
    than MARK_RETRY_FOR_S is given up with an ERROR. Returns how many are still pending."""
    now = time.monotonic() if now is None else now
    with _SURE_MU:
        snap = {k: list(v) for k, v in _PENDING.items()}
    for k, (why, at, log) in list(snap.items()):
        if now - at >= MARK_RETRY_FOR_S:
            with _SURE_MU:
                _PENDING.pop(k, None)
            snap.pop(k)
            if log is not None:
                log.error(f"PRIVATE-MARK-GAVE-UP ids={[k[1]]}")
    groups = {}
    for (path, i), (why, _at, log) in snap.items():
        groups.setdefault((path, why), ([], log))[0].append(i)
    for (path, why), (ids, log) in groups.items():
        if mark_calls(ids, why, path=path):
            with _SURE_MU:
                for i in ids:
                    _PENDING.pop((path, i), None)
            if log is not None:
                log.info(f"PRIVATE-MARK retried ok ids={ids}")
    with _SURE_MU:
        return len(_PENDING)


def _retry_worker(sleep=time.sleep):
    """The process's one retry worker: a mark that failed is retried every MARK_RETRY_S until it lands, so another
    process never finalizes that call as ordinary once the marker reads again. Ends when nothing is pending."""
    while True:
        sleep(MARK_RETRY_S)
        if _retry_pass() == 0:
            with _SURE_MU:
                if not _PENDING:
                    _WORKER[0] = None
                    return


def call_state(ids, started=None, path=None):
    """'private' (an id is marked), 'ordinary', 'unknown' or 'expired'. Unknown: the marker cannot be read now, or
    this call (started at `started`) began before a corrupt marker was set aside, so its id may have been lost.
    Expired: such a call once MARKER_KEEP_S has passed; time running out is no evidence the call was ordinary, so it
    is finished with nothing sent. A caller that would SKIP a write treats anything but 'ordinary' as private; one
    that would DESTROY data (reduce a journal) holds instead. A corrupt marker is repaired here (recover_corrupt)."""
    path = path or marker_path()
    d = _read_marker(path)
    if d is _CORRUPT and recover_corrupt(path, wait_s=0.05):
        d = _read_marker(path)
    if d is _UNREADABLE or d is _CORRUPT:
        return "unknown"
    if any(isinstance(i, str) and i and i != RECOVERED_KEY and i in d for i in ids):
        return "private"
    rec = d.get(RECOVERED_KEY)
    if isinstance(rec, dict) and started is not None:
        # Only a call that STARTED before the recovery (its id may have been in the lost file). A caller with no start
        # time (a turn, a webhook) is ordinary: nothing it does destroys, and the words it keeps are its own.
        try:
            since = float(rec.get("since") or 0)
            if float(started) <= since:
                return "unknown" if time.time() - since < MARKER_KEEP_S else "expired"
        except (TypeError, ValueError):
            return "unknown"
    return "ordinary"


def call_marked(ids, path=None):
    """True when any id is marked, or when that cannot be known (fail closed for a write that would be skipped)."""
    return call_state(ids, path=path) != "ordinary"


_TOKEN_MAX = 64
# A private call's report keeps only what is KNOWN to be telemetry, by key (an allowlist; anything else goes, even a
# single word, a number or a flag: "mood": "anxious", "weight": 82.4, "took_it": true are the caller's words).
REPORT_TOKEN_KEYS = frozenset({"conversation_id", "call_id", "thread_id", "task_id", "name", "tool", "model",
                               "live_model", "close_reason", "start", "decision", "error", "outcome", "status",
                               "principal", "device", "mode", "why", "kind", "source", "chat", "brain", "runtime",
                               "guard"})
REPORT_NUMBER_SUFFIXES = ("_s", "_ms", "_usd", "_tokens", "_frames", "_hits", "_count", "_at", "_n")
REPORT_NUMBER_KEYS = frozenset({"frames", "stalls", "forced_barges", "feed_sent", "budget"})
REPORT_FLAG_KEYS = frozenset({"ok", "private", "backend_rejected", "backend_fallback", "no_input", "dup", "short",
                              "reread", "started", "ended"})


def _keep_scalar(key, v):
    if v is None:
        return True
    if isinstance(v, bool):
        return key in REPORT_FLAG_KEYS
    if isinstance(v, (int, float)):
        return key in REPORT_NUMBER_KEYS or key.endswith(REPORT_NUMBER_SUFFIXES)
    if isinstance(v, str):
        return key in REPORT_TOKEN_KEYS and len(v) <= _TOKEN_MAX and not any(c.isspace() for c in v)
    return False


def strip_words(obj, key=""):
    """A private call's report with only known telemetry left (ids, timings, counts, known flags), by key; a dict or
    list that is left empty goes too. For a private call's report (S1)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, (dict, list, tuple)):
                v = strip_words(v, str(k))
                if v:
                    out[k] = v
            elif _keep_scalar(str(k), v):
                out[k] = v
        return out
    if isinstance(obj, (list, tuple)):
        out = []
        for v in obj:
            if isinstance(v, (dict, list, tuple)):
                v = strip_words(v, key)
                if v:
                    out.append(v)
            elif v is not None and _keep_scalar(key, v):
                out.append(v)
        return out
    return obj if _keep_scalar(key, obj) else None
