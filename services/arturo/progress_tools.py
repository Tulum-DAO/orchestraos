"""Arturo's "progress" tool group: the owner's private Progress app (life planning and daily check-ins) through its
agent API, as NATIVE tools on both of Arturo's paths, like the spending group (agent_app_tools.AgentAppTools gives
generation from tools.json, lazy retry, the token read per call, fail-closed read/write and keys-only logs).

What this group adds, each with a test (test_progress_tools.py, native/tests/test_progress_native.py):
  P1  OFF UNLESS TURNED ON: ARTURO_PROGRESS_TOOLS=1 arms it; unset or 0 = no group at all (the rollback switch).
      Base URL ARTURO_PROGRESS_URL (default http://127.0.0.1:8770), token ARTURO_PROGRESS_TOKEN_FILE (default the app's
      data/agent-token). Both are config, never a literal path in a call site.
  P2  IDEMPOTENT WRITES: when a tool takes `idempotency_key`, Arturo fills it and the model never sees or sets it: the
      native path uses the model's tool-call id; the relay (whose brains do not hand a call id to execute_tool) uses a
      hash of principal + conversation + the caller's turn + tool + arguments, so the same write asked twice in one
      turn is one write. A call that loses its connection is retried ONCE with the SAME key (the app returns the
      stored receipt); nothing else is ever retried.
  P3  NEVER INFER, NEVER FORCE: a 409 (already_answered / stale_version / idempotency_key_reused) or a 422
      (unknown_fields / invalid_field) comes back as a QUESTION for the owner with the app's own sentence, never an
      automatic retry with new values. Every description says an answer is recorded only when the owner says it.
  P4  VOICE RESULTS: the app's one-sentence `message` is what Arturo says; a read also carries its bounded data.
  P5  NO WORDS IN LOGS: the base's keys-only rule (a `note` value never reaches a log or ledger).
"""
import hashlib
import json
import logging
import os

from services.arturo import agent_app_tools as _app

log = logging.getLogger("arturo.progress")

PREFIX = "progress_"
ENABLE_ENV = "ARTURO_PROGRESS_TOOLS"                 # "1" = on; unset or "0" = no progress group at all
URL_ENV = "ARTURO_PROGRESS_URL"
TOKEN_FILE_ENV = "ARTURO_PROGRESS_TOKEN_FILE"
DEFAULT_URL = "http://127.0.0.1:8770"
DEFAULT_TOKEN_FILE = os.path.expanduser("~/apps/progress/data/agent-token")
KNOWN_READS = frozenset({"get_today", "list_pending"})
IDEMPOTENCY_ARG = "idempotency_key"
RAW_MAX = 1200                                       # bound on the raw JSON handed to the model
RECEIPT_KEYS = ("receipt_id", "state", "resource_id", "version", "day_id", "answered", "target")   # ids and counts only
GUARD_409 = {"already_answered": "already answered", "stale_version": "changed since it was read",
             "idempotency_key_reused": "already sent with different details"}


def _without_key(args):
    return {k: v for k, v in args.items() if k != IDEMPOTENCY_ARG} if isinstance(args, dict) else args


def _key(*parts):
    return "arturo-" + hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:40]


class ProgressTools(_app.AgentAppTools):
    PREFIX = PREFIX
    ENABLE_ENV = ENABLE_ENV
    DEFAULT_ENABLED = False
    URL_ENV = URL_ENV
    TOKEN_FILE_ENV = TOKEN_FILE_ENV
    DEFAULT_URL = DEFAULT_URL
    DEFAULT_TOKEN_FILE = DEFAULT_TOKEN_FILE
    KNOWN_READS = KNOWN_READS
    LOG_TAG = "progress"
    UNAVAILABLE_LOG = "progress app tools unavailable"
    LOADED_LOG = "progress tools loaded from the app"
    log = log

    @classmethod
    def describe(cls, remote, fn, entry):
        props = entry["parameters"].get("properties") if isinstance(entry["parameters"].get("properties"), dict) else {}
        entry["keyed"] = IDEMPOTENCY_ARG in props
        if entry["keyed"]:                           # P2: Arturo fills it; the model never sees or invents it
            del props[IDEMPOTENCY_ARG]
            req = entry["parameters"].get("required")
            if isinstance(req, list):
                entry["parameters"]["required"] = [r for r in req if r != IDEMPOTENCY_ARG]
        kind = ("READ-ONLY lookup: changes nothing." if entry["read"] else
                "CHANGES the owner's Progress app. Call it only with what the owner himself just said (his own "
                "words, e.g. that he moved toward or away); never infer, guess or fill in an answer. If the result "
                "asks a question, ask the owner and wait; never retry with different values on his behalf.")
        return (f"[progress group = the owner's private PROGRESS app (life planning and daily check-ins). A question "
                f"about Progress, his check-ins or what is pending there is answered with these tools directly; "
                f"never hand it to gm. This is the app's '{remote}' tool, namespaced as {PREFIX}{remote}. {kind}] "
                f"{str(fn.get('description') or '')[:900]}")

    # ---- one call (P2-P4) -------------------------------------------------------------------------------------
    def call(self, name, args, scope=None, turn_key=None, caller_words=None, call_id=None):
        """Run one Progress tool. call_id = the model's tool-call id (native); without it the key is the turn-scoped
        hash (relay). Returns a compact dict, never raises."""
        t = self._tools.get(name)
        if t is None:
            self.trace.append((name, "unknown"))
            return self._out(False, name, "The Progress app doesn't have that tool right now.", error="UNKNOWN_TOOL")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return self._out(False, name, "Those arguments weren't understood.", error="BAD_ARGUMENTS")
        body = {k: v for k, v in args.items() if k != IDEMPOTENCY_ARG}         # never the model's own key
        if t.get("keyed"):
            if not call_id and (scope is None or turn_key is None):
                # no call id, conversation or caller words to key it on: a fixed key would replay an old receipt
                return self._out(False, name, "I can't save that safely from here; nothing was changed.",
                                 error="NO_KEY")
            body[IDEMPOTENCY_ARG] = (_key("call", call_id) if call_id else
                                     _key(scope, turn_key, t["remote"], body))
        status, data = self._post(t["remote"], body)
        if status == 0 and (t["read"] or t.get("keyed")):
            self.trace.append((name, "retry-same-key"))                        # P2: once, same body, same key
            status, data = self._post(t["remote"], body)
        out = self._result(name, t, status, data)
        self.trace.append((name, "guard:" + out["guard"] if out.get("needs_answer") else
                           ("ok" if out["ok"] else out.get("error", "failed"))))
        self.log.info(self.log_line(name, args, out))
        return self._scrub(out)

    def _result(self, name, t, status, data):
        if not isinstance(data, (dict, list)):
            data = {"result": data}
        d = data if isinstance(data, dict) else {}
        code = str(d.get("error") or d.get("code") or "")
        msg = str(d.get("message") or "").strip()[:240]
        if status == -1:
            return self._out(False, name, "I can't use the Progress app: its access key isn't readable.",
                             error="NO_TOKEN")
        if status == 0:
            return self._out(False, name, "I couldn't reach the Progress app just now.", error="APP_DOWN")
        if status == 401:
            return self._out(False, name, "The Progress app refused Arturo's access key.", error="UNAUTHORIZED")
        if status in (409, 422):
            why = GUARD_409.get(code) or ("not something the app accepts" if status == 422 else "not saved")
            q = msg or f"The Progress app said that's {why}."
            return {"ok": False, "tool": name, "needs_answer": True, "guard": code or f"http_{status}", "question": q,
                    "say": q, "next": "Tell the owner what the app said and ask what he wants. Do not call it again "
                                      "with different values unless he says them."}
        if status != 200:
            return self._out(False, name, msg or f"The Progress app said: error {status}", error=f"HTTP_{status}")
        if d.get("ok") is False:
            return self._out(False, name, msg or "Nothing was changed.", error="NOT_DONE")
        if not msg and not t["read"] and d.get("answered") is not None and d.get("target") is not None:
            msg = f"Saved, {d['answered']} of {d['target']}"                  # the guide's "Saved · 4 of 6"
        out = self._out(True, name, (msg + ("" if not msg or msg.endswith((".", "?", "!")) else ".")) or "Done.")
        if t["read"]:
            s = json.dumps(data, separators=(",", ":"), default=str)
            out["data"] = s if len(s) <= RAW_MAX else s[:RAW_MAX] + "...(truncated)"
        else:
            out["wrote"] = True
            receipt = {k: d[k] for k in RECEIPT_KEYS if k in d and isinstance(d[k], (str, int, float, bool))}
            if receipt:
                out["receipt"] = receipt
        return out

    @staticmethod
    def _out(ok, name, say, error=None):
        o = {"ok": bool(ok), "tool": name, "say": say}
        if error:
            o["error"] = error
        return o

    # The model's own idempotency_key is never used (P2): it is not part of what the call is, in logs or the ledger
    # (a repeated tool-call id with and without it is the same call).
    def log_args(self, name, args):
        return super().log_args(name, _without_key(args))

    @staticmethod
    def ledger_args(args):
        return _app.AgentAppTools.ledger_args(_without_key(args))

    @staticmethod
    def text_outcome(text):
        t = str(text or "")
        if t.startswith("ASK FIRST:"):
            return "asked"
        return _app.text_outcome(t)


def render_text(out):
    """The relay's string form of a result (its tool results are text): failure prefixes match _tool_ok's."""
    if out.get("needs_answer"):
        return f"ASK FIRST: {out['question']} ({out['next']})"
    if not out.get("ok"):
        return f"ERROR: Progress app: {out.get('say')}"
    s = out.get("say") or "Done."
    if out.get("receipt"):
        s += " Receipt: " + json.dumps(out["receipt"], separators=(",", ":"), default=str)
    if out.get("data"):
        s += " Data: " + out["data"]
    return s
