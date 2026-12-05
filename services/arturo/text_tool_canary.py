"""Daily canary: one text-Arturo turn that needs a tool, run through the text brain exactly as a chat turn is.

The text brain's tool turns failed for days (the follow-up round after any tool call was refused) and nothing
noticed, because a failed turn looks like a quiet one. This asks one question that needs a tool, as the operator
(principal "fleet"), with record=False (nothing is saved to any thread), and passes only when the turn answered
200, said something, and called the expected tool. Anything else is one alarm line to ARTURO_CANARY_ALARM_TO
(a fleet seat, by the message store) and exit 1; a pass prints one line and mails nobody.

    python3 -m services.arturo.text_tool_canary            # from the checkout the relay runs
"""
import importlib.util
import os
import sys
import time
from pathlib import Path

ASK_ENV, TOOL_ENV, ALARM_ENV = "ARTURO_CANARY_ASK", "ARTURO_CANARY_TOOL", "ARTURO_CANARY_ALARM_TO"
DEFAULT_ASK = "Is WhatsApp intake still running?"
DEFAULT_TOOL = "pipeline_status"
REPLY_MAX = 200                                   # the alarm quotes the start of a reply, never a whole one


def _load_proxy():
    path = Path(__file__).resolve().parent / "arturo-proxy.py"
    spec = importlib.util.spec_from_file_location("arturo_proxy_for_canary", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check(proxy, ask, tool, now=time.time):
    """(passed, one line). Never raises: a crash in the turn is a failed canary."""
    t0 = now()
    try:
        status, body = proxy.text_turn(ask, f"canary_{int(t0)}", principal="fleet", record=False)
    except Exception as e:  # noqa: BLE001 — the canary reports, it never crashes the cron
        return False, f"FAIL turn raised {type(e).__name__}: {str(e)[:REPLY_MAX]}"
    body = body or {}
    took = now() - t0
    reply = " ".join((body.get("reply_text") or "").split())
    tools = [str(t) for t in (body.get("tools_called") or [])]
    why = []
    if status != 200 or body.get("ok") is False or body.get("error"):
        why.append(f"status {status}" + (f" error {str(body.get('error'))[:REPLY_MAX]}" if body.get("error") else ""))
    if not reply:
        why.append("empty answer")
    if not any(t == tool or t.startswith(tool + "(") for t in tools):
        why.append(f"{tool} not called (called: {', '.join(tools) or 'none'})")
    head = f"ask {ask!r} {took:.1f}s"
    if why:
        return False, f"FAIL {head}: " + "; ".join(why) + (f" | reply: {reply[:REPLY_MAX]}" if reply else "")
    return True, f"PASS {head}: {tool} called; reply: {reply[:REPLY_MAX]}"


def _alarm(to, line):
    root = str(Path(__file__).resolve().parents[2])           # msg_store.py is code in the checkout
    if root not in sys.path:
        sys.path.insert(0, root)
    from msg_store import MessageStore
    MessageStore().send(from_agent="arturo", to_agent=to, type="status",
                        subject="ARTURO TEXT CANARY FAIL: a text turn that needs a tool did not answer", body=line)


def main(proxy=None, alarm=_alarm, out=print):
    ask = os.environ.get(ASK_ENV) or DEFAULT_ASK
    tool = os.environ.get(TOOL_ENV) or DEFAULT_TOOL
    passed, line = check(proxy or _load_proxy(), ask, tool)
    out(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + line)
    to = os.environ.get(ALARM_ENV)
    if not passed and to:
        try:
            alarm(to, line)
        except Exception as e:  # noqa: BLE001 — the printed line and the exit code still say it failed
            out(f"alarm not sent: {type(e).__name__}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
