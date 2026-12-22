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
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

EPISODE_TTL_S = 600
URL_WAIT_S = 30
CODE_WAIT_S = 90
SETTLE_S = 5                     # after a new login lands, how long the CLI may take to exit on its own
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


def login_mark(path=None):
    """The login's own expiry: refreshTokenExpiresAt, else expiresAt for a CLI that writes no refresh expiry."""
    ref, acc = login_times(path)
    return ref if ref is not None else acc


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
    if "\\" in url or any(ord(ch) < 33 for ch in url):
        return False                               # a backslash or control char parses differently in a browser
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
        # openpty + Popen, not pty.fork: the gateway calls this from an executor thread, and a fork() in a threaded
        # process can deadlock the child before exec (Popen's fork_exec is C-level and safe). The CLI needs no
        # controlling terminal: lab 12-22 (CLI 2.1.284) printed the link and the prompt on a pty without one.
        master, slave = os.openpty()
        try:
            self.proc = subprocess.Popen(argv, env=env, stdin=slave, stdout=slave, stderr=slave,
                                         start_new_session=True, close_fds=True)
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.pid, self.fd = self.proc.pid, master
        self.buf = ""
        self._lock = threading.Lock()
        self.closed = False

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
        return self.proc.poll()                    # Popen reaps once and never signals a reused pid after

    def kill(self):
        for stop in (self.proc.terminate, self.proc.kill):
            if self.proc.poll() is not None:
                break
            stop()
            try:
                self.proc.wait(0.5)
            except subprocess.TimeoutExpired:
                pass
        if not self.closed:
            self.closed = True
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
                prompt = PROMPT_MARK in runner.buf
                if prompt:                                 # the whole link is printed before the prompt
                    url = extract_url(runner.buf.split(PROMPT_MARK)[0])
            if not url:
                host_seen = bool(re.search(r"https://", clean(runner.buf)))
                runner.kill()
                return 502, {"error": ("the sign-in link pointed at a host that is not Claude's; refused"
                                       if host_seen else "the sign-in command printed no link")}
            now = self.clock()
            self.ep = {"id": "ep_" + secrets.token_hex(6), "url": url, "started": now,
                       "expires": now + EPISODE_TTL_S, "runner": runner, "state": "awaiting_code",
                       "reason": None, "ended": None, "fp_before": creds_fingerprint(creds_path(self.env)),
                       "mark_before": login_mark(creds_path(self.env))}
            sweep = threading.Timer(EPISODE_TTL_S + 1, self._sweep)    # an abandoned sign-in ends on time too
            sweep.daemon = True
            sweep.start()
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
            return self._sign_in(ep, runner, code)
        except Exception as e:  # noqa: BLE001 — never leave the episode in signing_in: it would block every Start
            runner.kill()
            return self._end(ep, "failed", 422, f"The sign-in stopped unexpectedly ({type(e).__name__}). Tap Start again.")

    def _sign_in(self, ep, runner, code):
        """Type the code, wait for a NEW login, verify it. Runs outside the lock; `ep` is in signing_in."""
        try:
            runner.write(str(code).strip() + "\r")      # one write + CR: the real CLI submits it (lab 12-22, out2)
        except OSError:
            runner.kill()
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
            if self._advanced(ep):                                    # the NEW login is on disk: let the CLI finish
                t3 = time.monotonic() + SETTLE_S
                while runner.exited() is None and time.monotonic() < t3:
                    if not runner.read(0.2):
                        time.sleep(0.05)                              # pty closed: no busy spin until the reap
                break
        t2 = time.monotonic() + 2
        while rc is None and not alive and time.monotonic() < t2:    # the pty closed first: reap the exit
            time.sleep(0.05)
            rc = runner.exited()
        if rc is None and not self._advanced(ep):
            runner.kill()                                             # still running, nothing saved: give up
            return self._end(ep, "failed", 422, "Claude did not finish the sign-in in time. Tap Start again.")
        runner.kill()
        ok, why = self.verify(ep)
        if not ok:
            return self._end(ep, "failed", 422, why)
        return self._end(ep, "signed_in", 200, None)

    def _advanced(self, ep):
        """The credentials file holds a NEW login: it changed AND its expiry moved past the one at Start. A rewrite
        with the same expiry (another seat refreshing its access token mid-sign-in) is not a sign-in."""
        path = creds_path(self.env)
        if creds_fingerprint(path) in (None, ep["fp_before"]):
            return False
        mark = login_mark(path)
        return mark is not None and (ep["mark_before"] is None or mark > ep["mark_before"])

    def verify(self, ep):
        """By effect: a new login (later expiry than at Start), good for the future, and a real Claude answer."""
        path = creds_path(self.env)
        if not self._advanced(ep):
            return False, "The sign-in finished but no new login was saved. Tap Start again."
        if (login_mark(path) or 0) <= self.clock():
            return False, "The new login is already out of date. Tap Start again."
        try:
            p = run_probe(self.verify_argv, self.env, VERIFY_TIMEOUT_S)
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

    def _sweep(self):
        with self._lock:
            self._expire()

    def _expire(self):
        ep = self.ep
        if ep and ep["state"] == "awaiting_code" and self.clock() >= ep["expires"]:
            if ep.get("runner"):
                ep["runner"].kill()
            ep["state"], ep["ended"], ep["runner"] = "failed", self.clock(), None
            ep["reason"] = "The sign-in timed out. Tap Start again."


#: Credentials that would let `claude -p` answer without the login being checked: never passed to the test call.
_OTHER_CREDS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX")


def login_only_env(env):
    """The env for a `claude -p` that must prove the LOGIN works: no API key, token or cloud provider switch."""
    return {k: v for k, v in env.items() if k not in _OTHER_CREDS}


def run_probe(argv, env, timeout):
    """`claude -p` with the login only, from an empty directory (no project's hooks or settings)."""
    import tempfile
    e = login_only_env(env)
    with tempfile.TemporaryDirectory(prefix="claude-auth-") as d:
        return subprocess.run(_resolved(argv, e), env=e, cwd=d, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)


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
