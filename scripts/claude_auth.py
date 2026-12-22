"""Sign the host back in to Claude from the phone (gm GO msg_1f198542; contract mailed to the web and iOS clients).

The gateway runs `claude auth login --claudeai` itself, in a pty, and types the person's code into ITS stdin: no agent
pane, no chat box, no Claude anywhere in the path, so it works with every seat broken. Measured on CLI 2.1.284:
  - the authorize link is printed inside an OSC-8 hyperlink, then "Paste code here if prompted > ";
  - a rejected code prints "Login failed: <why>" and the process does NOT exit on its own (killed here).
Success is judged by effect, never by the CLI's words: the credentials file changed, its login is good for the future,
and a real `claude -p` answers.

One sign-in at a time (EPISODE), alive at most EPISODE_TTL_S. The code is a secret: it is never logged, returned,
mailed or kept after it is typed. Everything here is pure enough to test with a fake `claude` on PATH and a temp
CLAUDE_CONFIG_DIR; no test ever runs the real login or touches ~/.claude.
"""
import json
import os
import re
import secrets
import select
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

EPISODE_TTL_S = 600
URL_WAIT_S = 30
CODE_WAIT_S = 90
VERIFY_TIMEOUT_S = 90
# The link the server hands out must point at Claude's own sign-in hosts; any other host is refused rather than
# shown (a changed CLI or a tampered binary never gets a link onto the phone).
ALLOWED_HOSTS = ("claude.ai", "claude.com", "anthropic.com")
# The code the callback page shows: base64url characters with one '#' between code and state. Trimmed, then this
# shape exactly; anything else is refused before it reaches the process.
CODE_RE = re.compile(r"^[A-Za-z0-9_\-]{8,256}(#[A-Za-z0-9_\-]{8,256})?$")
PROMPT_MARK = "Paste code here"
FAILED_RE = re.compile(r"(?:Login failed|Failed to authenticate)[:\s]+([^\r\n]{0,200})", re.I)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_OSC8 = re.compile(r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)")

STATES = ("ok", "expiring", "expired", "awaiting_code", "signing_in", "signed_in", "failed")
EXPIRING_S = 72 * 3600


def config_dir(env=None):
    env = os.environ if env is None else env
    return Path(env.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def creds_path(env=None):
    return config_dir(env) / ".credentials.json"


def login_times(path=None):
    """(refresh_expires_at_s, access_expires_at_s) of the Claude login, or (None, None). Times only: no token is read
    into anything that leaves this function."""
    p = Path(path) if path else creds_path()
    try:
        o = json.loads(p.read_text()).get("claudeAiOauth") or {}
    except (OSError, ValueError, AttributeError):
        return None, None
    def sec(v):
        return v / 1000.0 if isinstance(v, (int, float)) and v > 0 else None
    return sec(o.get("refreshTokenExpiresAt")), sec(o.get("expiresAt"))


def creds_fingerprint(path=None):
    """A change detector for the credentials file (size + mtime_ns + a hash), never its contents."""
    p = Path(path) if path else creds_path()
    try:
        st = p.stat()
        import hashlib
        return f"{st.st_size}:{st.st_mtime_ns}:{hashlib.sha256(p.read_bytes()).hexdigest()[:16]}"
    except OSError:
        return None


def login_state(now=None, path=None):
    """ok | expiring (within 72 h) | expired, from the refresh expiry alone (the watcher adds log evidence)."""
    now = time.time() if now is None else now
    ref, _ = login_times(path)
    if ref is None:
        return "expired", None
    if ref <= now:
        return "expired", ref
    return ("expiring" if ref - now <= EXPIRING_S else "ok"), ref


def clean(text):
    return _ANSI.sub("", _OSC8.sub(r"\1 ", text or ""))


def extract_url(text):
    """The sign-in link from the CLI's output: the OSC-8 target first, else the first https URL. None when absent or
    when its host is not one of Claude's (refused, never shown)."""
    m = _OSC8.search(text or "")
    cand = m.group(1) if m and m.group(1) else None
    if not cand:
        m2 = re.search(r"https://[^\s\x07\x1b]+", clean(text))
        cand = m2.group(0) if m2 else None
    return cand if cand and allowed_url(cand) else None


def allowed_url(url):
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def code_refusal(code):
    """None when the code has the expected shape, else the plain-words reason (shown as is by the clients)."""
    c = str(code or "").strip()
    if not c:
        return "No code was entered. Paste the code the sign-in page showed you."
    if not CODE_RE.match(c):
        return ("That doesn't look like the sign-in code. Copy the whole code from the page after you signed in, "
                "then paste it again.")
    return None


def failure_words(text):
    """The CLI's failure line turned into words for the person."""
    m = FAILED_RE.search(clean(text))
    why = (m.group(1).strip() if m else "").lower()
    if "400" in why or "invalid" in why or "expired" in why or "used" in why:
        return "That code was already used or expired. Tap Start again for a fresh one."
    return "Claude did not accept that sign-in. Tap Start again for a fresh one."


class Runner:
    """The real process side: a pty running the login command. Replaced in tests only by PATH (a fake `claude`)."""

    def __init__(self, argv, env):
        import pty
        self.pid, self.fd = pty.fork()
        if self.pid == 0:                          # child
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        self.buf = ""
        self._lock = threading.Lock()

    def read(self, wait):
        """Read what is there within `wait` s; returns False once the process side is closed."""
        try:
            r, _, _ = select.select([self.fd], [], [], wait)
        except (OSError, ValueError):
            return False
        if not r:
            return True
        try:
            d = os.read(self.fd, 4096)
        except OSError:
            return False
        if not d:
            return False
        with self._lock:
            self.buf += d.decode("utf-8", "replace")
        return True

    def write(self, text):
        os.write(self.fd, text.encode())

    def exited(self):
        try:
            p, st = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            return 0
        return os.waitstatus_to_exitcode(st) if p else None

    def kill(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                break
            time.sleep(0.2)
            if self.exited() is not None:
                break
        try:
            os.close(self.fd)
        except OSError:
            pass


class SignIn:
    """The one sign-in episode of this process. Thread-safe; the gateway calls it from an executor."""

    def __init__(self, env=None, clock=time.time, login_argv=None, verify_argv=None):
        self.env = dict(os.environ if env is None else env)
        self.clock = clock
        self.login_argv = login_argv or ["claude", "auth", "login", "--claudeai"]
        self.verify_argv = verify_argv or ["claude", "-p", "Reply with the single word OK."]
        self._lock = threading.Lock()
        self.ep = None                 # {id, url, started, expires, runner, state, reason, fp_before}

    # -------------------------------------------------------------- public

    def status(self):
        with self._lock:
            self._expire()
            state, ref = login_state(self.clock(), creds_path(self.env))
            out = {"state": state, "refresh_expires_at": _iso(ref)}
            ep = self.ep
            if ep and ep["state"] in ("awaiting_code", "signing_in"):
                out.update(state=ep["state"], episode=ep["id"], url=ep["url"], expires_at=_iso(ep["expires"]))
            elif ep and ep["state"] in ("signed_in", "failed") and self.clock() - ep["ended"] < EPISODE_TTL_S:
                out.update(state=ep["state"], episode=ep["id"])
                if ep["state"] == "failed":
                    out["reason"] = ep["reason"]
            return out

    def start(self):
        """(status, body). A live episode is handed back as is (one sign-in at a time; a second Start is not a
        second process)."""
        with self._lock:
            self._expire()
            ep = self.ep
            if ep and ep["state"] in ("awaiting_code", "signing_in"):
                return 200, {"episode": ep["id"], "url": ep["url"], "expires_at": _iso(ep["expires"])}
            try:
                runner = Runner(_resolved(self.login_argv, self.env), self.env)
            except OSError as e:
                return 503, {"error": f"could not start the sign-in: {type(e).__name__}"}
            url, prompt = None, False
            t1 = time.monotonic() + URL_WAIT_S
            while time.monotonic() < t1 and not (url and prompt):
                if not runner.read(0.3):
                    break
                url = url or extract_url(runner.buf)
                prompt = PROMPT_MARK in runner.buf
            if not url:
                host_seen = bool(re.search(r"https://", clean(runner.buf)))
                runner.kill()
                return 502, {"error": ("the sign-in link pointed at a host that is not Claude's; refused"
                                       if host_seen else "the sign-in command printed no link")}
            now = self.clock()
            self.ep = {"id": "ep_" + secrets.token_hex(6), "url": url, "started": now,
                       "expires": now + EPISODE_TTL_S, "runner": runner, "state": "awaiting_code",
                       "reason": None, "ended": None, "fp_before": creds_fingerprint(creds_path(self.env))}
            return 200, {"episode": self.ep["id"], "url": url, "expires_at": _iso(self.ep["expires"])}

    def code(self, episode, code):
        """(status, body): 200 signed_in | 409 not_sent | 422 failed. The code never leaves this frame."""
        with self._lock:
            self._expire()
            ep = self.ep
            if not ep or ep["state"] != "awaiting_code":
                return 409, {"result": "not_sent", "reason": "no sign-in waiting"}
            if str(episode or "") != ep["id"]:
                return 409, {"result": "not_sent", "reason": "that sign-in is no longer the current one"}
            why = code_refusal(code)
            if why:
                return 422, {"result": "failed", "reason": why}      # the episode stays open: paste it again
            ep["state"] = "signing_in"
            runner = ep["runner"]
        try:
            runner.write(str(code).strip() + "\r")
        except OSError:
            return self._end(ep, "failed", 422, "The sign-in stopped before the code reached it. Tap Start again.")
        code = None                                                    # noqa: F841 — not kept past the write
        mark = len(runner.buf)
        t1 = time.monotonic() + CODE_WAIT_S
        rc = None
        while time.monotonic() < t1:
            alive = runner.read(0.3)
            rc = runner.exited()
            tail = runner.buf[mark:]
            if FAILED_RE.search(clean(tail)):
                runner.kill()
                return self._end(ep, "failed", 422, failure_words(tail))
            if rc is not None or not alive:
                break
            if creds_fingerprint(creds_path(self.env)) not in (None, ep["fp_before"]):
                time.sleep(0.5)                                       # the new login is on disk: let it settle
                break
        if rc is None and creds_fingerprint(creds_path(self.env)) in (None, ep["fp_before"]):
            runner.kill()                                             # still running, nothing saved: give up
            return self._end(ep, "failed", 422, "Claude did not finish the sign-in in time. Tap Start again.")
        runner.kill()
        ok, why = self.verify(ep["fp_before"])
        if not ok:
            return self._end(ep, "failed", 422, why)
        return self._end(ep, "signed_in", 200, None)

    def verify(self, fp_before):
        """By effect: the credentials changed, their login is good for the future, and a real Claude answer."""
        path = creds_path(self.env)
        if creds_fingerprint(path) in (None, fp_before):
            return False, "The sign-in finished but no new login was saved. Tap Start again."
        ref, _ = login_times(path)
        if ref is None or ref <= self.clock():
            return False, "The new login is already out of date. Tap Start again."
        try:
            p = subprocess.run(_resolved(self.verify_argv, self.env), env=self.env, capture_output=True, text=True,
                               timeout=VERIFY_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return False, "The new login was saved, but Claude did not answer a test question. Tap Start again."
        if p.returncode != 0 or not (p.stdout or "").strip():
            return False, "The new login was saved, but Claude did not answer a test question. Tap Start again."
        return True, None

    def close(self):
        with self._lock:
            if self.ep and self.ep.get("runner") and self.ep["state"] in ("awaiting_code", "signing_in"):
                self.ep["runner"].kill()
                self.ep["state"], self.ep["ended"] = "failed", self.clock()
                self.ep["reason"] = "The sign-in was stopped. Tap Start again."

    # -------------------------------------------------------------- internals

    def _end(self, ep, state, status, reason):
        with self._lock:
            ep["state"], ep["reason"], ep["ended"] = state, reason, self.clock()
            ep["runner"] = None
        if state == "signed_in":
            return status, {"result": "signed_in"}
        return status, {"result": "failed", "reason": reason}

    def _expire(self):
        ep = self.ep
        if ep and ep["state"] == "awaiting_code" and self.clock() >= ep["expires"]:
            if ep.get("runner"):
                ep["runner"].kill()
            ep["state"], ep["ended"], ep["runner"] = "failed", self.clock(), None
            ep["reason"] = "The sign-in timed out. Tap Start again."


def _resolved(argv, env):
    """argv with its program found on the PATH this sign-in runs with (the gateway's own env), not the caller's."""
    import shutil
    found = shutil.which(argv[0], path=env.get("PATH"))
    return [found or argv[0]] + list(argv[1:])


def _iso(t):
    if t is None:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
