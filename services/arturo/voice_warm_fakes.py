"""Test doubles for the voice warm CLI: a fake `claude --input-format stream-json` process.

Never spawns anything. Each user line written to stdin takes the next scripted reply, which is
streamed back the way claude 2.1.284 streams (fixtures/cli_streams/claude.jsonl): start-up
system lines on the first turn, one stream_event text delta per chunk, message_stop, result.

A scripted reply is a str (streamed in CHUNK-char deltas) or a dict:
    {"text": str, "die_after": n}   stdout closes after n deltas, no result line
    {"text": str, "pause_after": n, "gate": threading.Event}   waits on gate after n deltas
    {"hang": True}                  nothing at all until killed
    {"error": "msg"}                a result line with is_error
    {"text": str, "result": dict}   this result event instead of the bare one
"""
import json
import queue
import threading

CHUNK = 6
_EOF = object()


def _delta(text):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}}) + "\n"


_START = json.dumps({"type": "system", "subtype": "init", "session_id": "<session_id>"}) + "\n"
_STOP = json.dumps({"type": "stream_event", "event": {"type": "message_stop"}}) + "\n"
_RESULT = json.dumps({"type": "result", "subtype": "success", "is_error": False}) + "\n"


class FakeCLI:
    def __init__(self, argv, env, script):
        self.argv, self.env = list(argv), env
        self.script = script            # shared list: replies are popped across processes
        self.written = []               # the text of every user message
        self.killed = False
        self.returncode = None
        self._out = queue.Queue()
        self._started = False
        self.stdin = self
        self.stdout = _Reader(self)

    # stdin
    def write(self, line):
        msg = json.loads(line)
        self.written.append(msg["message"]["content"][0]["text"])
        reply = self.script.pop(0) if self.script else "ok."
        threading.Thread(target=self._play, args=(reply,), daemon=True).start()

    def flush(self):
        pass

    def _play(self, reply):
        if not self._started:
            self._started = True
            self._out.put(_START)
        if isinstance(reply, str):
            reply = {"text": reply}
        if reply.get("hang"):
            return
        if "error" in reply:
            self._out.put(json.dumps({"type": "result", "is_error": True, "result": reply["error"]}) + "\n")
            return
        text = reply["text"]
        parts = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)]
        for n, part in enumerate(parts):
            if reply.get("die_after") is not None and n >= reply["die_after"]:
                self.returncode = 1
                self._out.put(_EOF)
                return
            if reply.get("pause_after") is not None and n == reply["pause_after"]:
                reply["gate"].wait(10)
            if self.killed:
                return
            self._out.put(_delta(part))
        self._out.put(_STOP)
        self._out.put(json.dumps(reply["result"]) + "\n" if "result" in reply else _RESULT)

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9
        self._out.put(_EOF)

    def wait(self, timeout=None):
        return self.returncode


class _Reader:
    def __init__(self, proc):
        self._p = proc
        self._closed = False

    def readline(self):
        if self._closed:
            return ""
        item = self._p._out.get(timeout=15)
        if item is _EOF:
            self._closed = True
            return ""
        return item


class Spawner:
    """spawn(argv, env=None) for a WarmPool: every process shares one reply script."""

    def __init__(self, script=None, fail=None):
        self.script = list(script or [])
        self.procs = []
        self.fail = fail

    def __call__(self, argv, env=None):
        if self.fail is not None:
            raise self.fail
        p = FakeCLI(argv, env, self.script)
        self.procs.append(p)
        return p


def envelope(*calls):
    """A tool-call reply in the brain's JSON protocol."""
    return json.dumps({"tool_calls": [{"name": n, "arguments": a} for n, a in calls]})
