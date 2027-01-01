"""Per-call send ledger: one ask on a call sends one message, however many requests carry it.

The turn ledger (voice_guards.ToolDedupLedger) only sees ONE request. On an ElevenLabs call the same utterance
arrives as a partial and then as the full text (a partial that already dispatched a tool can't be cancelled), and
again when the caller repeats himself because he heard nothing. Each is a fresh request; ElevenLabs' history
holds only spoken text, never our tool results, so the brain sends again, each time reworded (2027-01-01 call
vc_f980737b1b77fbfa: the same ask reached one seat 4 times).

Rule: within TTL_S on the same call, the same send tool to the same recipient, while the caller's last utterance is
the same as or an extension of the one that already sent it (either way round, the shorter at least MIN_CHARS
long), returns the FIRST receipt instead of sending again. A new ask to the same recipient still goes.
Only a send that went out is recorded: a refused or failed one never blocks the retry.
"""
import re
import threading
import time

TTL_S = 180.0
MIN_CHARS = 12
MAX_CALLS = 64                  # calls kept (oldest dropped); a call's entries expire after TTL_S anyway

# send tool -> the argument naming who gets it (None = one fixed recipient)
SEND_TOOLS = {
    "agent_message": "to_agent",
    "inject_message": "session_name",
    "gm_command": None,
    "send_telegram": None,
}
# What each send tool returns when it WENT OUT (arturo-proxy.py execute_tool). Anything else (refused, missing
# argument, failed, blocked, "already handled") is not a send and never covers a retry.
_SENT = {
    "agent_message": ("message sent to ",),
    "inject_message": ("message injected into ",),
    "gm_command": ("gm has it", "gm says"),     # "that question already went to gm" is gm's own dedupe: no send
    "send_telegram": ("message sent to the operator on telegram",),
}
_QUEUED_INJECT = "is mid-turn: the message is queued"


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", str(text or "").lower())).strip()


def recipient(tool, args):
    if tool not in SEND_TOOLS:
        return None
    key = SEND_TOOLS[tool]
    if key is None:
        return tool
    value = (args or {}).get(key) if isinstance(args, dict) else None
    return str(value).strip().lower() or None if value is not None else None    # an id, kept exact (case aside)


def same_ask(a, b):
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= MIN_CHARS and long_.startswith(short)


def went_out(tool, result):
    text = str(result or "").strip().lower()
    if tool == "inject_message" and _QUEUED_INJECT in text and not text.startswith("failed"):
        return True
    return text.startswith(_SENT.get(tool, ()))


class CallSendLedger:
    def __init__(self, ttl_s=TTL_S, now=time.time):
        self.ttl_s = ttl_s
        self.now = now
        self._lock = threading.Lock()
        self._calls = {}            # call id -> [(ts, tool, recipient, utterance, receipt)]

    def _live(self, call_id, t):
        rows = [r for r in self._calls.get(call_id, []) if t - r[0] <= self.ttl_s]
        if rows:
            self._calls[call_id] = rows
        else:
            self._calls.pop(call_id, None)
        return rows

    def prior(self, call_id, tool, args, utterance):
        """The first receipt this ask already got on this call, or None (send it)."""
        who = recipient(tool, args)
        if not call_id or who is None or not _norm(utterance):
            return None
        t = self.now()
        with self._lock:
            for ts, tl, rc, said, receipt in self._live(call_id, t):
                if tl == tool and rc == who and same_ask(said, utterance):
                    return receipt
        return None

    def record(self, call_id, tool, args, utterance, result):
        who = recipient(tool, args)
        if not call_id or who is None or not _norm(utterance) or not went_out(tool, result):
            return False
        t = self.now()
        with self._lock:
            rows = self._live(call_id, t)
            if any(tl == tool and rc == who and same_ask(said, utterance) for _, tl, rc, said, _r in rows):
                return False                    # the first receipt stays the one a repeat gets
            rows.append((t, tool, who, str(utterance), str(result)[:400]))
            self._calls[call_id] = rows
            while len(self._calls) > MAX_CALLS:
                self._calls.pop(next(iter(self._calls)))
        return True


def replay_line(receipt):
    """What the brain gets instead of a second send: the first receipt, plainly marked as already done."""
    return ("ALREADY SENT on this call for this same ask (not sent again): " + str(receipt)
            + " Tell the caller it went through; do not send it again.")
