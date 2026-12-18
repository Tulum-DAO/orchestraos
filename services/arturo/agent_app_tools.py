"""agent_app_tools.py — the shared half of an "app" tool group: one of the owner's own apps (the finance tracker, the
private Progress app) that publishes an agent API, used by Arturo as NATIVE tools on both paths (the relay proxy's
TOOLS mechanism and the native GPT-Live boundary). spending_tools.py and progress_tools.py are subclasses; each keeps
its own descriptions, guards and spoken results.

What every group gets from here, each with a test in its subclass's suite:
  A1  GENERATED: the group is built from GET <base>/api/agent/tools.json (no auth, no data), never hard-coded, so a tool
      the app adds appears without a code change. Names are namespaced <prefix><name>. Nothing is fetched until arm():
      an app that is down at startup leaves the group EMPTY (logged once), retried lazily in the background with a
      backoff - Arturo's startup never waits on or crashes for it.
  A2  TOKEN BY PATH AT CALL TIME: the bearer is read from the token file on EVERY call, never cached, logged, or put in a
      prompt or a result (results are scrubbed of it). X-Agent-Source: arturo. Short timeouts.
  A3  READ vs WRITE, FAIL CLOSED: a tool is a read only if it is one of KNOWN_READS (or the app marks it read-only) and
      takes no guard argument; anything else, including a tool the app adds later, is a WRITE.
  A4  KEYS-ONLY LOGS: a log line or ledger row carries the tool name, read/write class, outcome and the argument KEYS,
      never a value (amounts, merchants, notes, answers).
"""
import copy
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request

SOURCE = "arturo"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")      # the app's tool name goes into a URL path
GUARD_RE = re.compile(r"^(confirm|allow_|force)", re.I)


def read_token(path):
    """Read at call time, every call (rotation takes effect on the next call). Never logged."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def post(base, remote, body, token_path, timeout):
    """(status, json) for one POST <base>/api/agent/tools/<remote>. -1 = no readable token, 0 = unreachable."""
    tok = read_token(token_path)
    if not tok:
        return -1, {"error": "no access key"}
    req = urllib.request.Request(base + "/api/agent/tools/" + remote, method="POST", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + tok,
                                          "X-Agent-Source": SOURCE})
    del tok
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": str(e.reason)}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": type(e).__name__}


def scrub(out, token_path):
    tok = read_token(token_path)
    if not tok:
        return out
    s = json.dumps(out)
    return json.loads(s.replace(tok, "[redacted]")) if tok in s else out


class AgentAppTools:
    """Generation, lazy retry, read/write class and keys-only logging for one app's tool group. A subclass sets the
    class constants and implements describe() (the model-facing description) and call()."""
    PREFIX = ""                       # "<app>_": every tool of the group is named PREFIX + the app's own name
    ENABLE_ENV = ""
    DEFAULT_ENABLED = True            # what an unset ENABLE_ENV means
    URL_ENV = ""
    TOKEN_FILE_ENV = ""
    DEFAULT_URL = ""
    DEFAULT_TOKEN_FILE = ""
    KNOWN_READS = frozenset()
    LOG_TAG = ""                      # "[<tag> <name> <read|write>]" in log lines
    UNAVAILABLE_LOG = "app tools unavailable"
    LOADED_LOG = "app tools loaded"
    log = logging.getLogger("arturo.app")
    SCHEMA_TIMEOUT_S = 2.0
    CALL_TIMEOUT_S = 5.0
    RETRY_S = (10.0, 30.0, 120.0, 300.0)                 # lazy retry backoff while the app is down
    REFRESH_S = 600.0                                    # re-read tools.json this often once loaded (new tools appear)

    def __init__(self, clock=time.time, schema_timeout=None, call_timeout=None, retry_s=None, refresh_s=None):
        self.clock = clock
        self.schema_timeout = self.SCHEMA_TIMEOUT_S if schema_timeout is None else schema_timeout
        self.call_timeout = self.CALL_TIMEOUT_S if call_timeout is None else call_timeout
        self.retry_s = tuple(self.RETRY_S if retry_s is None else retry_s)
        self.refresh_s = self.REFRESH_S if refresh_s is None else refresh_s
        self.armed = False
        self._lock = threading.Lock()
        self._tools = {}                 # <prefix><name> -> {"remote", "description", "parameters", "read", "flags"}
        self._loaded_at = None
        self._next_try = 0.0
        self._failures = 0
        self._down_logged = False
        self._refreshing = False
        self.trace = []                  # (name, decision) for tests/diagnostics; never args or the token

    # ---- configuration (read at use time, so a test or a restart's env takes effect) ----------------------------
    @classmethod
    def enabled(cls):
        v = os.environ.get(cls.ENABLE_ENV)
        if v is None:
            return cls.DEFAULT_ENABLED
        return v != "0" if cls.DEFAULT_ENABLED else v == "1"     # a default-off group needs exactly "1"

    @classmethod
    def base_url(cls):
        return (os.environ.get(cls.URL_ENV) or cls.DEFAULT_URL).rstrip("/")

    @classmethod
    def token_file(cls):
        return os.environ.get(cls.TOKEN_FILE_ENV) or cls.DEFAULT_TOKEN_FILE

    # ---- generation (A1) ------------------------------------------------------------------------------------
    def arm(self, background=True):
        """Start using the app. background=True never blocks the caller (Arturo's startup)."""
        if not self.enabled():
            self.log.info("%s tools off (%s=0)", self.LOG_TAG, self.ENABLE_ENV)
            return self
        self.armed = True
        if background:
            self._kick()
        else:
            self.refresh()
        return self

    def _due(self):
        now = self.clock()
        if now < self._next_try:         # backing off after a failed try (loaded or not)
            return False
        return self._loaded_at is None or now - self._loaded_at >= self.refresh_s

    def _kick(self):
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._refresh_bg, name=f"{self.LOG_TAG}-tools-refresh", daemon=True).start()

    def _refresh_bg(self):
        try:
            self.refresh()
        except Exception as e:  # noqa: BLE001 - a refresh never takes a turn down
            self.log.warning("%s tools refresh failed: %s", self.LOG_TAG, type(e).__name__)
        finally:
            with self._lock:
                self._refreshing = False

    def refresh(self):
        """Fetch tools.json and rebuild the group. True on success. On failure the group keeps what it had (empty at
        startup) and the next try is scheduled with a backoff; the first failure is logged once."""
        url = self.base_url() + "/api/agent/tools.json"
        try:
            req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=self.schema_timeout) as r:
                raw = json.loads(r.read() or b"[]")
            built = self._build(raw)
        except (urllib.error.URLError, OSError, ValueError, TypeError) as e:
            with self._lock:
                self._next_try = self.clock() + self.retry_s[min(self._failures, len(self.retry_s) - 1)]
                self._failures += 1
                first = not self._down_logged
                self._down_logged = True
            if first:
                self.log.warning("%s (%s at %s): the %s group is %s; retrying lazily", self.UNAVAILABLE_LOG,
                                 type(e).__name__, self.base_url(), self.LOG_TAG,
                                 "kept as loaded" if self._tools else "off for now")
            return False
        with self._lock:
            was = set(self._tools)
            self._tools, self._loaded_at = built, self.clock()
            self._failures, self._down_logged = 0, False
        if set(built) != was:
            self.log.info("%s: %s", self.LOADED_LOG, sorted(built))
        return True

    @classmethod
    def _build(cls, raw):
        if not isinstance(raw, list):
            raise ValueError("tools.json is not a list")
        out = {}
        for t in raw:
            fn = (t or {}).get("function") if isinstance(t, dict) else None
            if not isinstance(fn, dict):
                continue
            remote = fn.get("name")
            if not isinstance(remote, str) or not NAME_RE.match(remote):
                continue
            params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object",
                                                                                             "properties": {}}
            params = copy.deepcopy(params)
            props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
            flags = frozenset(k for k, v in props.items()
                              if GUARD_RE.match(k) and isinstance(v, dict) and v.get("type") == "boolean")
            marked_ro = fn.get("x-read-only") is True or (fn.get("annotations") or {}).get("readOnlyHint") is True
            read = (remote in cls.KNOWN_READS or marked_ro) and not flags
            entry = {"remote": remote, "parameters": params, "read": read, "flags": flags}
            entry["description"] = cls.describe(remote, fn, entry)
            out[cls.PREFIX + remote] = entry
        return out

    @classmethod
    def describe(cls, remote, fn, entry):
        """The model-facing description of one tool (a subclass says what the app is and how to use it). It may
        adjust entry["parameters"] (e.g. hide an argument Arturo fills itself)."""
        raise NotImplementedError

    # ---- what a path declares ---------------------------------------------------------------------------------
    def _snapshot(self):
        if self.armed and self._due():
            self._kick()                 # lazy retry / refresh in the background: this turn never waits on it
        with self._lock:
            return dict(self._tools)

    def owns(self, name):
        return isinstance(name, str) and name.startswith(self.PREFIX)

    def names(self):
        return set(self._snapshot())

    def is_read(self, name):
        t = self._tools.get(name)
        return bool(t and t["read"])

    def is_write(self, name):
        return self.owns(name) and not self.is_read(name)

    def specs(self, reads_only=False):
        """{name: (description, parameters)} (the native boundary's shape)."""
        return {n: (t["description"], copy.deepcopy(t["parameters"])) for n, t in sorted(self._snapshot().items())
                if t["read"] or not reads_only}

    def openai_tools(self, reads_only=False):
        """OpenAI function-calling entries (the relay proxy's TOOLS shape)."""
        return [{"type": "function", "function": {"name": n, "description": d, "parameters": p}}
                for n, (d, p) in self.specs(reads_only).items()]

    # ---- one call ---------------------------------------------------------------------------------------------
    def _post(self, remote, body):
        return post(self.base_url(), remote, body, self.token_file(), self.call_timeout)

    def _scrub(self, out):
        return scrub(out, self.token_file())

    # ---- what may be logged / stored (A4) --------------------------------------------------------------------
    def kind(self, name):
        return "read" if self.is_read(name) else "write"

    def log_args(self, name, args):
        keys = sorted(args) if isinstance(args, dict) else []
        return f"[{self.LOG_TAG} {name} {self.kind(name)}] arg_keys={keys}"

    def log_line(self, name, args, out):
        return f"{self.log_args(name, args)} outcome={outcome(out)}"

    def log_result(self, name, text):
        return f"[{self.LOG_TAG} {name} {self.kind(name)}] outcome={self.text_outcome(text)}"

    @staticmethod
    def text_outcome(text):
        return text_outcome(text)

    @staticmethod
    def ledger_args(args):
        return {"arg_keys": sorted(args) if isinstance(args, dict) else []}

    @staticmethod
    def ledger_result(out):
        r = {k: out[k] for k in ("ok", "tool", "needs_answer", "guard", "wrote", "error") if k in out}
        r["outcome"] = outcome(out)
        return r


def outcome(out):
    if out.get("needs_answer"):
        return f"{out.get('guard')}-asked"
    return "ok" if out.get("ok") else f"error:{out.get('error') or 'failed'}"


def text_outcome(text):
    """The outcome of a relay-rendered result (render_text), for a log line that must not carry its values."""
    t = str(text or "")
    if t.startswith("ASK FIRST:"):
        return "duplicate-asked" if "already logged" in t else "confirm-asked"
    if t.startswith(("ERROR", "error")):
        return "error"
    if t.startswith("NOT RUN"):
        return "refused"
    return "ok"
