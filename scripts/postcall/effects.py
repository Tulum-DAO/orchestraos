"""External writes go through one interface (design §7): live, shadow or test.

An adapter is the outside world as the ledger sees it: send(effect) performs the write and returns
an external id; find(effect) looks the write up by its deterministic effect id (any status), so
recovery can tell "landed but unrecorded" from "never landed"."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Effect:
    effect_id: str
    kind: str
    payload: dict = field(default_factory=dict, compare=False)


class Dropped(Exception):
    """The write was refused because its reason went away. Complete the effect as dropped; do not retry."""


class CardGone(Exception):
    """The card can never be re-pushed (retired, closed elsewhere, expired). The effect ends as gone and
    no later sweep plans another repush for that card."""


class Recorder:
    """Test adapter: an in-memory outside world. Touches nothing outside the process."""

    def __init__(self):
        import os
        self.sent = []
        # The register this mode writes (DESIGN_postcall-register-switch.md): never the live one.
        self.register_path = os.path.join(state_dir(), "test", "obligations.db")

    def send(self, effect):
        self.sent.append(effect)
        return f"ext-{len(self.sent)}"

    def find(self, effect):
        for n, e in enumerate(self.sent, 1):
            if e.effect_id == effect.effect_id:
                return f"ext-{n}"
        return None

    def card_answers(self, external_id):
        return "pending", {}

    def request_answer(self, external_id):
        return "pending", None

    def voice_answers(self, qid):
        """(status, {question n: {option_n, answer_text, final}}) for a voice questionnaire. Tests set
        self.voice[qid]; nobody answers otherwise."""
        return getattr(self, "voice", {}).get(qid, ("pending", {}))

    def card_seq(self, rid):
        return max((e.payload["seq"] for e in self.sent if e.kind == "repush" and e.payload["request"] == rid),
                   default=0)

    def card_has_new_answer(self, rid):
        """An answer showing on the card that this generation's ack has not taken yet."""
        if self.request_answer(rid)[1] is None:
            return False
        seq = self.card_seq(rid)
        return not any(e.kind == "rack" and e.payload["request"] == rid and e.payload.get("seq", 0) == seq
                       for e in self.sent)

    def card_notified_at(self, rid):
        return None

    def card_answered_at(self, rid):
        """The card's answered_at, or None when it has never been answered. Read-only."""
        return None


# --- mode + adapters ---------------------------------------------------------------------------
import json as _json
import os as _os
import re as _re
import sqlite3 as _sqlite3
import subprocess as _subprocess
import sys as _sys
import tempfile as _tempfile

_LOCK_FD = None  # the sweep lock while a sweep holds it (set_lock_fd); passed to every CLI child


def set_lock_fd(fd):
    global _LOCK_FD
    _LOCK_FD = fd


def lock_fd():
    return _LOCK_FD


def _run(argv, **kw):
    """subprocess.run for a CLI child. Under a sweep the child inherits the lock fd (pass_fds), so the
    lock stays held until the last child exits even if the sweeper dies (design §1)."""
    if _LOCK_FD is not None:
        kw["pass_fds"] = tuple(kw.get("pass_fds") or ()) + (_LOCK_FD,)
    return _subprocess.run(argv, **kw)


def headless_env():
    """The environment for a headless `claude -p` child: no TMUX* keys. A child that inherits TMUX_PANE
    can write into that pane (it hijacked gm's chat on 12-30, gm msg_92696688)."""
    return {k: v for k, v in _os.environ.items() if not k.startswith("TMUX")}


AUTHOR = "postcall-dev"  # gm ruling msg_92221c61 §9.1; a service identity at rollout
_MODES = ("shadow", "live")
# The checkout this file lives in: <repo>/scripts/postcall/effects.py. The CLIs default to its copies.
REPO = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


def state_dir():
    return _os.environ.get("POSTCALL_STATE_DIR") or _os.path.expanduser("~/.orchestra/state/postcall")


def mode():
    """'live' only when gm has written exactly `live` to MODE; anything else (missing, unreadable,
    garbage) is shadow. POSTCALL_MODE=test is honoured for the test suite only."""
    if _os.environ.get("POSTCALL_MODE") == "test":
        return "test"
    try:
        with open(_os.path.join(state_dir(), "MODE")) as f:
            value = f.read().strip()
    except OSError:
        return "shadow"
    return value if value in _MODES else "shadow"


def ledger_path(which):
    d = _os.path.join(state_dir(), which)
    _os.makedirs(d, exist_ok=True)
    return _os.path.join(d, "ledger.db")


def msg_db_path():
    """The message bus DB (read-only use here: reconcile lookups and seat replies)."""
    if _os.environ.get("MSG_DB_PATH"):
        return _os.environ["MSG_DB_PATH"]
    base = _os.environ.get("ORCHESTRA_DIR") or _os.environ.get("ORCH_DIR") or _os.path.expanduser("~/.orchestra")
    return _os.path.join(base, "state", "tasks.db")


class Shadow:
    """Writes what WOULD be sent to shadow.jsonl. Never calls approval.py, msg_store or the network."""

    def __init__(self, path):
        self.path = path
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        self.register_path = _os.path.join(_os.path.dirname(path), "obligations.db")

    def _rows(self):
        try:
            with open(self.path) as f:
                return [_json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    def send(self, effect):
        ext = f"shadow-{len(self._rows()) + 1}"
        with open(self.path, "a") as f:
            f.write(_json.dumps({"effect_id": effect.effect_id, "kind": effect.kind, "external_id": ext,
                                 "payload": effect.payload}, sort_keys=True) + "\n")
        return ext

    def find(self, effect):
        for row in self._rows():
            if row["effect_id"] == effect.effect_id:
                return row["external_id"]
        return None

    def card_answers(self, external_id):
        return "pending", {}  # nobody answers a shadow card

    def voice_answers(self, qid):
        return "pending", {}

    def request_answer(self, external_id):
        return "pending", None

    def card_seq(self, rid):
        return max((r["payload"]["seq"] for r in self._rows()
                    if r["kind"] == "repush" and r["payload"]["request"] == rid), default=0)

    def card_has_new_answer(self, rid):
        return False

    def card_notified_at(self, rid):
        return None

    def card_answered_at(self, rid):
        return None



class Live:
    throttled = True        # ledger holds its cards in quiet hours; no daily cap (gm msg_e9abc29d)
    """Files through the approval CLI (never by writing its DB). find() is a read-only lookup by op_key,
    any status, so recovery sees writes that landed but were never recorded (design §1)."""

    def __init__(self):
        from accountability import ledger as acct
        self.cli = _os.environ.get("POSTCALL_APPROVAL_CLI") or _os.path.join(REPO, "scripts", "approval.py")
        self.msg_cli = _os.environ.get("POSTCALL_MSG_CLI") or _os.path.join(REPO, "msg_store.py")
        self.register_path = acct.db_path()     # THE obligations register (ACCOUNTABILITY_DB)

    def _db(self):
        return _os.environ.get("APPROVAL_DB_PATH") or _os.path.expanduser("~/.orchestra/state/tasks.db")

    def _msg_db(self):
        return msg_db_path()

    @staticmethod
    def _last_line(r, prefix, what):
        out = (r.stdout or "").strip().splitlines()
        if r.returncode != 0 or not out or not out[-1].startswith(prefix):
            raise RuntimeError(f"{what} failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
        return out[-1]

    def send(self, effect):
        if effect.kind == "task":
            return self._send_task(effect)
        if effect.kind == "dispatch":
            return self._send_dispatch(effect)
        if effect.kind in ("results", "notice"):
            p = effect.payload
            return self._message(effect, p["to"], "reply", p["subject"], p["body"])
        if effect.kind == "duenote":
            return self._send_duenote(effect)
        if effect.kind == "patch":
            return self._send_patch(effect)
        if effect.kind == "qack":
            qid = effect.payload["questionnaire"]
            r = _run([_sys.executable, self.cli, "qack", "--from", AUTHOR, qid], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"approval.py qack failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
            return f"qack-{qid}"
        if effect.kind == "retire":
            qid = effect.payload["questionnaire"]
            r = _run([_sys.executable, self.cli, "retire", "--id", qid, "--from", AUTHOR,
                      "--reason", effect.payload["reason"]], capture_output=True, text=True, timeout=60)
            self._last_line(r, qid, "approval.py retire")
            return f"retire-{qid}"
        if effect.kind == "note":
            # A line on a card others still ride on (approval.py note): never a retitle, never a re-notify.
            rid = effect.payload["request"]
            r = _run([_sys.executable, self.cli, "note", "--id", rid, "--from", AUTHOR,
                      "--text", effect.payload["text"]], capture_output=True, text=True, timeout=60)
            self._last_line(r, rid, "approval.py note")
            return f"note-{rid}"
        if effect.kind in ("offer", "remind"):
            return self._send_request(effect)
        if effect.kind == "promises":
            return self._send_promises(effect)
        if effect.kind == "rack":
            rid = effect.payload["request"]
            if self._card_seq(rid) > effect.payload.get("seq", 0):
                return f"rack-{rid}-superseded"     # the card was re-pushed since: that answer is history
            r = _run([_sys.executable, self.cli, "ack", rid, "--from", AUTHOR], capture_output=True, text=True,
                     timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"approval.py ack failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
            return f"rack-{rid}"
        if effect.kind not in ("card", "voiceq"):
            raise NotImplementedError(f"live adapter: {effect.kind} not wired yet")
        p = effect.payload
        with _tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            _json.dump(p["questions"], f)
            qfile = f.name
        try:
            argv = [_sys.executable, self.cli, "questionnaire", "--from", AUTHOR, "--title", p["title"],
                    "--feature", "post_call", "--op-key", effect.effect_id, "--questions-json", "@" + qfile]
            kw = self._summary(argv, p["summary"])
            r = _run(argv, capture_output=True, text=True, timeout=120, **kw)
        finally:
            _os.unlink(qfile)
        return self._last_line(r, "qnr_", "approval.py questionnaire")

    def _send_request(self, effect):
        """An offer or overdue reminder from the register: one menu card, op_key = the effect id."""
        p = effect.payload
        argv = [_sys.executable, self.cli, "request", "--from", AUTHOR, "--worker-kind", "node",
                "--op-key", effect.effect_id, "--feature", "post_call", "--options", ",".join(p["options"])]
        kw = self._summary(argv, p["summary"])
        r = _run(argv + [p["question"]], capture_output=True, text=True, timeout=120, **kw)
        return self._last_line(r, "apr_", "approval.py request")

    def card_seq(self, rid):
        return max((e.payload["seq"] for e in self.sent if e.kind == "repush" and e.payload["request"] == rid),
                   default=0)

    def card_has_new_answer(self, rid):
        """An answer showing on the card that this generation's ack has not taken yet."""
        if self.request_answer(rid)[1] is None:
            return False
        seq = self.card_seq(rid)
        return not any(e.kind == "rack" and e.payload["request"] == rid and e.payload.get("seq", 0) == seq
                       for e in self.sent)

    def card_notified_at(self, rid):
        return None

    def card_answered_at(self, rid):
        """The card's answered_at, or None when it has never been answered. Read-only."""
        return None


# --- mode + adapters ---------------------------------------------------------------------------
import json as _json
import os as _os
import re as _re
import sqlite3 as _sqlite3
import subprocess as _subprocess
import sys as _sys
import tempfile as _tempfile

_LOCK_FD = None  # the sweep lock while a sweep holds it (set_lock_fd); passed to every CLI child


def set_lock_fd(fd):
    global _LOCK_FD
    _LOCK_FD = fd


def lock_fd():
    return _LOCK_FD


def _run(argv, **kw):
    """subprocess.run for a CLI child. Under a sweep the child inherits the lock fd (pass_fds), so the
    lock stays held until the last child exits even if the sweeper dies (design §1)."""
    if _LOCK_FD is not None:
        kw["pass_fds"] = tuple(kw.get("pass_fds") or ()) + (_LOCK_FD,)
    return _subprocess.run(argv, **kw)


def headless_env():
    """The environment for a headless `claude -p` child: no TMUX* keys. A child that inherits TMUX_PANE
    can write into that pane (it hijacked gm's chat on 12-30, gm msg_92696688)."""
    return {k: v for k, v in _os.environ.items() if not k.startswith("TMUX")}


AUTHOR = "postcall-dev"  # gm ruling msg_92221c61 §9.1; a service identity at rollout
_MODES = ("shadow", "live")
# The checkout this file lives in: <repo>/scripts/postcall/effects.py. The CLIs default to its copies.
REPO = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


def state_dir():
    return _os.environ.get("POSTCALL_STATE_DIR") or _os.path.expanduser("~/.orchestra/state/postcall")


def mode():
    """'live' only when gm has written exactly `live` to MODE; anything else (missing, unreadable,
    garbage) is shadow. POSTCALL_MODE=test is honoured for the test suite only."""
    if _os.environ.get("POSTCALL_MODE") == "test":
        return "test"
    try:
        with open(_os.path.join(state_dir(), "MODE")) as f:
            value = f.read().strip()
    except OSError:
        return "shadow"
    return value if value in _MODES else "shadow"


def ledger_path(which):
    d = _os.path.join(state_dir(), which)
    _os.makedirs(d, exist_ok=True)
    return _os.path.join(d, "ledger.db")


def msg_db_path():
    """The message bus DB (read-only use here: reconcile lookups and seat replies)."""
    if _os.environ.get("MSG_DB_PATH"):
        return _os.environ["MSG_DB_PATH"]
    base = _os.environ.get("ORCHESTRA_DIR") or _os.environ.get("ORCH_DIR") or _os.path.expanduser("~/.orchestra")
    return _os.path.join(base, "state", "tasks.db")


class Shadow:
    """Writes what WOULD be sent to shadow.jsonl. Never calls approval.py, msg_store or the network."""

    def __init__(self, path):
        self.path = path
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        self.register_path = _os.path.join(_os.path.dirname(path), "obligations.db")

    def _rows(self):
        try:
            with open(self.path) as f:
                return [_json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    def send(self, effect):
        ext = f"shadow-{len(self._rows()) + 1}"
        with open(self.path, "a") as f:
            f.write(_json.dumps({"effect_id": effect.effect_id, "kind": effect.kind, "external_id": ext,
                                 "payload": effect.payload}, sort_keys=True) + "\n")
        return ext

    def find(self, effect):
        for row in self._rows():
            if row["effect_id"] == effect.effect_id:
                return row["external_id"]
        return None

    def card_answers(self, external_id):
        return "pending", {}  # nobody answers a shadow card

    def voice_answers(self, qid):
        return "pending", {}

    def request_answer(self, external_id):
        return "pending", None

    def card_seq(self, rid):
        return max((r["payload"]["seq"] for r in self._rows()
                    if r["kind"] == "repush" and r["payload"]["request"] == rid), default=0)

    def card_has_new_answer(self, rid):
        return False

    def card_notified_at(self, rid):
        return None

    def card_answered_at(self, rid):
        return None



class Live:
    throttled = True        # ledger holds its cards in quiet hours; no daily cap (gm msg_e9abc29d)
    """Files through the approval CLI (never by writing its DB). find() is a read-only lookup by op_key,
    any status, so recovery sees writes that landed but were never recorded (design §1)."""

    def __init__(self):
        from accountability import ledger as acct
        self.cli = _os.environ.get("POSTCALL_APPROVAL_CLI") or _os.path.join(REPO, "scripts", "approval.py")
        self.msg_cli = _os.environ.get("POSTCALL_MSG_CLI") or _os.path.join(REPO, "msg_store.py")
        self.register_path = acct.db_path()     # THE obligations register (ACCOUNTABILITY_DB)

    def _db(self):
        return _os.environ.get("APPROVAL_DB_PATH") or _os.path.expanduser("~/.orchestra/state/tasks.db")

    def _msg_db(self):
        return msg_db_path()

    @staticmethod
    def _last_line(r, prefix, what):
        out = (r.stdout or "").strip().splitlines()
        if r.returncode != 0 or not out or not out[-1].startswith(prefix):
            raise RuntimeError(f"{what} failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
        return out[-1]

    def send(self, effect):
        if effect.kind == "task":
            return self._send_task(effect)
        if effect.kind == "dispatch":
            return self._send_dispatch(effect)
        if effect.kind in ("results", "notice"):
            p = effect.payload
            return self._message(effect, p["to"], "reply", p["subject"], p["body"])
        if effect.kind == "duenote":
            return self._send_duenote(effect)
        if effect.kind == "patch":
            return self._send_patch(effect)
        if effect.kind == "qack":
            qid = effect.payload["questionnaire"]
            r = _run([_sys.executable, self.cli, "qack", "--from", AUTHOR, qid], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"approval.py qack failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
            return f"qack-{qid}"
        if effect.kind == "retire":
            qid = effect.payload["questionnaire"]
            r = _run([_sys.executable, self.cli, "retire", "--id", qid, "--from", AUTHOR,
                      "--reason", effect.payload["reason"]], capture_output=True, text=True, timeout=60)
            self._last_line(r, qid, "approval.py retire")
            return f"retire-{qid}"
        if effect.kind == "note":
            # A line on a card others still ride on (approval.py note): never a retitle, never a re-notify.
            rid = effect.payload["request"]
            r = _run([_sys.executable, self.cli, "note", "--id", rid, "--from", AUTHOR,
                      "--text", effect.payload["text"]], capture_output=True, text=True, timeout=60)
            self._last_line(r, rid, "approval.py note")
            return f"note-{rid}"
        if effect.kind in ("offer", "remind"):
            return self._send_request(effect)
        if effect.kind == "promises":
            return self._send_promises(effect)
        if effect.kind == "rack":
            rid = effect.payload["request"]
            if self._card_seq(rid) > effect.payload.get("seq", 0):
                return f"rack-{rid}-superseded"     # the card was re-pushed since: that answer is history
            r = _run([_sys.executable, self.cli, "ack", rid, "--from", AUTHOR], capture_output=True, text=True,
                     timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"approval.py ack failed rc={r.returncode}: {(r.stderr or '')[-300:]}")
            return f"rack-{rid}"
        if effect.kind not in ("card", "voiceq"):
            raise NotImplementedError(f"live adapter: {effect.kind} not wired yet")
        p = effect.payload
        with _tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            _json.dump(p["questions"], f)
            qfile = f.name
        try:
            argv = [_sys.executable, self.cli, "questionnaire", "--from", AUTHOR, "--title", p["title"],
                    "--feature", "post_call", "--op-key", effect.effect_id, "--questions-json", "@" + qfile]
            kw = self._summary(argv, p["summary"])
            r = _run(argv, capture_output=True, text=True, timeout=120, **kw)
        finally:
            _os.unlink(qfile)
        return self._last_line(r, "qnr_", "approval.py questionnaire")

    def _send_request(self, effect):
        """An offer or overdue reminder from the register: one menu card, op_key = the effect id."""
        p = effect.payload
        argv = [_sys.executable, self.cli, "request", "--from", AUTHOR, "--worker-kind", "node",
                "--op-key", effect.effect_id, "--feature", "post_call", "--options", ",".join(p["options"])]
        kw = self._summary(argv, p["summary"])
        r = _run(argv + [p["question"]], capture_output=True, text=True, timeout=120, **kw)
        return self._last_line(r, "apr_", "approval.py request")

    def _send_repush(self, effect):
        """An overdue reminder: the SAME card back to pending with a new title (approval.py repush).

        When the payload recorded answered_at, that stamp is passed as --if-answered-at (none when the
        read saw no answer), so an answer that landed since is refused instead of cleared. Exit 0 =
        pushed (now or before), 6 = the card is updated and the backstop delivers the push, 7 = an
        earlier try may have gone: all three mean the reminder is out. Exit 4 whose stderr contains
        answered-since means the card was answered after the read: Dropped, so it is not retried and
        the next sweep applies the answer. Any other exit 4, and anything else, raises."""
        p = effect.payload
        argv = [_sys.executable, self.cli, "repush", "--id", p["request"], "--from", AUTHOR,
                "--title", p["title"], "--seq", str(p["seq"])]
        if "answered_at" in p and self._cli_knows("--if-answered-at"):
            argv += ["--if-answered-at", p["answered_at"] if p["answered_at"] else "none"]
        r = _run(argv, capture_output=True, text=True, timeout=120)
        err = r.stderr or ""
        if r.returncode == 4 and "answered-since" in err:
            raise Dropped(err.strip()[-300:])
        if r.returncode == 4 and _REPUSH_NEVER.search(err) and not _REPUSH_LATER.search(err):
            raise CardGone(err.strip()[-300:])
        if r.returncode not in (0, 6, 7):
            raise RuntimeError(f"approval.py repush failed rc={r.returncode}: {err[-300:]}")
        # 6: the push is the backstop's to deliver later; its time is the card's notified_at, read later.
        return f"repush-{p['request']}-s{p['seq']}" + ("-deferred" if r.returncode == 6 else "")

    def card_seq(self, rid):
        return self._card_seq(rid)

    def card_has_new_answer(self, rid):
        """An answer on the card that postcall has not acked yet (applied or not): a repush would clear it."""
        if not _os.path.exists(self._db()):
            return False
        with _sqlite3.connect(f"file:{self._db()}?mode=ro", uri=True) as c:
            row = c.execute("SELECT status, option_n, answer, resume_acked_at FROM approval_requests WHERE id=?",
                            (rid,)).fetchone()
        if row is None:
            return False
        status, opt, answer, acked = row
        return status in ("answered", "resumed") and (opt is not None or bool(answer)) and not acked

    def card_notified_at(self, rid):
        """When the card's push went out (epoch seconds), or None while it has not."""
        at = self._ro(self._db(), "SELECT notified_at FROM approval_requests WHERE id=?", (rid,))
        if not at:
            return None
        from .ledger import _parse
        try:
            return _parse(at).timestamp()
        except ValueError:
            return None

    def _cli_knows(self, flag):
        """Whether this approval CLI accepts `flag` (read from its source once). An older CLI without it
        gets today's call, so the sweep never breaks on an argument it would reject."""
        known = self.__dict__.setdefault("_cli_flags", {})
        if flag not in known:
            try:
                with open(self.cli) as f:
                    known[flag] = f'"{flag}"' in f.read()
            except OSError:
                known[flag] = False
        return known[flag]

    def _summary(self, argv, summary):
        """Add the card summary to an approval.py call: on stdin (--summary-file -) when the CLI knows it,
        so card text (call quotes included) never reaches argv, which ps and the fleet's proc snapshot
        read. Returns the extra run() kwargs. An empty or blank summary (nothing private; the CLI refuses
        it from a file) keeps --summary. approval.py drops a leading BOM and trailing newlines from the file."""
        if summary.lstrip("\ufeff").strip() and self._cli_knows("--summary-file"):
            argv += ["--summary-file", "-"]
            return {"input": summary}
        argv += ["--summary", summary]
        return {}

    def card_answered_at(self, rid):
        """The card's answered_at stamp, or None when it has never been answered. Read-only."""
        return self._ro(self._db(), "SELECT answered_at FROM approval_requests WHERE id=?", (rid,))

    def _card_seq(self, rid):
        """The card's repush number (0 = never re-pushed), from evidence.repush.seq; read-only."""
        raw = self._ro(self._db(), "SELECT evidence FROM approval_requests WHERE id=?", (rid,))
        try:
            seq = (_json.loads(raw or "{}").get("repush") or {}).get("seq") or 0
        except (ValueError, AttributeError):
            seq = 0
        return seq if isinstance(seq, int) else 0

    def request_answer(self, rid):
        """(status, chosen option number or None) for a filed offer / reminder card, read-only."""
        if not _os.path.exists(self._db()):
            return "missing", None
        with _sqlite3.connect(f"file:{self._db()}?mode=ro", uri=True) as c:
            row = c.execute("SELECT status, option_n FROM approval_requests WHERE id=?", (rid,)).fetchone()
        if row is None:
            return "missing", None
        status, opt = row
        return status, int(opt) if opt is not None and str(opt).isdigit() else None

    def _send_task(self, effect):
        """One human task per commitment (feature=commitment, op_key = the cmt_ id, H1 contract)."""
        p, it = effect.payload, effect.payload["item"]
        if p["action"] == "track":
            task = f"Chase {it['counterpart']}: {it['text']}"
            due_ts = p["chase_date"]
            due_source = (f"chase: their due {it['due_ts']} + 1bd" if it.get("due_ts") else "chase default: call + 2bd")
            said = "They said"
        else:
            task, due_ts, due_source, said = it["text"], it.get("due_ts"), it.get("due_source"), "You said"
        summary = "\n".join([task, f"Who: {it['counterpart']} · Due: {due_source or 'none stated'}",
                             f'{said}: "{it["quote"]}"', f"From: {it.get('call_title', '')} · {it['citation']}"])
        argv = [_sys.executable, self.cli, "human-task", "--from", AUTHOR, "--task", task, "--op-key", p["cmt"],
                "--feature", "commitment", "--blocks", it["counterpart"]]
        kw = self._summary(argv, summary)
        if due_ts:
            argv += ["--evidence", _json.dumps({"due_ts": due_ts, "due_source": due_source})]
        r = _run(argv, capture_output=True, text=True, timeout=120, **kw)
        return self._last_line(r, "apr_", "approval.py human-task")

    def _send_promises(self, effect):
        """One call's promises as one plain to-do (promise_push.py): its obligation ids ride in the
        evidence so a tray can fold the card into those rows."""
        p = effect.payload
        if not self._cli_knows("--summary-file"):
            raise RuntimeError("approval.py has no --summary-file: a call's promises never go in argv")
        argv = [_sys.executable, self.cli, "human-task", "--from", AUTHOR, "--task", p["task"],
                "--op-key", effect.effect_id, "--feature", "post_call_promises",
                "--evidence", _json.dumps({"due_ts": p["due_ts"], "due_source": p["due_source"],
                                           "obligations": p["obligations"], "call_id": p["call_id"]})]
        kw = self._summary(argv, p["summary"])
        r = _run(argv, capture_output=True, text=True, timeout=120, **kw)
        return self._last_line(r, "apr_", "approval.py human-task")

    def _message(self, effect, to, msg_type, subject, body):
        """One msg_store send, subject tagged with the effect id so find() can see it (design §1)."""
        with _tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(body)
            bfile = f.name
        try:
            r = _run([_sys.executable, self.msg_cli, "send", "--from", AUTHOR, "--to", to,
                                 "--type", msg_type, "--priority", "high",
                                 "--subject", f"[postcall {effect.effect_id}] {subject}",
                                 "--body-file", bfile], capture_output=True, text=True, timeout=120)
        finally:
            _os.unlink(bfile)
        try:
            out = _json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {}
        if r.returncode != 0 or not out.get("sent"):
            raise RuntimeError(f"msg_store send failed rc={r.returncode}: {(r.stderr or r.stdout or '')[-300:]}")
        return out["id"]

    def _send_dispatch(self, effect):
        """The approved agent work, to the frozen seat, tagged with its dispatch id (design §6)."""
        p, it = effect.payload, effect.payload["item"]
        lost = p.get("rerouted_from")
        routing = ([f"Seat {lost} is not live in the registry: please pick a seat and route this work."] if lost
                   else ["No client seat resolved for this work: please pick a seat and route it; sending stays "
                         "with Shaw."] if p.get("route") else [])
        body = "\n".join(routing + [
            f"Approved by Shaw on card {p['decision_src']} (check: approval.py get <card id>).",
            f"Work: {p['agent_work']}", f"For: {it['text']} · with {it['counterpart']} · due {it.get('due_source')}",
            f'Quote: "{it["quote"]}" ({it["citation"]})',
            "Scope: drafts, research or internal artefacts only; never send anything as Shaw.",
            f"Idempotency key: {effect.effect_id}. If you already have it, reply with the existing result.",
            "Later due changes arrive as duenote:<cmt>:s<seq>; apply only a higher seq."] + (
            [f"Obligation: {p['obligation']}. When it is done, reply to intake-dev: \"obligation {p['obligation']}: "
             "delivered\" + the path + a one-line summary + the reply text for the other person, if any."]
            if p.get("obligation") else ["Reply to: postcall-dev."]))
        subject = (f"seat {lost} not live, please route: {p['agent_work']}" if lost
                   else f"please route: {p['agent_work']}" if p.get("route") else p["agent_work"])
        return self._message(effect, p["seat"], "task", subject, body)

    def _send_duenote(self, effect):
        """A due change for assigned work, to the seat the dispatch went to (design §5 table). The seat
        applies it only if its seq is newer than any it has seen for that dispatch."""
        p = effect.payload
        body = "\n".join([
            f"Due change for {p['dispatch']} (seq {p['seq']}): now due {p['due_ts']} ({p.get('due_source')}).",
            f"Apply only if seq {p['seq']} is newer than any due change you have seen for {p['dispatch']}.",
            f"Idempotency key: {effect.effect_id}. Reply to: postcall-dev."])
        return self._message(effect, p["to"], "task", f"Due changed for {p['dispatch']}: {p['due_ts']}", body)

    def _task_row(self, cmt):
        return self._ro(self._db(), "SELECT id FROM approval_requests WHERE from_agent=? AND op_key=? "
                                    "ORDER BY created_at LIMIT 1", (AUTHOR, cmt))

    @staticmethod
    def _patch_evidence(p):
        return {"due_ts": p["due_ts"], "due_source": p.get("due_source")}

    def _send_patch(self, effect):
        """Move a pending human task's due date: its evidence and the `Due:` part of its summary
        (design §5). Gated behind POSTCALL_RESCHEDULE_PATCH until the guarded-UPDATE fix lands."""
        from .ledger import _patch_enabled
        if not _patch_enabled():
            raise RuntimeError("live patch refused: POSTCALL_RESCHEDULE_PATCH is off (design §5, §7 step 6)")
        p = effect.payload
        rid = self._task_row(p["cmt"])
        if rid is None:
            raise RuntimeError(f"live patch: no human task with op_key {p['cmt']}")
        evidence = self._patch_evidence(p)
        argv = [_sys.executable, self.cli, "patch", "--id", rid, "--from", AUTHOR,
                "--evidence", _json.dumps(evidence)]
        summary, kw = self._ro(self._db(), "SELECT summary FROM approval_requests WHERE id=?", (rid,)), {}
        if summary:
            kw = self._summary(argv, _re.sub(r"^(Who: .*? · Due: ).*$",
                                             lambda m: m.group(1) + (evidence["due_source"] or "none stated"),
                                             summary, count=1, flags=_re.M))
        r = _run(argv, capture_output=True, text=True, timeout=120, **kw)
        return self._last_line(r, "apr_", "approval.py patch")

    def card_answers(self, qid):
        """(status, {n: {option_n, final}}) for a filed questionnaire, read-only."""
        status = self._ro(self._db(), "SELECT status FROM questionnaires WHERE id=?", (qid,))
        if status is None:
            return "missing", {}
        with _sqlite3.connect(f"file:{self._db()}?mode=ro", uri=True) as c:
            rows = c.execute("SELECT n, option_n, state FROM questionnaire_answers WHERE qnr_id=?", (qid,)).fetchall()
        answers = {int(n): {"option_n": int(opt) if opt and str(opt).isdigit() else None, "final": state == "final"}
                   for n, opt, state in rows}
        return status, answers

    def voice_answers(self, qid):
        """(status, {n: {option_n, answer_text, final}}) for a filed voice questionnaire, read-only. option_n
        stays text: a menu answer can carry several numbers ("1,3")."""
        status = self._ro(self._db(), "SELECT status FROM questionnaires WHERE id=?", (qid,))
        if status is None:
            return "missing", {}
        with _sqlite3.connect(f"file:{self._db()}?mode=ro", uri=True) as c:
            rows = c.execute("SELECT n, option_n, answer_text, state FROM questionnaire_answers WHERE qnr_id=?",
                             (qid,)).fetchall()
        return status, {int(n): {"option_n": None if opt is None or str(opt) == "" else str(opt),
                                 "answer_text": text, "final": state == "final"} for n, opt, text, state in rows}

    def _ro(self, path, sql, args):
        if not _os.path.exists(path):
            return None
        with _sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
            try:
                row = c.execute(sql, args).fetchone()
            except _sqlite3.OperationalError:
                return None
        return row[0] if row else None

    def find(self, effect):
        if effect.kind in ("card", "voiceq"):
            return self._ro(self._db(), "SELECT id FROM questionnaires WHERE from_agent=? AND op_key=? "
                                        "ORDER BY created_at LIMIT 1", (AUTHOR, effect.effect_id))
        if effect.kind == "task":
            return self._task_row(effect.payload["cmt"])
        if effect.kind in ("offer", "remind", "promises"):
            return self._task_row(effect.effect_id)
        if effect.kind == "repush":
            # Out once the card carries this reminder number (approval.py keeps it in evidence.repush.seq).
            p = effect.payload
            if self._card_seq(p["request"]) < p["seq"]:
                return None
            # Found after a crash: when (or whether) its push went is not known here, so the cadence
            # waits for the card's notified_at like a deferred push.
            return f"repush-{p['request']}-s{p['seq']}-deferred"
        if effect.kind == "rack":
            rid = effect.payload["request"]
            # Bound to its generation: a stamp from a later repush's answer is not this ack.
            seq = self._card_seq(rid)
            if seq > effect.payload.get("seq", 0):
                return f"rack-{rid}-superseded"
            if seq < effect.payload.get("seq", 0):
                return None
            acked = self._ro(self._db(), "SELECT resume_acked_at FROM approval_requests WHERE id=?", (rid,))
            return f"rack-{rid}" if acked else None
        if effect.kind == "qack":
            qid = effect.payload["questionnaire"]
            st = self._ro(self._db(), "SELECT status FROM questionnaires WHERE id=?", (qid,))
            return f"qack-{qid}" if st == "resumed" else None
        if effect.kind == "retire":
            qid = effect.payload["questionnaire"]
            st = self._ro(self._db(), "SELECT status FROM questionnaires WHERE id=?", (qid,))
            return f"retire-{qid}" if st == "retired" else None
        if effect.kind == "note":
            # approval.py appends a note to the card's summary: out once the summary carries this text.
            rid = effect.payload["request"]
            summary = self._ro(self._db(), "SELECT summary FROM approval_requests WHERE id=?", (rid,))
            return f"note-{rid}" if summary and effect.payload["text"] in summary else None
        if effect.kind == "patch":
            # Reconciliation is a read of the row's evidence: confirmed only once it says this date.
            rid = self._task_row(effect.payload["cmt"])
            raw = self._ro(self._db(), "SELECT evidence FROM approval_requests WHERE id=?", (rid,)) if rid else None
            try:
                return rid if raw and _json.loads(raw) == self._patch_evidence(effect.payload) else None
            except ValueError:
                return None
        if effect.kind in ("dispatch", "results", "duenote", "notice"):
            return self._ro(self._msg_db(), "SELECT id FROM messages WHERE from_agent=? AND subject LIKE ? "
                                            "ORDER BY created_at LIMIT 1", (AUTHOR, f"[postcall {effect.effect_id}]%"))
        return None


def adapter_for(which):
    if which == "live":
        return Live()
    if which == "shadow":
        return Shadow(_os.path.join(state_dir(), "shadow", "shadow.jsonl"))
    if which == "test":
        return Recorder()
    raise ValueError(which)
