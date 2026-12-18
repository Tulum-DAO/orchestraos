"""Arturo's "spending" tool group: the spending tracker's agent API (<home>/apps/spending-tracker, README "Agent API
+ MCP") as NATIVE tools on both of Arturo's paths (the relay proxy's TOOLS mechanism and the native GPT-Live boundary).
Arturo's Claude brain runs with --strict-mcp-config and no MCP servers, so the tracker's mcp_server.py is not the path.

One file, the same in both trees (services/arturo/spending_tools.py). What it guarantees, each with a test:
  G1  GENERATED: the group is built from GET <base>/api/agent/tools.json (no auth, no data), never hard-coded, so a tool
      the tracker adds appears without a code change. Names are namespaced spending_<name>, and every description says
      so. Nothing is fetched until arm(): a tracker that is down at startup leaves the group EMPTY (logged once), and
      it is retried lazily, in the background, with a backoff - Arturo's startup never waits on or crashes for it.
  G2  TOKEN BY PATH AT CALL TIME: the bearer is read from the token file on EVERY call (ARTURO_SPENDING_TOKEN_FILE,
      default the tracker's data/agent-token), never cached, never logged, never put in a prompt or a result.
      X-Agent-Source: arturo. Base URL: ARTURO_SPENDING_URL (default http://127.0.0.1:8760). Short timeouts.
  G3  VOICE RESULTS: one speakable sentence + the key numbers; the raw JSON only for lookups, bounded (RAW_MAX).
  G4  NEVER AUTO-CONFIRM: confirm / allow_duplicate (any boolean confirm*/allow_*/force* argument) are STRIPPED from
      what the model sends unless the tracker's own guard asked for them on an EARLIER caller turn of the SAME call
      (scope) for the SAME arguments, within CONFIRM_TTL_S, and the caller's words this turn say yes. A guard answer
      (duplicate:true, or the >$5,000 needs-confirm refusal) comes back as a QUESTION for the caller, never an action.
  G5  READ vs WRITE: a tool is a read only if it is one of KNOWN_READS (or the tracker marks it read-only) and takes
      no guard argument; anything else, including a tool the tracker adds later, is a WRITE (fail closed).
  G6  NO MONEY IN LOGS: amounts, merchants, notes and dates never reach a log or the native ledger. Logs carry only the
      tool name, read/write class, outcome (ok / duplicate-asked / confirm-asked / error:<code>) and the argument KEYS
      (log_line / log_args / log_result / ledger_args / ledger_result); each path routes its own generic tool logging
      for spending_* names through these.
  G7  TRACKER QUIRKS (docs/MCP.md): a duplicate is 200 ok:true with NOTHING saved, so it is said as "already logged"
      and asked about, never as saved; the 30/min write limit counts refused attempts and undos, so a 429 is said
      plainly and never retried; month_summary / search_transactions include pending bank rows unflagged, so their
      sentence says the figures may include pending charges.
"""
import hashlib
import json
import logging
import os
import re
import time

from services.arturo import agent_app_tools as _app
from services.arturo.agent_app_tools import outcome, text_outcome  # noqa: F401 - this module's public names

log = logging.getLogger("arturo.spending")

PREFIX = "spending_"
ENABLE_ENV = "ARTURO_SPENDING_TOOLS"                 # "0" = no spending group at all
URL_ENV = "ARTURO_SPENDING_URL"
TOKEN_FILE_ENV = "ARTURO_SPENDING_TOKEN_FILE"
DEFAULT_URL = "http://127.0.0.1:8760"
APP_PORT_ENV = "ARTURO_SPENDING_APP_PORT"           # the tracker's WEB app port, named so "the app on port N" maps here
DEFAULT_APP_PORT = "8460"
DEFAULT_TOKEN_FILE = os.path.expanduser("~/apps/spending-tracker/data/agent-token")   # the operator's own tracker; never a literal home
SOURCE = _app.SOURCE
SCHEMA_TIMEOUT_S = 2.0
CALL_TIMEOUT_S = 5.0
RETRY_S = (10.0, 30.0, 120.0, 300.0)                 # lazy retry backoff while the tracker is down
REFRESH_S = 600.0                                    # re-read tools.json this often once loaded (new tools appear)
RAW_MAX = 1200                                       # bound on the raw JSON handed to the model
CONFIRM_TTL_S = 180.0
KNOWN_READS = frozenset({"list_upcoming", "month_summary", "search_transactions", "list_options"})
_GUARD_RE = _app.GUARD_RE
_YES_RE = re.compile(r"\b(yes|yeah|yep|yup|sure|correct|confirm(?:ed)?|go ahead|do it|save it|that'?s right|"
                     r"ok(?:ay)?|absolutely|definitely|please do|s[ií])\b", re.I)
_NO_START_RE = re.compile(r"^\W*(no|nope|nah|don'?t|do not|never|cancel|stop|wait|hold on)\b", re.I)
_NO_ANY_RE = re.compile(r"\b(not right|not correct|wrong|don'?t|do not|cancel|never ?mind)\b", re.I)
_MONEY_RE = re.compile(r"\$[\d,]+(?:\.\d+)?")


def enabled():
    return SpendingTools.enabled()


def base_url():
    return SpendingTools.base_url()


def token_file():
    return SpendingTools.token_file()


def _read_token():
    """Read at call time, every call (rotation takes effect on the next call). Never logged."""
    return _app.read_token(token_file())


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _money(v):
    try:
        return f"${abs(float(v)):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def said_yes(words):
    """The caller's own words this turn read as a yes (and do not open with a no)."""
    w = (words or "").strip()
    return bool(w) and bool(_YES_RE.search(w)) and not _NO_START_RE.match(w) and not _NO_ANY_RE.search(w)


class SpendingTools(_app.AgentAppTools):
    """G1, G2, G5, G6 come from agent_app_tools.AgentAppTools (A1-A4); the guards (G4), the tracker's quirks (G7) and
    the spoken results (G3) are this class's own."""
    PREFIX = PREFIX
    ENABLE_ENV = ENABLE_ENV
    URL_ENV = URL_ENV
    TOKEN_FILE_ENV = TOKEN_FILE_ENV
    DEFAULT_URL = DEFAULT_URL
    DEFAULT_TOKEN_FILE = DEFAULT_TOKEN_FILE
    KNOWN_READS = KNOWN_READS
    LOG_TAG = "spending"
    UNAVAILABLE_LOG = "spending tracker tools unavailable"
    LOADED_LOG = "spending tools loaded from tracker"
    log = log
    SCHEMA_TIMEOUT_S, CALL_TIMEOUT_S, RETRY_S, REFRESH_S = SCHEMA_TIMEOUT_S, CALL_TIMEOUT_S, RETRY_S, REFRESH_S

    def __init__(self, clock=time.time, schema_timeout=SCHEMA_TIMEOUT_S, call_timeout=CALL_TIMEOUT_S,
                 retry_s=RETRY_S, refresh_s=REFRESH_S, confirm_ttl_s=CONFIRM_TTL_S):
        super().__init__(clock=clock, schema_timeout=schema_timeout, call_timeout=call_timeout, retry_s=retry_s,
                         refresh_s=refresh_s)
        self.confirm_ttl_s = confirm_ttl_s
        self._pending = {}               # (scope, remote, args_sha) -> {"flags", "turn", "exp", "guard"}

    @classmethod
    def describe(cls, remote, fn, entry):
        props = entry["parameters"].get("properties") if isinstance(entry["parameters"].get("properties"), dict) else {}
        for f in entry["flags"]:
            props[f] = dict(props[f], description=(
                "Only after the caller said yes to the question this tool asked on an earlier turn; set any other "
                "time it is ignored. " + str(props[f].get("description") or "")).strip())
        app_port = re.sub(r"[^0-9]", "", os.environ.get(APP_PORT_ENV, "")) or DEFAULT_APP_PORT
        kind = ("READ-ONLY lookup: changes nothing." if entry["read"] else
                "CHANGES the spending tracker. If the result asks a question, ask the caller and wait for "
                "their answer; never confirm on their behalf.")
        return (f"[spending group = the owner's FINANCE APP (also called the spending tracker or money app; its web "
                f"app is on port {app_port}): accounts, balance, transactions, budgets, bills. A question about "
                f"the finance app, money or a balance is answered with these tools directly; never hand it to gm. "
                f"This is the tracker's '{remote}' tool, namespaced as {PREFIX}{remote}. {kind}] "
                f"{str(fn.get('description') or '')[:900]}")

    # ---- one call (G2-G4) ---------------------------------------------------------------------------------------
    def call(self, name, args, scope=None, turn_key=None, caller_words=None, call_id=None):
        """Run one spending tool. scope = the call/conversation (+ principal) a confirmation is bound to; turn_key =
        the caller's current turn (a confirmation is honoured only on a LATER turn than the one that asked);
        caller_words = the caller's own words this turn (must say yes); call_id is not used by the tracker. Returns
        a compact dict, never raises."""
        t = self._tools.get(name)
        if t is None:
            self.trace.append((name, "unknown"))
            return self._out(False, name, "The spending tracker doesn't have that tool right now.", error="UNKNOWN_TOOL")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return self._out(False, name, "Those arguments weren't understood.", error="BAD_ARGUMENTS")
        flags = t["flags"]
        base = {k: v for k, v in args.items() if k not in flags}
        asked = {k for k in flags if args.get(k) is True}
        key = (scope, t["remote"], _sha(base))
        granted = set()
        if asked:
            granted = self._redeem(key, asked, turn_key, caller_words)
            if asked - granted:
                self.trace.append((name, "stripped:" + ",".join(sorted(asked - granted))))
        body = dict(base, **{f: True for f in granted})
        status, data = self._post(t["remote"], body)
        out = self._result(name, t, key, granted, status, data, turn_key)
        self.trace.append((name, "guard:" + out["guard"] if out.get("needs_answer") else
                           ("ok" if out["ok"] else out.get("error", "failed"))))
        log.info(self.log_line(name, args, out))
        return self._scrub(out)

    def _redeem(self, key, asked, turn_key, caller_words):
        scope = key[0]
        with self._lock:
            now = self.clock()
            for k in [k for k, p in self._pending.items() if p["exp"] <= now]:
                del self._pending[k]
            p = self._pending.get(key)
            if (scope is None or p is None or turn_key is None or p["turn"] == turn_key
                    or not said_yes(caller_words)):
                return set()
            del self._pending[key]       # single use
            return set(asked) & p["flags"]

    def _issue(self, key, flags, turn_key):
        if key[0] is None:
            return
        with self._lock:
            self._pending[key] = {"flags": frozenset(flags), "turn": turn_key, "exp": self.clock() + self.confirm_ttl_s}

    def _result(self, name, t, key, granted, status, data, turn_key):
        if not isinstance(data, (dict, list)):
            data = {"result": data}
        err = str(data.get("error") or "") if isinstance(data, dict) else ""
        if status == -1:
            return self._out(False, name, "I can't use the spending tracker: its access key isn't readable.",
                             error="NO_TOKEN")
        if status == 0:
            return self._out(False, name, "I couldn't reach the spending tracker just now.", error="TRACKER_DOWN")
        if status == 401:
            return self._out(False, name, "The spending tracker refused Arturo's access key.", error="UNAUTHORIZED")
        if status == 429:                # attempts (even refused ones and undos) count: never retried here
            return self._out(False, name, "Too many changes in a minute; try again shortly.", error="RATE_LIMITED")
        if status == 400 and "confirm" in t["flags"] and re.search(r"confirm\s*=\s*true|unusually large", err, re.I):
            self._issue(key, set(granted) | {"confirm"}, turn_key)
            amt = _MONEY_RE.search(err)
            q = (f"That's {amt.group(0) if amt else 'a large amount'}, which is unusually large. "
                 f"Did I hear that right, should I save it?")
            return self._question(name, "confirm", q, {"amount": amt.group(0) if amt else None})
        if status != 200:
            return self._out(False, name, f"The tracker said: {err[:200] or f'error {status}'}", error=f"HTTP_{status}")
        if isinstance(data, dict) and data.get("duplicate") is True and "allow_duplicate" in t["flags"]:
            self._issue(key, set(granted) | {"allow_duplicate"}, turn_key)
            tx = data.get("transaction") or {}
            what = " ".join(x for x in (_money(tx.get("amount")) if tx.get("amount") is not None else "",
                                        f"at {tx['description']}" if tx.get("description") else "",
                                        f"on {tx['date']}" if tx.get("date") else "") if x)
            q = (f"That looks already logged: {what or 'the same transaction'} went in a few minutes ago, so nothing "
                 f"new was added. Should I log it again anyway?")
            return self._question(name, "duplicate", q, {"amount": tx.get("amount"), "existing_id": tx.get("id")})
        if isinstance(data, dict) and data.get("ok") is False:
            return self._out(False, name, str(data.get("message") or data.get("error") or "Nothing was changed.")[:200],
                             error="NOT_DONE")
        say, nums = summarize(t["remote"], data)
        out = self._out(True, name, say, numbers=nums)
        if t["read"]:
            out["data"] = _bounded(data)
        else:
            out["wrote"] = True
        return out

    @staticmethod
    def _out(ok, name, say, error=None, numbers=None):
        o = {"ok": bool(ok), "tool": name, "say": say}
        if numbers:
            o["numbers"] = numbers
        if error:
            o["error"] = error
        return o

    @staticmethod
    def _question(name, guard, q, numbers):
        return {"ok": False, "tool": name, "needs_answer": True, "guard": guard, "question": q, "say": q,
                "numbers": {k: v for k, v in numbers.items() if v is not None},
                "next": "Ask the caller this question and stop. Call again only after they say yes, on their next turn."}


PENDING_NOTE = " These figures may include pending charges."


def _bounded(data):
    s = json.dumps(data, separators=(",", ":"), default=str)
    return s if len(s) <= RAW_MAX else s[:RAW_MAX] + "...(truncated)"


def summarize(remote, d):
    """(one speakable sentence, key numbers) for a tracker result. Unknown tools use the tracker's message."""
    if not isinstance(d, dict):
        return "Done.", {}
    if remote == "list_upcoming":
        items = d.get("items") or []
        due = [i for i in items if not i.get("paid")]
        overdue = [i for i in due if i.get("overdue")]
        nums = {"days": d.get("days"), "items": len(items), "unpaid": len(due), "overdue": len(overdue),
                "unpaid_bills_total": d.get("unpaid_bills_total"), "expected_income_total": d.get("expected_income_total")}
        nxt = sorted(due, key=lambda i: str(i.get("date")))[:1]
        tail = (f" Next up: {nxt[0].get('name')} {_money(nxt[0].get('amount'))} on {nxt[0].get('date')}." if nxt else "")
        return (f"In the next {d.get('days')} days you have {len(due)} unpaid item{'s' if len(due) != 1 else ''}"
                f"{f', {len(overdue)} overdue' if overdue else ''}: {_money(d.get('unpaid_bills_total') or 0)} in bills "
                f"and {_money(d.get('expected_income_total') or 0)} expected in.{tail}"), nums
    if remote == "month_summary":
        cats = d.get("by_category") or []
        top = cats[0] if cats and isinstance(cats[0], dict) else None
        nums = {k: d.get(k) for k in ("month", "income", "spending", "net", "current_balance",
                                       "projected_end_of_month_balance") if d.get(k) is not None}
        net = d.get("net") or 0
        tail = ""
        if top:
            tn = top.get("name") or top.get("category")
            ta = top.get("amount", top.get("total"))
            if tn is not None and ta is not None:
                tail = f" Biggest category: {tn} at {_money(ta)}."
        return (f"For {d.get('month')} you've spent {_money(d.get('spending') or 0)} and taken in "
                f"{_money(d.get('income') or 0)}, net {'+' if net >= 0 else '-'}{_money(net)}.{tail}{PENDING_NOTE}"), nums
    if remote == "search_transactions":
        tx = d.get("transactions") or []
        nums = {"count": d.get("count", len(tx)), "total": d.get("total"), "more": bool(d.get("more"))}
        lead = "; ".join(f"{_money(t.get('amount'))} {t.get('description') or ''} on {t.get('date')}".replace("  ", " ")
                         for t in tx[:3])
        return (f"Found {nums['count']} transaction{'s' if nums['count'] != 1 else ''}"
                f"{' (more not shown)' if nums['more'] else ''}, totalling {_money(d.get('total') or 0)}."
                f"{' Latest: ' + lead + '.' if lead else ''}{PENDING_NOTE}"), nums
    if remote == "list_options":
        nums = {"categories": len(d.get("categories") or []), "accounts": len(d.get("accounts") or []),
                "recurring": len(d.get("recurring") or [])}
        return (f"The tracker has {nums['categories']} categories, {nums['accounts']} accounts and {nums['recurring']} "
                f"recurring items."), nums
    nums = {k: d.get(k) for k in ("action_id", "undone_action_id", "transaction_id") if d.get(k) is not None}
    tx = d.get("transaction") if isinstance(d.get("transaction"), dict) else None
    if tx and tx.get("amount") is not None:
        nums["amount"] = tx.get("amount")
    msg = str(d.get("message") or "").strip()
    return (msg[:240] + ("" if msg.endswith(".") else ".")) if msg else "Done.", nums


def render_text(out):
    """The relay's string form of a result (its tool results are text): failure prefixes match _tool_ok's."""
    if out.get("needs_answer"):
        return f"ASK FIRST: {out['question']} (Ask the caller and stop; call again only after they say yes.)"
    if not out.get("ok"):
        return f"ERROR: spending tracker: {out.get('say')}"
    s = out.get("say") or "Done."
    if out.get("numbers"):
        s += " Numbers: " + json.dumps(out["numbers"], separators=(",", ":"), default=str)
    if out.get("data"):
        s += " Data: " + out["data"]
    return s
