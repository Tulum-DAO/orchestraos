"""The Brain seam — Arturo's conversational turn behind one interface (hackathon track T2).

    ApiBrain      today's Gemini OpenAI-compat path (BYO GEMINI_API_KEY)
    RuntimeBrain  shells the CLI you are already logged in to (claude -p / agy / codex exec)
                  with the SAME system prompt + tool schema; tools ride in the prompt as a JSON
                  envelope protocol because the CLIs have no function-calling API.
    NullBrain     no key AND no authed CLI: the service still boots, /health says so, every turn
                  answers with the fix instead of a traceback.

Selection: config `[arturo] brain = "auto" | "api" | "runtime"` (env ORCHESTRA_ARTURO_BRAIN).
auto = api if a key is present, else the first authed CLI from the runtime catalog
(config/providers.json filtered by [runtimes] enabled), else none.

Every implementation returns the OpenAI response SHAPE arturo-proxy already reads:
    resp.choices[0].message.content / .tool_calls[i].id/.type/.function.name/.function.arguments
    resp.choices[0].finish_reason
    stream=True -> iterator of chunks with .choices[0].delta.content
so the five call sites in arturo-proxy.py are one-line swaps (`brain.complete(...)`).
"""
from __future__ import annotations

import contextvars
import json
import logging
import threading
import os
import re
import unicodedata
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterable, Optional

log = logging.getLogger("arturo.brain")

BRAIN_MODES = ("auto", "api", "runtime")
DEFAULT_RUNTIME_TIMEOUT_S = 120.0
STREAM_CHUNK_CHARS = 48

# codex exec never honoured the prose-only tool_protocol_block (measured 2026-09-19: 0/3, and it
# FABRICATED actions instead of admitting no tool call happened). `codex exec --output-schema`
# constrains its final response; paired with the SAME prompt block this reliably produces the
# envelope. OpenAI strict mode requires additionalProperties:false on every object, which makes a
# free-form `arguments` object illegal — so this schema carries arguments_json (a JSON-encoded
# STRING) instead, decoded back to the common shape in parse_cli_reply. Claude and gemini never
# see either file; it is wired in only on the codex branch of runtime_command, only when tools ride
# the turn (a plain conversational turn must stay prose, not an empty forced envelope).
#
# Two variants: the prompt's own "you must call a tool" wording (tool_choice="required") is a
# REQUEST the model can still ignore — measured 1/3 clean. `tool_calls.minItems: 1` is a
# STRUCTURAL guarantee the API enforces, not a suggestion — measured 5/5. So tool_choice=="required"
# gets the minItems schema; every other turn gets the general one that allows an empty tool_calls.
CODEX_TOOL_SCHEMA = Path(__file__).parent / "codex_tool_schema.json"
CODEX_TOOL_SCHEMA_REQUIRED = Path(__file__).parent / "codex_tool_schema_required.json"

# codex exec is an agent with tools of its own, and everything Arturo sends arrives as ONE user
# message, so "you can call these tools" read as a claim it had no reason to trust. Measured on
# staging (2026-09-30, Arturo's exact prompt, "check which agents are running"): it ran its OWN
# sandboxed shell every time (blocked by bwrap in the container), sometimes emitted a correct
# Arturo call and then kept going, and ended on "I can't access the live agent registry" — 0/3
# useful. Its shell off + this note, before the tool list and again last: 5/5 tool calls, 6-11s
# instead of 15-20s; chat turns stayed text (3/3); follow-ups answered from the TOOL RESULT (3/3).
CODEX_TOOLS_NOTE = (
    "CODEX NOTE: your own shell and built-in tools are switched off here. The tools listed under "
    "## Tools are real and connected: Arturo runs them OUTSIDE your sandbox as soon as you return them. "
    "To use one, put it in tool_calls (arguments_json = its arguments as a JSON string) and leave text empty; "
    "the result comes back to you as a TOOL RESULT line. Never say a listed tool is unavailable or not "
    "connected. Answer in text only when no tool is needed or after the results are in.")

# The codex twin of claude's `--tools ""`: Arturo runs the tools. The config form, never
# `--disable <name>` — an installed codex that does not know a feature name fails hard on
# --disable ("Unknown feature flag") but ignores an unknown config key.
def _named(text):
    """CODEX_TOOLS_NOTE in the assistant's current name (assistant_name.py); imported late, so this module
    loads on its own."""
    from services.arturo import assistant_name
    return assistant_name.named(text)


CODEX_NO_OWN_TOOLS = ["-c", "features.shell_tool=false", "-c", "features.unified_exec=false"]

NULL_REASON = ("No brain configured: set GEMINI_API_KEY (api brain) or log in to one agent CLI "
               "(claude / codex / agy) and restart the assistant (`orchestra up`). `orchestra doctor` shows which CLIs are "
               "installed and authed; see docs/ARTURO.md.")


# --- response shape ------------------------------------------------------------------------

def _tool_call(name: str, arguments, cid: Optional[str] = None):
    args = arguments if isinstance(arguments, str) else json.dumps(arguments or {})
    return SimpleNamespace(id=cid or f"call_{uuid.uuid4().hex[:12]}", type="function",
                           function=SimpleNamespace(name=name, arguments=args))


def make_response(content: Optional[str], tool_calls=None, finish_reason: Optional[str] = None):
    tcs = list(tool_calls) if tool_calls else None
    msg = SimpleNamespace(role="assistant", content=content, tool_calls=tcs)
    fr = finish_reason or ("tool_calls" if tcs else "stop")
    return SimpleNamespace(choices=[SimpleNamespace(index=0, message=msg, finish_reason=fr)])


def make_chunk(text: str):
    return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=SimpleNamespace(content=text),
                                                    finish_reason=None)])


def _chunked(text: str, n: int = STREAM_CHUNK_CHARS) -> Iterable[str]:
    for i in range(0, len(text), n):
        yield text[i:i + n]


# --- transcript rendering (messages -> one CLI prompt) --------------------------------------

def render_transcript(messages: list) -> tuple[str, str]:
    """Split OpenAI-style messages into (system_text, transcript_prompt). The transcript keeps
    user / assistant / tool-call / tool-result order and ends with an open `ASSISTANT:` turn."""
    system, lines = [], []
    for m in messages or []:
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, list):   # multimodal parts -> text parts only
            content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
        content = (content or "").strip()
        if role == "system":
            if content:
                system.append(content)
        elif role == "user":
            lines.append(f"USER: {content}")
        elif role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {}) if isinstance(tc, dict) else getattr(tc, "function", None)
                name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "?")
                args = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "{}")
                lines.append(f"ASSISTANT (tool call): {json.dumps({'name': name, 'arguments': _loads_or_raw(args)})}")
            if content:
                speaker = "ASSISTANT"
                if m.get("answered_by"):
                    speaker = (f"ASSISTANT (answered earlier by {m['answered_by']}, before the "
                               f"operator switched models)")
                lines.append(f"{speaker}: {content}")
        elif role == "tool":
            lines.append(f"TOOL RESULT ({m.get('name') or m.get('tool_call_id') or 'tool'}): {content}")
    lines.append("ASSISTANT:")
    return "\n\n".join(system), "\n".join(lines)


def _loads_or_raw(s):
    if isinstance(s, (dict, list)):
        return s
    try:
        return json.loads(s or "{}")
    except Exception:  # noqa: BLE001
        return s


def tool_protocol_block(tools: list, tool_choice=None) -> str:
    """The function-calling protocol for CLIs that have none: reply with ONLY a JSON envelope to
    call tools, plain text otherwise. Schema is the same OpenAI tool list the ApiBrain sends."""
    if not tools:
        return ""
    out = ["## Tools",
           "You can call tools. To call one or more, reply with ONLY this JSON object (no prose, no code fence):",
           '{"tool_calls":[{"name":"<tool name>","arguments":{...}}]}',
           "Each result comes back as a `TOOL RESULT (<name>):` line; then answer the user in plain text.",
           "Never claim an action happened unless its TOOL RESULT is in the transcript."]
    if tool_choice == "required":
        out.append("For THIS turn you must call at least one tool — a plain-text answer is not accepted.")
    out.append("")
    out.append("Available tools (name — description; parameters as JSON schema):")
    for t in tools:
        fn = t.get("function", t)
        params = fn.get("parameters") or {"type": "object", "properties": {}}
        out.append(f"- {fn.get('name')} — {fn.get('description', '').strip()}")
        out.append(f"  parameters: {json.dumps(params, separators=(',', ':'))}")
    return "\n".join(out)


# --- parsing the CLI's answer ---------------------------------------------------------------

# What the operator sees when the CLI emitted tool-call markup we cannot turn into a call.
# Saying nothing would drop the turn; printing the markup is the defect this replaces.
NATIVE_MARKUP_FALLBACK = "Sorry — I garbled that one. Ask me again?"
UNREADABLE_RETRY = ("(system) Your last reply could not be read: it was neither a valid JSON tool-call envelope nor "
                    "a plain-text answer. Reply again with EITHER only the JSON envelope (valid JSON, every quote "
                    "inside a string escaped) OR a plain-text answer to the operator.")
_SECRET_RE = re.compile(r"(sk-)[A-Za-z0-9_-]{6,}|((?:KEY|TOKEN|SECRET|PASSWORD)[A-Z_]*=)\S+", re.I)


def redact(text: str) -> str:
    """For a log line: API keys and KEY=value pairs blanked."""
    return _SECRET_RE.sub(lambda m: (m.group(1) + "[redacted]") if m.group(1) else (m.group(2) + "[redacted]"),
                          text or "")

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _find_envelope(text: str) -> Optional[dict]:
    """First JSON object in `text` that carries a `tool_calls` list. Tries the whole string,
    then fenced blocks, then a brace-balanced scan (models add prose around the envelope)."""
    cands = [text.strip()] + [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    cands.append(text[start:i + 1])
                    break
        start = text.find("{", start + 1)
    for c in cands:
        try:
            obj = json.loads(c)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
            return obj
    return None


# A CLI that is ALSO a tool-using agent sometimes answers in its NATIVE tool-call syntax
# instead of the JSON envelope the prompt asks for. That text carries no "tool_calls" key, so
# it used to fall through as the assistant's CONTENT — the operator saw raw markup on the
# Arturo home, and GET /api/arturo/threads stored it as the thread's snippet (found by effect
# on release sha 4ec0229 running the run-of-show's own beat-3.1 prompt, 2026-09-19).
_INVOKE_RE = re.compile(r'<invoke\s+name="([^"]*)"\s*>(.*?)</invoke>', re.S)
_PARAM_RE = re.compile(r'<parameter\s+name="([^"]*)"\s*>(.*?)</parameter>', re.S)
# A partial emission never closes its </invoke>; still markup, still must not be printed.
_INVOKE_OPEN_RE = re.compile(r'<invoke\s+name="[^"]*"\s*>')


def _coerce(raw: str):
    """Parameter bodies arrive as text. Give back the JSON value when it plainly is one, so a
    count reads as 30 and not "30"; otherwise the string, stripped."""
    v = raw.strip()
    try:
        return json.loads(v)
    except Exception:  # noqa: BLE001
        return v


def _find_native_calls(text: str) -> list:
    """Tool calls expressed as the CLI's native in-voke/parameter tag blocks (the tag name is
    written broken HERE on purpose: an unbroken one makes this file a court-guard tripwire for
    anyone quoting it; the regexes above carry the real thing).
    Returns [] when the text merely TALKS about the syntax — the opening tag must be present."""
    calls = []
    for name, body in _INVOKE_RE.findall(text):
        if not name.strip():
            continue
        args = {k: _coerce(v) for k, v in _PARAM_RE.findall(body)}
        calls.append(_tool_call(name.strip(), args))
    return calls


def _looks_like_native_markup(text: str) -> bool:
    return bool(_INVOKE_OPEN_RE.search(text))


def _is_unassigned(ch: str) -> bool:
    """Unassigned or private-use codepoints: never text anyone meant to write."""
    return unicodedata.category(ch) in ("Cn", "Co")


def _script(ch: str) -> str:
    """Latin, or the first word of the character's Unicode name ('CJK', 'CYRILLIC', ...)."""
    if not ch.isalpha():
        return ""
    name = unicodedata.name(ch, "")
    return "LATIN" if name.startswith("LATIN") else name.split(" ")[0]


def clean_codex_text(text: str) -> str:
    """A codex reply with a degenerate tail cut off, and no unassigned codepoints.

    Seen on staging (2026-09-30), inside a schema-valid envelope: the answer, then a stray "}"
    — the model closing JSON it was already inside — then glitch tokens and its own reasoning
    ("…your day starting?}\U0005f7c2 恒一 Erotiske?… Actually schema should valid JSON only…").
    Rare (0/12 replays), but shown and saved to the thread, where it derailed the next turn. So:
    a "}" whose tail holds an unassigned codepoint, or switches a Latin answer into other
    scripts, ends the reply there. Braces in ordinary text, and replies written in another
    language, are left alone."""
    if not text:
        return text
    at = 0
    while True:
        i = text.find("}", at)
        if i < 0:
            break
        head, tail = text[:i], text[i + 1:]
        head_letters = [c for c in head if c.isalpha()]
        latin_head = bool(head_letters) and sum(_script(c) == "LATIN" for c in head_letters) >= 0.8 * len(head_letters)
        foreign_tail = sum(1 for c in tail if _script(c) not in ("", "LATIN"))
        if any(_is_unassigned(c) for c in tail) or (latin_head and foreign_tail >= 3):
            log.warning(f"codex reply cut at a degenerate tail ({len(tail)} chars dropped)")
            text = head
            break
        at = i + 1
    return "".join(c for c in text if not _is_unassigned(c)).strip()


# The opener of a protocol envelope. Text from here on is the model calling tools, never prose.
_ENVELOPE_OPEN_RE = re.compile(r'\{\s*"tool_calls"\s*:')
_CLOSER = {"{": "}", "[": "]"}
_FENCE_OPEN_TAIL_RE = re.compile(r"```[A-Za-z]*\s*$")


def _repair_envelope(s: str) -> Optional[dict]:
    """The envelope starting at s[0] with MISSING object closes put back, or None.

    Operator report 2026-10-08: a claude brain emitted a two-call envelope one "}" short (the
    second call's object never closed before "]}"); json.loads refused it and the operator got
    the raw JSON as Arturo's reply. Only that kind of slip is repaired: a "]" reached while an
    object is still open closes the object(s) first. Nothing is ever appended at the end: an
    envelope that stops early is a CUT-OFF reply (a CLI at its output limit), and closing it
    would run calls the model never finished — kill_agent with no arguments, a half-written
    send_telegram. Those, and a "}" where a list should close, are not guessed at."""
    out, stack, in_str, esc = [], [], False, False
    for ch in s:
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch == "]":
            while stack and stack[-1] == "{":
                out.append(_CLOSER[stack.pop()])
            if not stack:
                return None
            stack.pop()
        elif ch == "}":
            if not stack or stack[-1] != "{":
                return None
            stack.pop()
        out.append(ch)
        if not stack:
            break
    if in_str or stack:
        return None
    try:
        obj = json.loads("".join(out))
    except Exception:  # noqa: BLE001
        return None
    return obj if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list) else None


def without_envelope(text: str) -> str:
    """For a reply that cannot run tools: the prose before any envelope, or the fallback
    sentence when there is none. The envelope itself is never shown."""
    m = _ENVELOPE_OPEN_RE.search(text or "")
    if not m:
        return text
    # A fenced envelope leaves its opening fence behind; it is not prose either.
    prose = _FENCE_OPEN_TAIL_RE.sub("", text[:m.start()]).strip()
    return prose or NATIVE_MARKUP_FALLBACK


def parse_cli_reply(text: str):
    text = (text or "").strip()
    env = _find_envelope(text) if "tool_calls" in text else None
    if env is None:
        m = _ENVELOPE_OPEN_RE.search(text)
        if m:
            env = _repair_envelope(text[m.start():])
            if env is None:
                return make_response(without_envelope(text), None, "stop")
    if env is None:
        # No JSON envelope. Before treating this as prose, check whether it is the CLI's own
        # tool-call syntax: honour the intent when it names a tool, and NEVER print the markup.
        if _looks_like_native_markup(text):
            native = _find_native_calls(text)
            if native:
                return make_response(None, native, "tool_calls")
            return make_response(NATIVE_MARKUP_FALLBACK, None, "stop")
        return make_response(text, None, "stop")
    calls = []
    for tc in env["tool_calls"]:
        if not isinstance(tc, dict) or not tc.get("name"):
            continue
        args = tc.get("arguments")
        if args is None and "arguments_json" in tc:      # codex --output-schema envelope
            args = _loads_or_raw(tc.get("arguments_json") or "{}")
        calls.append(_tool_call(str(tc["name"]), args or {}, tc.get("id")))
    if not calls:
        # codex's schema always carries a "text" field for the no-call case; other runtimes
        # never emit one, so falling back to the raw string preserves today's behaviour for them.
        fallback = env.get("text")
        return make_response(clean_codex_text(fallback) if isinstance(fallback, str) else text, None, "stop")
    return make_response(None, calls, "tool_calls")


# --- runtime command table ------------------------------------------------------------------

#: The CLI runtimes Arturo can run as its brain. providers.json also declares seat-only
#: runtimes (grok); those are never offered, validated or picked as a brain.
BRAIN_RUNTIMES = ("claude", "gemini", "codex")


class UnsupportedRuntime(Exception):
    pass


@dataclass
class CommandSpec:
    argv: list
    stdin: Optional[str] = None
    output_file: Optional[Path] = None       # codex writes the last message here
    env_unset: list = field(default_factory=list)


def runtime_command(runtime: str, cli: str, system: str, prompt: str, model: str = "",
                    scratch: Optional[Path] = None, use_schema: bool = False,
                    require_tool_call: bool = False) -> CommandSpec:
    """One non-interactive, tool-less, session-less invocation per runtime id (the ids are the
    runtime catalog's: claude / gemini / codex; `cli` is that provider's binary)."""
    if runtime == "claude":
        # --tools "" : the brain answers in text; Arturo runs its own tools. --strict-mcp-config +
        # --setting-sources "" : no MCP servers / hooks / plugins spin up (measured 5.1s -> 2.7s).
        argv = [cli, "-p", "--no-session-persistence", "--tools", "", "--strict-mcp-config",
                "--setting-sources", "", "--system-prompt", system]
        if model:
            argv.append(f"--model={model}")
        return CommandSpec(argv=argv, stdin=prompt, env_unset=["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"])
    if runtime == "gemini":
        # agy --print swallows the next bare arg as the prompt, so the prompt is attached with `=`.
        argv = [cli, f"--print={system}\n\n{prompt}"]
        if model:
            argv.append(f"--model={model}")
        return CommandSpec(argv=argv, stdin=None)
    if runtime == "codex":
        out = Path(tempfile.mkstemp(prefix="arturo-codex-", suffix=".txt", dir=str(scratch) if scratch else None)[1])
        argv = [cli, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "--color", "never",
                *CODEX_NO_OWN_TOOLS]
        stdin = f"{system}\n\n{prompt}"
        if use_schema:
            schema = CODEX_TOOL_SCHEMA_REQUIRED if require_tool_call else CODEX_TOOL_SCHEMA
            argv += ["--output-schema", str(schema)]
            # Before the tool list, and last — where it was measured.
            stdin = stdin.replace("Available tools (name", f"{_named(CODEX_TOOLS_NOTE)}\n\nAvailable tools (name", 1)
            stdin = f"{stdin.rstrip()}\n\n{_named(CODEX_TOOLS_NOTE)}\n"
        if model:
            argv.append(f"--model={model}")
        argv += ["-o", str(out), "-"]
        return CommandSpec(argv=argv, stdin=stdin, output_file=out)
    raise UnsupportedRuntime(runtime)


# A non-zero exit whose output reads like a login problem (expired OAuth, logged out, 401).
_AUTH_FAILURE_RE = re.compile(r"authenticat|log ?in|logged out|oauth|unauthori[sz]ed|\b401\b|session expired|/login",
                              re.IGNORECASE)


class CliFailed(RuntimeError):
    """The CLI exited non-zero. `auth` = its output reads like a login failure. The message
    carries the CLI's own words for the LOG; callers must never show it to the operator."""

    def __init__(self, cli: str, returncode: int, output: str):
        self.returncode = returncode
        self.auth = bool(_AUTH_FAILURE_RE.search(output or ""))
        super().__init__(f"{cli} exited {returncode}: {(output or '').strip()[:300]}")


# Every agent CLI Arturo starts runs without the CLI's auto-memory. Started from the service's working directory,
# the claude CLI otherwise sends that directory's auto-memory index with every prompt (measured ~3.7K tokens), and
# `--setting-sources ""` does not stop it: it is not Arturo's context, and it changes whenever a note is saved.
CLI_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


def cli_env(unset=()) -> dict:
    """This process's environment minus `unset`, plus CLI_ENV: what an agent CLI Arturo starts runs with."""
    env = dict(os.environ)
    for k in unset:
        env.pop(k, None)
    env.update(CLI_ENV)
    return env


def run_command(spec: CommandSpec, timeout: float) -> str:
    env = cli_env(spec.env_unset)
    try:
        r = subprocess.run(spec.argv, input=spec.stdin, capture_output=True, text=True,
                           timeout=timeout, env=env, cwd=tempfile.gettempdir())
        if spec.output_file is not None:
            try:
                text = spec.output_file.read_text()
            except FileNotFoundError:
                text = ""
            if text.strip():
                return text
        if r.returncode != 0:
            # Non-zero is a failure EVEN WITH stdout: `claude -p` with an expired OAuth session exits 1
            # and prints the error on stdout, which used to come back as the brain's answer.
            raise CliFailed(spec.argv[0], r.returncode, f"{r.stdout or ''}\n{r.stderr or ''}")
        return r.stdout or ""
    finally:
        _discard_output_file(spec)


def _discard_output_file(spec: CommandSpec) -> None:
    """runtime_command made spec.output_file with mkstemp; whoever built the spec removes it."""
    if spec.output_file is not None:
        try:
            spec.output_file.unlink()
        except OSError:
            pass


# --- per-turn routing (DEC-1790669162399904) --------------------------------------------------

# Set by a STRICT (explicitly chosen) brain when it fails, so the turn can answer with an error
# instead of recording the brain's apology prose as a reply. Read by arturo-proxy's text_turn.
TURN_FAILURE: contextvars.ContextVar = contextvars.ContextVar("arturo_turn_failure", default=None)
# This turn's caller posts the reply itself (the native after-call answer, text_turn record=False): every brain, the
# default too, signals its failure through TURN_FAILURE instead of letting its apology pass as the answer.
STRICT_TURN: contextvars.ContextVar = contextvars.ContextVar("arturo_strict_turn", default=False)

# A leading alphanumeric keeps a value from ever reading as a flag, whatever the argv form.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")
API_PROVIDER = "api"


class ModelNotAllowed(ValueError):
    """A requested (provider, model) is outside the catalog allow-list or malformed."""


class ProviderUnavailable(RuntimeError):
    def __init__(self, provider: str, reason: str):
        super().__init__(f"{provider}: {reason}")
        self.provider = provider
        self.reason = reason


LIVE_CATALOG_FILENAME = "model-catalog-live.json"


def load_model_catalog(path, live_path=None) -> dict:
    """{provider id: [model ids]} — the STATIC list in providers.json, plus whatever the
    operator's own CLIs reported live.

    The picker shows what the login can actually run (api/src/routes/model-catalog.ts probes
    the CLIs and caches the ids here), so validating against the static list alone would 502
    on every model the static list had not heard of — offering a model and then refusing it.
    A missing or unreadable live file just means static-only; it is a cache, never a
    requirement."""
    data = json.loads(Path(path).read_text())
    catalog = {p["id"]: [m["id"] for m in (p.get("model_catalog") or {}).get("static", [])]
               for p in data.get("providers", []) if p.get("id") in BRAIN_RUNTIMES}
    live = _load_live_catalog(live_path if live_path is not None
                              else Path(path).parent.parent / "state" / LIVE_CATALOG_FILENAME)
    for provider, ids in live.items():
        if provider not in catalog:
            continue  # a provider the registry does not declare is not routable
        known = catalog[provider]
        seen = set(known)
        known.extend(i for i in ids if isinstance(i, str) and i and i not in seen and not seen.add(i))
    return catalog


def load_default_models(path) -> dict:
    """{provider: model id} — each login's OWN default, as its CLI reported it to the probe.
    Login-specific (one box's codex default was gpt-6.1-sol, another's gpt-6-astra), so it is
    never written down. Absent = unknown, never a failure."""
    try:
        data = json.loads(Path(path).read_text())
    except Exception:  # noqa: BLE001 — a cache, not a requirement
        return {}
    defaults = data.get("defaults")
    if not isinstance(defaults, dict):
        return {}
    return {k: v for k, v in defaults.items() if isinstance(k, str) and isinstance(v, str) and v}


def _is_default_model(model) -> bool:
    return not model or model.endswith("-cli-default")


def effective_brain(describe: dict, defaults: dict) -> dict:
    """{provider, model} for what ACTUALLY answers: a default model is named by the probe, so
    "" / *-cli-default / the probed name are one identity and default turns never look like a
    switch against each other."""
    if describe.get("kind") == "runtime":
        provider, model = describe.get("runtime") or "", describe.get("model") or ""
    else:
        provider, model = "api", describe.get("model") or ""
    if _is_default_model(model):
        model = (defaults or {}).get(provider, "")
    return {"provider": provider, "model": model}


_RUNTIME_PRETTY = {"claude": "Claude", "gemini": "Gemini", "codex": "Codex"}

_EARLIER_REPLIES = ("Replies marked 'answered earlier by' another model came from that model before "
                    "the operator switched: treat them as accurate for that model, and don't bring "
                    "them up unless asked. That marking is for you only — never mention that the "
                    "model was switched, or which model said what, unless the operator asks.")
# The facts go in; the instruction is to answer with the model alone. "Say exactly that" after
# "— no API key is involved" had every answer to "what model?" end in "No API key is involved."
_ANSWER_SHAPE = ("If asked what model you are, just name the model in a short sentence, and don't mention the "
                 "CLI or API keys unless asked how you are connected. Never claim another "
                 "provider or a 'layer'.")


def identity_line(describe: dict, default_model=None) -> str:
    """One sentence, by effect, about what is generating this very reply. A default model is
    named when the probe knows it; when it does not, the brain is told to say so — told only
    "you are Codex", it guessed "GPT-6" (2026-09-30)."""
    if describe.get("kind") == "runtime":
        runtime = describe.get("runtime", "")
        pretty = _RUNTIME_PRETTY.get(runtime, runtime)
        model = describe.get("model", "")
        cli = describe.get("cli", pretty.lower())
        if not _is_default_model(model):
            what = f"{pretty} ({model})"
        elif default_model:
            what = f"{pretty} ({default_model})"
        else:
            what = (f"{pretty} on the CLI's default model — you do not know its exact name, so say "
                    f"that rather than guessing one")
        return (f"YOUR BRAIN (by effect): you are thinking with {what}, running through the "
                f"operator's own logged-in {cli} CLI rather than an API key. {_ANSWER_SHAPE} "
                f"{_EARLIER_REPLIES}")
    if describe.get("kind") == "api":
        return (f"YOUR BRAIN (by effect): you are thinking with the {describe.get('model', 'configured')} "
                f"API model via the operator's API key. {_ANSWER_SHAPE} {_EARLIER_REPLIES}")
    return ("YOUR BRAIN (by effect): no brain is configured yet (no API key and no logged-in CLI); "
            "if asked, say so plainly and point at `orchestra doctor`.")


_CHAT_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name")


def api_messages(messages) -> list:
    """Messages as an OpenAI-compatible API accepts them: chat fields only. A reply from an
    earlier model has no speaker line to carry that, so the note goes at the head of its text."""
    out = []
    for m in messages or []:
        msg = {k: m[k] for k in _CHAT_FIELDS if k in m}
        if m.get("answered_by") and isinstance(msg.get("content"), str):
            msg["content"] = (f"[answered earlier by {m['answered_by']}, before the operator "
                              f"switched models] {msg['content']}")
        out.append(msg)
    return out


def _load_live_catalog(path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except Exception:  # noqa: BLE001 — absent/corrupt cache = static only, never a failure
        return {}
    providers = data.get("providers")
    return providers if isinstance(providers, dict) else {}


def validate_model(provider: str, model: str, catalog: dict) -> None:
    """Empty model = the provider's own default. Anything else must be a catalog id AND well-shaped."""
    model = model or ""
    if provider == API_PROVIDER:
        if model:
            raise ModelNotAllowed("the api provider takes only its configured model in v1")
        return
    if provider not in catalog:
        raise ModelNotAllowed(f"unknown provider {provider!r}")
    if not model:
        return
    if not MODEL_ID_RE.match(model) or model not in catalog[provider]:
        raise ModelNotAllowed(f"model {model!r} is not in the {provider} catalog")


class BrainPool:
    """One brain per (provider, model), built on demand. Pool brains are STRICT: they report
    failure through TURN_FAILURE. The process default brain is NOT here; it stays the module global."""

    def __init__(self, probes: Callable[[], list], api_key: str = "", api_model: str = "gemini-2.5-flash",
                 api_factory: Optional[Callable] = None, runner: Callable = run_command):
        self._probes = probes
        self._api_key = api_key
        self._api_model = api_model
        self._api_factory = api_factory or (lambda key, model: ApiBrain(key, model))
        self._runner = runner
        self._lock = threading.Lock()
        self._brains: dict = {}

    def get(self, provider: str, model: str = "") -> "Brain":
        key = (provider, model or "")
        with self._lock:
            if key in self._brains:
                return self._brains[key]
            if provider == API_PROVIDER:
                if not self._api_key:
                    raise ProviderUnavailable(provider, "no API key is set")
                b = self._api_factory(self._api_key, self._api_model)
            else:
                row = next((p for p in (self._probes() or []) if p.get("id") == provider), None)
                if not row or not row.get("installed"):
                    raise ProviderUnavailable(provider, "its CLI is not installed on this machine")
                if row.get("authed") is not True:
                    raise ProviderUnavailable(provider, "its CLI is installed but not logged in")
                b = RuntimeBrain(provider, row["cli"], model or "", runner=self._runner, strict=True)
            self._brains[key] = b
            return b


# --- the brains -----------------------------------------------------------------------------

class Brain:
    kind = "abstract"
    model = ""

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None):
        raise NotImplementedError

    def describe(self) -> dict:
        return {"kind": self.kind, "model": self.model}


class ApiBrain(Brain):
    """Today's path: Gemini's OpenAI-compatible endpoint through the openai client."""
    kind = "api"

    def __init__(self, api_key: str, model: str, base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"):
        from openai import OpenAI   # imported here so a keyless install never needs it at boot
        self.model = model
        self._client = OpenAI(api_key=api_key, base_url=base_url)

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None):
        kw = dict(model=self.model, messages=api_messages(messages), max_tokens=max_tokens,
                  temperature=temperature)
        if tools:
            kw["tools"] = tools
            kw["tool_choice"] = tool_choice or "auto"
        if stream:
            kw["stream"] = True
        if timeout is not None:
            kw["timeout"] = timeout
        return self._client.chat.completions.create(**kw)

    def describe(self):
        return {"kind": "api", "model": self.model, "provider": "gemini"}


class RuntimeBrain(Brain):
    """Shells the authed CLI. Tools ride in the system prompt as the JSON-envelope protocol."""
    kind = "runtime"

    def __init__(self, runtime: str, cli: str, model: str = "", runner: Callable = run_command,
                 timeout: float = DEFAULT_RUNTIME_TIMEOUT_S, strict: bool = False):
        self.runtime = runtime
        self.strict = strict
        self.cli = cli
        self.model = model or f"{runtime}-cli-default"
        self._model_flag = model
        self._run = runner
        self._timeout = timeout

    def _text(self, messages, tools, tool_choice, timeout) -> str:
        system, prompt = render_transcript(messages)
        block = tool_protocol_block(tools, tool_choice)
        if block:
            system = f"{system}\n\n{block}" if system else block
        spec = runtime_command(self.runtime, self.cli, system, prompt, self._model_flag,
                               use_schema=bool(block), require_tool_call=(tool_choice == "required"))
        try:
            return self._run(spec, timeout or self._timeout)
        finally:
            # run_command removes it too, but an injected runner does not: every codex turn through
            # one used to leave an empty arturo-codex-*.txt in /tmp (96 on the VPS by 11-06).
            _discard_output_file(spec)

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None, _asked_again=False):
        try:
            text = self._text(messages, tools, tool_choice, timeout)
        except Exception as e:  # noqa: BLE001 — a CLI hiccup is a sentence, not a 500
            log.error(f"runtime brain ({self.runtime}) failed: {e}")
            logged_out = isinstance(e, CliFailed) and e.auth
            if self.strict or STRICT_TURN.get():
                TURN_FAILURE.set({"code": "brain_failed", "provider": self.runtime, "model": self._model_flag,
                                  **({"reason": "not_logged_in"} if logged_out else {})})
            # The detail goes to the LOG above and NEVER into the reply: a CalledProcessError
            # stringifies to the whole argv, which carries --system-prompt followed by Arturo's
            # entire system prompt, and truncating to 200 chars only cuts it off mid-prompt
            # (byte-captured: fixtures/runtime_error_reply.txt). It reached the operator's
            # screen and persisted as the thread snippet. The operator gets prose.
            if logged_out:
                text = (f"My {self.runtime} brain isn't logged in any more: the {self.cli} CLI's session "
                        f"expired. Log in again (run `{self.cli}` in a terminal on this machine and sign "
                        f"in), or pick another brain.")
            else:
                text = (f"My {self.runtime} brain did not answer that time — the {self.cli} CLI "
                        f"exited unexpectedly. Try that again, and run `orchestra doctor` if it "
                        f"keeps happening.")
            tools = None
        if stream or not tools:
            clean = without_envelope(text.strip())
            if clean == NATIVE_MARKUP_FALLBACK and STRICT_TURN.get():     # only a tool call, none offered
                TURN_FAILURE.set({"code": "brain_failed", "provider": self.runtime, "model": self._model_flag})
            if stream:
                return (make_chunk(c) for c in _chunked(clean))
            return make_response(clean, None, "stop")
        out = parse_cli_reply(text)
        if out.choices[0].message.content == NATIVE_MARKUP_FALLBACK and not _asked_again:
            # A reply that is neither a readable tool call nor prose: once, say so and ask again, rather than
            # ending the turn on "I garbled that one" (seen mid-task after two tool rounds).
            log.warning(f"runtime brain ({self.runtime}): unreadable reply, asking again: {redact(text)[:400]!r}")
            again = list(messages) + [{"role": "user", "content": UNREADABLE_RETRY}]
            return self.complete(again, tools=tools, tool_choice=tool_choice, max_tokens=max_tokens,
                                 temperature=temperature, timeout=timeout, model=model, _asked_again=True)
        if out.choices[0].message.content == NATIVE_MARKUP_FALLBACK and STRICT_TURN.get():
            TURN_FAILURE.set({"code": "brain_failed", "provider": self.runtime, "model": self._model_flag})
        return out

    def describe(self):
        return {"kind": "runtime", "runtime": self.runtime, "cli": self.cli, "model": self.model}


class NullBrain(Brain):
    kind = "none"
    model = "none"

    def __init__(self, reason: str = NULL_REASON):
        self.reason = reason

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None):
        text = f"I can't think yet. {self.reason}"
        if STRICT_TURN.get():
            TURN_FAILURE.set({"code": "no_brain"})
        if stream:
            return (make_chunk(c) for c in _chunked(text))
        return make_response(text, None, "stop")

    def describe(self):
        return {"kind": "none", "model": "none", "reason": self.reason}


class FallbackBrain(Brain):
    """The install brain when it is a named CLI brain: the CLI answers; when its turn fails, the fallback (the API
    brain) answers that turn instead of the CLI's apology, and the swap is logged (INSTALL-BRAIN-FALLBACK), never
    silent. The primary runs strict so its failure is seen; the caller's turn state is left as it was."""

    def __init__(self, primary: Brain, fallback: Brain):
        self.primary = primary
        self.fallback = fallback
        self.kind = primary.kind
        self.model = primary.model
        for attr in ("runtime", "cli"):
            if hasattr(primary, attr):
                setattr(self, attr, getattr(primary, attr))

    def complete(self, messages, tools=None, tool_choice=None, max_tokens=1024, temperature=0.7,
                 stream=False, timeout=None, model=None):
        kw = dict(tools=tools, tool_choice=tool_choice, max_tokens=max_tokens, temperature=temperature,
                  stream=stream, timeout=timeout, model=model)
        strict_tok, fail_tok = STRICT_TURN.set(True), TURN_FAILURE.set(None)
        try:
            out = self.primary.complete(messages, **kw)
            failure = TURN_FAILURE.get()
            if not failure:
                if stream:       # a CLI stream is chunks of a reply already read: hold them to check it said something
                    out = list(out)
                    said = "".join((c.choices[0].delta.content or "") for c in out)
                    out = iter(out)
                else:
                    msg = out.choices[0].message
                    said = (msg.content or "") if not getattr(msg, "tool_calls", None) else "tool"
                if not said.strip():
                    failure = {"code": "brain_failed", "reason": "empty reply"}
        except Exception as e:  # noqa: BLE001 — any primary failure is the fallback's turn
            out, failure = None, {"code": "brain_failed", "error": type(e).__name__}
        finally:
            STRICT_TURN.reset(strict_tok)
            TURN_FAILURE.reset(fail_tok)
        if not failure:
            return out
        p, f = self.primary.describe(), self.fallback.describe()
        log.warning(f"INSTALL-BRAIN-FALLBACK {p.get('runtime') or p.get('kind')}:{p.get('model')} -> "
                    f"{f.get('provider') or f.get('kind')}:{f.get('model')} ({failure.get('code')}"
                    f"{' ' + failure['reason'] if failure.get('reason') else ''})")
        return self.fallback.complete(messages, **kw)

    def describe(self):
        return {**self.primary.describe(), "fallback": self.fallback.describe()}


def install_brain(spec, selected: Brain, probes: list, runner: Callable = run_command) -> Brain:
    """`spec` = "provider:model" for a CLI brain (e.g. "claude:opus"): that brain, with `selected` (the API brain)
    as its logged fallback. No spec: `selected`, unchanged. A CLI that is not installed or logged in at boot is
    still the brain: it is tried on every turn (a login later needs no restart) and each turn the fallback
    answers is logged, so a missing CLI is never a silent switch to the fallback."""
    provider, _, model = (spec or "").strip().partition(":")
    provider, model = provider.strip(), model.strip()
    if not provider:
        return selected
    row = next((p for p in (probes or []) if p.get("id") == provider), None)
    if not row or not row.get("installed") or row.get("authed") is not True:
        why = "not installed" if not row or not row.get("installed") else "not logged in"
        log.warning(f"INSTALL-BRAIN-UNAVAILABLE {provider}:{model} ({why}); every turn falls back, logged")
    return FallbackBrain(RuntimeBrain(provider, (row or {}).get("cli") or provider, model, runner=runner), selected)


# --- selection ------------------------------------------------------------------------------

def select_brain(mode: str, api_key: str, probes: list, api_model: str = "gemini-2.5-flash",
                 runtime_model: str = "", api_factory: Optional[Callable] = None) -> Brain:
    """`probes` = orchestra_cli.runtime_probe.probe_all() rows (id, cli, installed, authed)."""
    mode = (mode or "auto").strip().lower()
    if mode not in BRAIN_MODES:
        log.warning(f"arturo.brain={mode!r} unknown — treating as auto")
        mode = "auto"
    authed = [p for p in (probes or []) if p.get("installed") and p.get("authed") is True]

    def _api():
        try:
            return (api_factory or (lambda key, model: ApiBrain(key, model)))(api_key, api_model)
        except Exception as e:  # noqa: BLE001
            return NullBrain(f"api brain failed to initialise: {e}")

    def _runtime():
        p = authed[0]
        return RuntimeBrain(p["id"], p["cli"], runtime_model)

    if mode == "api":
        return _api() if api_key else NullBrain("arturo.brain=api but no GEMINI_API_KEY is set. " + NULL_REASON)
    if mode == "runtime":
        return _runtime() if authed else NullBrain("arturo.brain=runtime but no CLI is installed+logged in. " + NULL_REASON)
    if api_key:
        return _api()
    if authed:
        return _runtime()
    return NullBrain(NULL_REASON)


def probe_runtimes(repo_root: Path, enabled: Optional[list] = None) -> list:
    """Runtime catalog probe (the same one `orchestra doctor` runs). Never raises."""
    try:
        from orchestra_cli.runtime_probe import load_providers, probe_all
        providers = load_providers(Path(repo_root) / "config" / "providers.json")
        providers = [p for p in providers if p.get("id") in BRAIN_RUNTIMES]
        want = [r for r in (enabled or [p["id"] for p in providers]) if r in BRAIN_RUNTIMES]
        return probe_all(providers, want)
    except Exception as e:  # noqa: BLE001
        log.error(f"runtime probe failed: {e}")
        return []


def reselect_if_none(current, mode: str, api_key: str, repo_root, enabled: Optional[list],
                     api_model: str, runtime_model: str = "", probe_fn: Optional[Callable] = None,
                     min_interval_s: float = 5.0, _state: dict = {}):
    """Self-heal for a brain chosen at boot before any CLI was logged in (G14, 2026-09-17:
    on a clean install /health kept reporting brain=none after the user logged in, so the
    onboarding "Check again" never advanced). Re-probes at most every `min_interval_s`
    and returns a NEW brain only when one is now available; otherwise the current one.
    Never replaces a working brain."""
    import time as _t
    if current is None or getattr(current, "kind", None) != "none":
        return current
    now = _t.monotonic()
    if now - _state.get("last", -1e9) < min_interval_s:
        return current
    _state["last"] = now
    probes = (probe_fn or probe_runtimes)(repo_root, enabled)
    nb = select_brain(mode, api_key, probes=probes, api_model=api_model, runtime_model=runtime_model)
    if getattr(nb, "kind", "none") != "none":
        log.info(f"brain: re-selected after boot — {nb.describe()}")
        return nb
    return current
