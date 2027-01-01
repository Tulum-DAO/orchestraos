"""Voice: one warm Claude CLI per live call (ARTURO_VOICE_WARM=1; default off).

A voice completion used to spawn a fresh `claude -p` per model call and wait for the whole reply:
4.6-6.2 s before ElevenLabs heard a word. Here one process per call, fed over
`--input-format stream-json` (warm_session.WarmPool), answers every turn of that call; a prose
reply is spoken as it streams, and a tool round's result goes back to the SAME process.

What keeps it correct, and where each rule lives:

* **Only the new words are sent.** The static head of Arturo's context (instructions and the tool
  protocol) is the system prompt, fixed at spawn with the call so far; each turn sends one user
  message, this turn's live context blocks plus the caller's words.
* **In step, or replaced.** The session's version is a fingerprint of the static head, the tool
  list and the vendor's history BEFORE the new message, built the way the cold path builds it
  (scrub, fence, 20-message trim). A turn whose history does not match (a barge-in, a canned
  line, a redirect, a reply said differently than the process wrote it) gets a fresh process
  seeded with that history. After a reply the version advances to the history the vendor will
  send next; a wrong guess only costs the reuse.
* **Spoken = committed.** Once a word went to ElevenLabs there is no fallback of any kind: a
  failure ends the turn with what was said (VOICE-WARM-AFTER-SPEECH). Before that, any failure
  (spawn refused, no first stream event within the watchdog, a dead process, an unreadable
  envelope) runs today's cold completion for the turn (VOICE-WARM-FALLBACK), once.
* **Whole-reply gates still run.** The first sentence is held until the next one starts or the pass
  ends; a leading filler is stripped and a "can't answer" first sentence holds the reply whole, so
  today's pass-2 escalation decides it. A reply that was never spoken goes to the cold no-tool
  branch whole, which speaks it exactly as it speaks a cold reply.
* **Tools run where they always ran.** A tool envelope comes back as a response for the proxy's own
  tool loop (ledgers, VQ-6 commit gate, guardrails untouched); its follow-up calls come back
  here through complete(), which sends the results to the same process. A call that is not a tool
  result for the last envelope (a retry, a forced final, a redirect) is a divergence: the session
  is dropped and the cold brain answers it, unless something was already spoken.
"""
import hashlib
import json
import os
import re
import threading
from types import SimpleNamespace

from .brain import NATIVE_MARKUP_FALLBACK, make_response, parse_cli_reply, tool_protocol_block
from .cli_events import read_events, TextDelta, TurnEnd, StreamError
from .stream_sanitize import PassClassifier, StreamingSanitizer, StreamDivergence, PROSE
from .text_stream import _prose_safe_len, warm_argv
from .warm_session import SessionBusy, SessionGone, SpawnRefused

FLAG = "ARTURO_VOICE_WARM"

#: The last line of build_context()'s fixed instructions. Everything before it is the same on
#: every turn of a call (the system prompt); everything after it is live state (the turn message).
STATIC_ANCHOR = "After spawning, the session name is auto-texted to Telegram."

#: Whole-reply gate: a complete first sentence with the next one begun.
_SENTENCE_THEN_MORE = re.compile(r"[.!?]+[\"')\]]*\s+\S")


def enabled(env=None) -> bool:
    return (env if env is not None else os.environ).get(FLAG) == "1"


def split_context(context):
    """(static head, live tail) of a built context, or None when the head cannot be found."""
    i = (context or "").find(STATIC_ANCHOR)
    if i < 0:
        return None
    j = i + len(STATIC_ANCHOR)
    return context[:j], context[j:].strip("\n")


def _text(content):
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def _norm(s):
    return " ".join((s or "").split())


def _call_names(m):
    out = []
    for tc in m.get("tool_calls") or []:
        fn = tc.get("function", {}) if isinstance(tc, dict) else getattr(tc, "function", None)
        out.append(fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "?"))
    return out


def fingerprint(static, tools_block, view):
    """The version a session is in step with: its system prompt's inputs and the history before
    the new message. Whitespace is normalised; nothing else is."""
    payload = [static, tools_block,
               [[m.get("role"), _norm(_text(m.get("content"))), _call_names(m)] for m in view]]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def turn_message(live, words):
    """The one user message a turn sends: this turn's live context, then the caller's words."""
    if not (live or "").strip():
        return words
    return f"[turn context]\n{live}\n[/turn context]\n\n{words}"


def _is_stream_event(line):
    line = (line or "").strip()
    if not line.startswith("{"):
        return False
    try:
        return json.loads(line).get("type") == "stream_event"
    except Exception:  # noqa: BLE001
        return False


class AfterSpeech(BaseException):
    """A warm failure after words were spoken: the turn ends with what was said.

    A BaseException on purpose: the proxy's tool loop has `except Exception` retries (the empty
    follow-up retry, the generic "I hit a snag") that would otherwise speak a second reply."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class VoiceWarmTurn:
    """One voice turn on the call's warm process. Built per request; see the module docstring.

    raw_messages: the vendor's non-system messages, ending with the caller's new words.
    view(raw) -> the history the cold path would send for `raw` (scrub, fence, trim)."""

    def __init__(self, *, pool, key, brain, static, live, raw_messages, view, tools, cold, sse,
                 log, cancel=None, is_pause=lambda text: False, cant_answer=lambda text: False,
                 strip_fillers=lambda text: (text, 0), env=None, fenced=False,
                 first_byte_s=4.0, spawn_first_byte_s=6.0, spawn_grace_s=5.0,
                 respawn=None, call_live=lambda: True):
        self._pool, self.key, self._brain = pool, key, brain
        self._static, self._live = static, live
        self._raw = list(raw_messages)
        self._view = view
        self._tools = tools or []
        self._tools_block = tool_protocol_block(self._tools, None)
        self._cold, self._sse, self._log = cold, sse, log
        self._cancel = cancel
        self._is_pause, self._cant_answer, self._strip_fillers = is_pause, cant_answer, strip_fillers
        self._env, self._fenced = env, fenced
        self.first_byte_s, self.spawn_first_byte_s, self.spawn_grace_s = (
            first_byte_s, spawn_first_byte_s, spawn_grace_s)
        self._respawn, self._call_live = respawn, call_live
        # Read at the start of the turn: a call that ends at any point after this is never respawned.
        self._epoch = pool.epoch(key[0])
        self._user_text = _text(self._raw[-1].get("content")) if self._raw else ""
        prior = self._view(self._raw[:-1])
        self.version = fingerprint(static, self._tools_block, prior)
        self._argv = self._argv_for(prior)
        #: idle -> tools (mid tool loop) / answered (its last pass is the reply) / cold (not warm)
        self.state = "idle"
        self.spoken = ""            # what this module sent to the vendor
        self.said = []              # the prose the process wrote this turn (its own memory)
        self.ran_tools = False
        self._seen = 0
        self._last_calls = []
        self._session = None        # the process this turn is on: continuations go to it or nowhere
        self._rounds = 0            # tool-round passes so far (the usage line's label)
        self._tool_names = [(_t.get("function", _t) or {}).get("name") for _t in self._tools]

    def _argv_for(self, view):
        return warm_argv(self._brain, [{"role": "system", "content": self._static}] + list(view), self._tools)

    # -- one pass on the process ---------------------------------------------------------------

    def _watched(self, lines, limit, fired):
        """Kill the process if the pass's first stream_event has not arrived within `limit` s.
        Start-up lines (system/hook events) do not count."""
        def fire():
            fired.set()
            # Only this turn's own process. Before it holds one (still waiting on a busy process, or
            # spawning) there is nothing of its own to kill: on_session refuses whatever it gets late.
            if self._session is not None:
                self._pool.discard(self.key, owner=self._session)
        timer = threading.Timer(limit, fire)
        timer.daemon = True
        timer.start()
        try:
            for line in lines:
                if timer is not None and _is_stream_event(line):
                    timer.cancel()
                    timer = None
                yield line
        finally:
            if timer is not None:
                timer.cancel()
            close = getattr(lines, "close", None)
            if close is not None:
                close()

    def _pass(self, message, *, version, continuation, speak):
        """Yields SSE chunks (speak=True only); returns (kind, payload):
        spoken | response | cancelled | after_speech | fallback.
        continuation: a tool result for the turn already on self._session, which only that process may get."""
        if continuation:
            limit = self.first_byte_s
            owner = self._session or object()       # no process yet: nothing may continue
        else:
            age = self._pool.in_step(self.key, version)
            limit = self.first_byte_s if age is not None and age >= self.spawn_grace_s else self.spawn_first_byte_s
            owner = None

        fired = threading.Event()

        def on_session(session):
            self._session = session
            if fired.is_set():
                raise SessionBusy("watchdog fired before the process was ours")
        lines = self._watched(self._pool.turn(self.key, message, argv=self._argv, env=self._env,
                                              version=version, owner=owner, on_session=on_session,
                                              lock_timeout=limit, epoch=self._epoch), limit, fired)
        events = read_events("claude", lines)
        classifier, sanitizer = PassClassifier(), StreamingSanitizer()
        verdict, raw, fed, san = None, "", 0, ""
        gate = {"open": False, "hold": speak and self._is_pause(self._user_text), "sent": 0}
        ended, failure, cancelled = False, None, False
        try:
            for ev in events:
                if self._cancel is not None and self._cancel.is_set():
                    cancelled = True
                    break
                if isinstance(ev, StreamError):
                    failure = ev.code
                    break
                if isinstance(ev, TurnEnd):
                    self._log_usage(ev.raw, f"tool-round-{self._rounds}" if continuation else "first")
                    ended = not ev.truncated
                    if not ended:
                        failure = "truncated"
                    break
                if not isinstance(ev, TextDelta):
                    continue
                raw += ev.text
                if verdict is None:
                    verdict = classifier.feed(ev.text)
                    if verdict is None:
                        continue
                if verdict == PROSE and speak:
                    safe = _prose_safe_len(raw)
                    if safe > fed:
                        san += sanitizer.feed(raw[fed:safe])
                        fed = safe
                        out = self._gate(gate, san)
                        if out:
                            self.spoken += out
                            yield self._sse(out)
        except SpawnRefused as e:
            failure = f"spawn_refused:{e}"
        except SessionGone:
            failure = "session_gone"
        except SessionBusy:
            failure = "busy"
        except Exception as e:  # noqa: BLE001 — a broken pipe is a failed pass
            failure = f"stream_failed:{type(e).__name__}"
        finally:
            events.close()
            lines.close()
        if self._cancel is not None and self._cancel.is_set():
            cancelled = True
        if cancelled or failure or not ended:
            self._drop()
            if cancelled:
                return "cancelled", None
            reason = "no_first_byte" if fired.is_set() else (failure or "truncated")
            return ("after_speech" if self.spoken else "fallback"), reason

        cut = _prose_safe_len(raw) if verdict == PROSE else 0
        if gate["open"]:
            san += sanitizer.feed(raw[fed:cut])
            try:
                san += sanitizer.finish()
            except StreamDivergence:
                self._log("VOICE-WARM-AFTER-SPEECH sanitizer_divergence (the rest is not spoken)")
            out = self._gate(gate, san)
            if out:
                self.spoken += out
                yield self._sse(out)
            self.said.append(raw[:cut])
            parsed = parse_cli_reply(raw[cut:]).choices[0].message if raw[cut:].strip() else None
            if parsed is not None and parsed.tool_calls:
                yield self._sse(" ")          # the tool loop's answer follows what was said
                self.spoken += " "
                return "response", self._tools_response(parsed.tool_calls)
            self.state = "answered"
            return "spoken", None
        # Nothing spoken: the whole pass is read exactly as RuntimeBrain reads a reply.
        parsed = parse_cli_reply(raw).choices[0].message
        if parsed.tool_calls:
            return "response", self._tools_response(parsed.tool_calls)
        content = parsed.content or ""
        if content == NATIVE_MARKUP_FALLBACK:
            # Neither a readable call nor prose: the cold brain takes the turn (and asks again itself).
            self._drop()
            return "fallback", "unreadable"
        if not content.strip():
            self._drop()
            return "fallback", "empty"
        self.said.append(content)
        self.state = "answered"
        return "response", make_response(content, None, "stop")

    def _log_usage(self, raw, label):
        """One VOICE-WARM-USAGE line per pass from the CLI's result event; a missing field is null."""
        try:
            raw = raw if isinstance(raw, dict) else {}
            usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}

            def num(v):
                return v if isinstance(v, (int, float)) and not isinstance(v, bool) else "null"
            self._log(f"VOICE-WARM-USAGE conv={self.key[0]} pass={label} in={num(usage.get('input_tokens'))} "
                      f"cache_read={num(usage.get('cache_read_input_tokens'))} "
                      f"cache_creation={num(usage.get('cache_creation_input_tokens'))} "
                      f"out={num(usage.get('output_tokens'))} cost_usd={num(raw.get('total_cost_usd'))}")
        except Exception:  # noqa: BLE001 — accounting never breaks a turn
            pass

    def _gate(self, gate, san):
        """What of the sanitised prose may be spoken now."""
        if gate["open"]:
            out = san[gate["sent"]:]
            gate["sent"] = len(san)
            return out
        if gate["hold"]:
            return ""
        rest, _n = self._strip_fillers(san)
        m = _SENTENCE_THEN_MORE.search(rest or "")
        if not m:
            return ""
        if self._cant_answer(rest[:m.end() - 1]):
            gate["hold"] = True        # today's pass-2 escalation decides this reply, whole
            return ""
        gate["open"], gate["sent"] = True, len(san)
        return rest

    def _tools_response(self, tool_calls):
        self.state, self.ran_tools = "tools", True
        self._last_calls = [tc.function.name for tc in tool_calls]
        return make_response(None, list(tool_calls), "tool_calls")

    def _drop(self):
        self.state = "cold"
        if self._session is not None:
            self._pool.discard(self.key, owner=self._session)

    # -- the turn's first model call ----------------------------------------------------------

    def first_pass(self, final_messages):
        """Replaces the proxy's first brain call. Yields SSE chunks; returns
        SimpleNamespace(kind, response, reason) — kind is spoken / response / cancelled /
        after_speech / fallback."""
        reused = self._pool.in_step(self.key, self.version) is not None
        self._log(f"VOICE-WARM-TURN {'reuse' if reused else 'spawn'} msgs={len(self._raw)}")
        kind, payload = yield from self._pass(turn_message(self._live, self._user_text),
                                              version=self.version, continuation=False, speak=True)
        self._seen = len(final_messages)
        if kind == "fallback":
            self._log(f"VOICE-WARM-FALLBACK {payload}")
        elif kind == "after_speech":
            self._log(f"VOICE-WARM-AFTER-SPEECH {payload}")
        return SimpleNamespace(kind=kind, response=payload if kind == "response" else None,
                               reason=payload if kind in ("fallback", "after_speech") else None)

    # -- the tool loop's later calls ----------------------------------------------------------

    def complete(self, model=None, messages=None, max_tokens=1024, temperature=0.7, tools=None,
                 tool_choice=None, stream=False, **kw):
        """The brain seam for the proxy's later calls in this turn."""
        def cold():
            return self._cold().complete(model=model, messages=messages, max_tokens=max_tokens,
                                         temperature=temperature, tools=tools, tool_choice=tool_choice,
                                         stream=stream, **kw)
        if self.state == "cold":
            return cold()
        message = None
        if self.state == "tools" and not stream and tools and tool_choice in (None, "auto"):
            message = self._results_message(list(messages or [])[self._seen:], tools)
        if message is None:
            return self._diverge("unmapped_call", cold)
        self._rounds += 1
        gen = self._pass(message, version=None, continuation=True, speak=False)
        try:
            while True:
                next(gen)              # speak=False: nothing is yielded
        except StopIteration as stop:
            kind, payload = stop.value
        if kind == "response":
            self._seen = len(messages)
            return payload
        self._log(f"VOICE-WARM-{'AFTER-SPEECH' if self.spoken else 'FALLBACK'} {payload} (tool round)")
        if self.spoken:
            raise AfterSpeech(payload or "tool_round")
        return cold()

    def _diverge(self, reason, cold):
        self._log(f"VOICE-WARM-DIVERGE {reason}")
        self._drop()
        if self.spoken:
            raise AfterSpeech(reason)
        return cold()

    def _results_message(self, delta, tools):
        """`TOOL RESULT (name): ...` for the last envelope's results, or None if `delta` is not exactly that."""
        if not delta or delta[0].get("role") != "assistant" or _call_names(delta[0]) != self._last_calls:
            return None
        results = delta[1:]
        ids = [(tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None))
               for tc in delta[0].get("tool_calls") or []]
        if len(results) != len(ids) or any(r.get("role") != "tool" for r in results):
            return None
        names = dict(zip(ids, self._last_calls))
        lines = [f"TOOL RESULT ({names.get(r.get('tool_call_id'), 'tool')}): {_text(r.get('content'))}"
                 for r in results]
        now = [(_t.get("function", _t) or {}).get("name") for _t in tools]
        if now != self._tool_names:
            # The history fence narrowed the tools for the rest of the turn (execute_tool refuses the rest too).
            lines.append(f"(For the rest of this turn only these tools can run: {', '.join(n for n in now if n)}.)")
        return "\n".join(lines)

    # -- turn end ------------------------------------------------------------------------------

    def end_turn(self, spoken, completed, cancelled):
        """After the reply left: advance the session's version, or drop it (and start the next
        turn's process now when the call goes on)."""
        heard = _norm(spoken)
        keep = (self.state == "answered" and completed and not cancelled and heard
                and heard in _norm(" ".join(self.said)) and not (self.ran_tools and self._fenced))
        nxt = self._view(self._raw + [{"role": "assistant", "content": spoken}])
        nxt_version = fingerprint(self._static, self._tools_block, nxt)
        if keep:
            self._pool.sync(self.key, nxt_version, owner=self._session)
            self._log("VOICE-WARM-KEEP")
            return
        if self.state != "cold" and self._session is not None:
            self._pool.discard(self.key, owner=self._session)
        why = ("cancelled" if cancelled else "interrupted" if not completed else
               "fenced_tools" if self.ran_tools and self._fenced and self.state == "answered" else
               "not_warm" if self.state in ("cold", "idle") else "reply_mismatch")
        self._log(f"VOICE-WARM-DISCARD {why}")
        if why in ("fenced_tools", "reply_mismatch") and self._respawn is not None and self._call_live():
            argv = self._argv_for(nxt)
            self._respawn(lambda: self._prewarm(argv, nxt_version, self._epoch))

    def _prewarm(self, argv, version, epoch):
        try:
            self._pool.prewarm(self.key, argv, env=self._env, version=version, epoch=epoch, keep_existing=True)
        except SpawnRefused as e:
            self._log(f"VOICE-WARM-RESPAWN refused {e}")
        except Exception as e:  # noqa: BLE001 — a failed prewarm only means the next turn spawns
            self._log(f"VOICE-WARM-RESPAWN failed {type(e).__name__}")
