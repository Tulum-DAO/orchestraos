"""Native GPT-Live configuration (ported from the reviewed POC). The flag gates the service's live sessions; the relay
voice path and its vendor setting are untouched.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import protocol

FLAG = "ARTURO_NATIVE_GPTLIVE"
CLAIM_GATE_FLAG = "ARTURO_NATIVE_CLAIM_GATE"
PROMPT_FILE = Path(__file__).with_name("native_prompt.md")
DEFAULT_BACKEND_MODEL = "gpt-6-luna"                                          # answered E2 (10-14): available
BACKEND_MODEL = os.environ.get("ARTURO_NATIVE_BACKEND_MODEL", DEFAULT_BACKEND_MODEL)
VOICE = os.environ.get("ARTURO_NATIVE_VOICE", "marin")


def enabled():
    """OFF unless explicitly "1"."""
    return os.environ.get(FLAG, "") == "1"


def claim_gate_enabled():
    """ON unless explicitly "0" (the escape hatch named on the restart card)."""
    return os.environ.get(CLAIM_GATE_FLAG, "1") != "0"


def prompts(path=PROMPT_FILE):
    """{'live': str, 'backend': str} from the '## LIVE' and '## BACKEND' sections of native_prompt.md."""
    text = Path(path).read_text(encoding="utf-8")
    parts = {}
    for name in ("LIVE", "BACKEND"):
        m = re.search(rf"^## {name}\n(.*?)(?=^## |\Z)", text, flags=re.S | re.M)
        if not m or not m.group(1).strip():
            raise ValueError(f"native_prompt.md has no '## {name}' section")
        parts[name.lower()] = m.group(1).strip()
    return parts


def fenced(ctx):
    """The thread as past context that is over, then the boundary (thread_context.PAST_OPEN/PAST_CLOSE). An opening
    from an API route older than the fence gets it here, once: without it Arturo never greeted (probe 2026-11-25)."""
    from services.arturo import thread_context as tc
    if not ctx.startswith(tc.PAST_OPEN):
        ctx = f"{tc.PAST_OPEN}\n{ctx}"
    if not ctx.endswith(tc.PAST_CLOSE):
        ctx = f"{ctx}\n{tc.PAST_CLOSE}"
    return ctx


# The backend's copy of the thread (probes 2026-11-26): a 2,463-token opening added ~5.8k backend input tokens per
# delegation, about twice its size, because GPT-Live hands the backend its own context as well. The backend keeps the
# newest lines (what "that" or "it" points at); the live copy stays whole. "full" restores the whole copy, "0" none.
BACKEND_OPENING_ENV = "ARTURO_NATIVE_BACKEND_OPENING_TOKENS"
BACKEND_OPENING_TOKENS = 500


def backend_opening_budget():
    """Tokens of the thread the backend gets: an int >= 0, or None for the whole thread."""
    raw = os.environ.get(BACKEND_OPENING_ENV, "").strip().lower()
    if raw == "full":
        return None
    return int(raw) if raw.isascii() and raw.isdecimal() else BACKEND_OPENING_TOKENS   # "²" is a digit, not an int


def backend_context(ctx, budget):
    """The fenced thread cut to its header and the newest lines that fit `budget` tokens (at least the newest one)."""
    from services.arturo import thread_context as tc
    if budget is None or tc.estimate_tokens(ctx) <= budget:
        return ctx
    if budget == 0:
        return ""
    lines = ctx.split("\n")
    head, body = lines[:2], lines[2:-1]                 # PAST_OPEN + the THREAD header; PAST_CLOSE is lines[-1]
    keep, used = [], tc.estimate_tokens("\n".join(head + lines[-1:]))
    for line in reversed(body):
        used += tc.estimate_tokens(line) + 1
        if used > budget and keep:                       # the newest line always stays, even over budget
            break
        keep.insert(0, line)
    dropped = len(body) - len(keep)
    if not dropped:                                     # nothing to cut by line (one long line): keep it whole
        return ctx
    return "\n".join(head + [f"({dropped} older line(s) not shown)"] + keep + lines[-1:])


GREETED_START = ("START: the app has already greeted Shaw out loud for you (\"Hey Shaw.\"). Do not greet him again. "
                 "Wait for him to speak, then answer what he says.")


def session_start_frame(tools, voice=None, context="", fallback=False, greeted=False):
    """`context`: the thread above this call (call_context.opening). After the rules, but in LIVE before the closing
    START paragraph: the greet only fires when START is the last thing in the instructions (10-16 probe; the
    2026-11-25 probe with the thread after it never greeted), and only when the thread is fenced as over (fenced()).
    `greeted`: the app already played "Hey Shaw" at the tap; the closing START rule then says wait, not greet.
    `fallback`: the known-good delegation config, for the one retry after the provider rejects ours: the default backend
    model and only the baseline delegation keys. Any delegation override added later must be dropped here too."""
    p = prompts()
    live, backend = p["live"], p["backend"]
    if greeted:                                    # gm msg_689c4c9d: the app played the greeting; START stays LAST
        paras = live.strip().split("\n\n")
        if paras[-1].startswith("START:"):
            live = "\n\n".join(paras[:-1] + [GREETED_START])
    if context and context.strip():
        ctx = fenced(context.strip())
        paras = live.strip().split("\n\n")
        if paras[-1].startswith("START:"):
            live = "\n\n".join(paras[:-1] + [ctx, paras[-1]])
        else:
            live = f"{live}\n\n{ctx}"
        cut = backend_context(ctx, backend_opening_budget())
        if cut:
            backend = f"{backend}\n\n{cut}"
    return protocol.validate_client(protocol.session_start(
        instructions=live, tools=tools, backend_model=DEFAULT_BACKEND_MODEL if fallback else BACKEND_MODEL,
        backend_instructions=backend,
        voice=voice or VOICE, tool_choice="auto", parallel_tool_calls=False))


# ---- delegation settle/hold (gm msg_54cc2391). Shaw 10-14: "fast mode is awesome" -> FAST is the native default. ----
@dataclass(frozen=True)
class Settle:
    quiet_s: float = 0.8
    speak_or_s: float = 2.0
    hold_max_s: float = 8.0


SETTLE = Settle()
SETTLE_FAST = Settle(quiet_s=0.0, speak_or_s=0.0, hold_max_s=0.0)
