"""turn_judge — did a message to a seat get its answer? One definition, shared by rotation and the message completion
supervisor (design: message completion supervisor r5, P0).

Lifted UNCHANGED from the lineage capsule's judge (conversation_capsule: read_claude_events, machine_kind,
sanitize_user_text, _turns, _turn_status, PROMISE_RE). Behaviour-equal by a parity test run on real transcripts outside
this repo; the tests here use synthetic fixtures only. Until the capsule imports this module, any change to the judge
lands in both copies, with the parity test as the gate.

  status_of_turn(turn, closed)  answered / in_progress / unanswered / interrupted for the message that opened `turn`
  exchange_statuses(path)       every prompt in a Claude Code session file, with its status and machine kind
"""
import datetime as _dt
import json
import os
import re

STATUS_ANSWERED = "answered"
STATUS_IN_PROGRESS = "in_progress"
STATUS_UNANSWERED = "unanswered"
# An earlier exchange whose turn had not ended when the operator's next message was injected into it
# mid-turn: the seat carried on in the same turn. Never the LAST exchange's status.
STATUS_CONTINUED = "continued"
# "[Request interrupted by user]" with nothing after it: the operator stopped the turn himself.
STATUS_INTERRUPTED = "interrupted"


# NOTIFICATION, machineKind) and chat-transcript.ts (enrichItems' spawn-brief rule,
# sanitizeClaudeUserText, queuedCommandItems' human-origin allowlist), plus an EXPLICIT list of the
# fleet's own machine prefixes (pass 2: no generic "ALL-CAPS bracket = machine" rule; it dropped
# "[URGENT] the site is down"). Anything else is the operator's words.
# ---------------------------------------------------------------------------------------------
_MACHINE_RULES = (
    ("decision", re.compile(r"^\[DECISION ANSWERED\b")),
    ("questionnaire", re.compile(r"^\[(MULTI-PART DECISION ANSWERED|questionnaire-answers|"
                                 r"questionnaire-discarded)\b")),
    ("approval", re.compile(r"^\[APPROVAL RESOLVED\b")),
    ("human_task", re.compile(r"^\[HUMAN-TASK\b")),
    ("relay", re.compile(r"^\[MSG from ")),
    ("relay", re.compile(r"^\[fwd from ")),                       # forwarded mail
    ("relay", re.compile(r"^\[gm[\s,\]:|]")),                    # gm's own bracketed nudges
    ("relay", re.compile(r"^Check your inbox:")),                 # the router's inbox nudge
    ("task", re.compile(r"^<task-notification>")),
    ("system", re.compile(r"^Stop hook feedback:")),
    ("system", re.compile(r"^\[QUEUE-DIGEST\b")),
    ("system", re.compile(r"^\[LINEAGE")),
    ("system", re.compile(r"^\[WAL DELTA\]")),
    ("system", re.compile(r"^\[PROMOTE\]")),
    ("system", re.compile(r"^<command-name>")),
    ("system", re.compile(r"^<local-command-stdout>")),
    ("system", re.compile(r"^<local-command-stderr>")),
    ("system", re.compile(r"^Caveat: The messages below were generated")),
    ("wake", re.compile(r"^Session wake \(")),                  # cron one-shot wakes ("Session wake (gm, one-shot): ...")
    ("system", re.compile(r"^\[Your previous response had no visible output")),   # the harness's empty-reply nag
    ("wake", re.compile(r"^[a-z0-9][a-z0-9-]* self-wake\b")),     # a seat's own scheduled wake ("intake-dev self-wake ...")
)
# Operator-authored bracket prefixes: the gateway's own markers around HIS words (agent-send.ts
# buildMessageText: "[IMAGE: <path>]", "[FILE: <path>]"; the chip-dodge banner, resolved to his text).
_OPERATOR_PREFIXES = ("[IMAGE:", "[FILE:", "[LONG-MSG chip-dodge]")
_SPAWN_BRIEF = re.compile(r"^You are\b")
# PASS 3 (B): what the rotation itself types into panes.
_ROTATION_LINES = ("You are the newly promoted CANONICAL agent",)   # rotate_agent.py:1770
_SEAT_ALIAS = re.compile(r"^[a-z0-9][a-z0-9-]*-g\d+\b")             # "gm-g125 wake ~07:57 ET ..."
_QUEUED_SPAWN_BRIEF = re.compile(r"^You are [a-z0-9][a-z0-9-]*-g\d+\b")
_BRACKET_HEAD = re.compile(r"^\[([^\]\s,:|]+)")

_REAL_SEAMS_PREFIXES = None
_REAL_SEAMS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_seams.py")
# The public real_seams.py has no MACHINE_TEXT_PREFIXES, so the judge carries the same list (the overlay's value,
# kept equal by the parity test) and uses it whenever real_seams has none.
_REAL_SEAMS_FALLBACK = ("[ROTATION]", "[MSG from ", "[LINEAGE", "bg-beat ->", "[BG-PAGE]", "[WAL DELTA]")


def real_seams_machine_prefixes():
    """real_seams.MACHINE_TEXT_PREFIXES — the ONE list (pass 3: reuse it, no second copy). Read from
    real_seams.py's source with ast, not imported: importing real_seams pulls identity_store, which
    the SYNC swap path (scripts.-prefixed imports) cannot always resolve, and a failed import here
    would silently re-open the "[ROTATION] read as the operator" hole. Cached per process."""
    global _REAL_SEAMS_PREFIXES
    if _REAL_SEAMS_PREFIXES is None:
        import ast
        found = ()
        try:
            tree = ast.parse(open(_REAL_SEAMS_PATH, encoding="utf-8").read())
            for node in tree.body:
                if (isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "MACHINE_TEXT_PREFIXES"
                                                         for t in node.targets)):
                    found = tuple(ast.literal_eval(node.value))
        except (OSError, SyntaxError, ValueError):
            found = ()
        if not found:
            found = _REAL_SEAMS_FALLBACK
        _REAL_SEAMS_PREFIXES = found
    return _REAL_SEAMS_PREFIXES


def machine_kind(text, *, first_user=False, seat_ids=None):
    """None when the prompt is the OPERATOR's own words, else the machine kind. ``seat_ids``: the
    registered seat ids (registry lineages.root + canonical.tmux_session), for the seat-name rules."""
    t = str(text or "").lstrip()
    if first_user and (len(t) > 800 or _SPAWN_BRIEF.match(t)):
        return "spawn_brief"
    if any(t.startswith(p) for p in _OPERATOR_PREFIXES):
        return None
    for kind, rx in _MACHINE_RULES:
        if rx.match(t):
            return kind
    if any(t.startswith(p) for p in real_seams_machine_prefixes()):
        return "system"
    if t.startswith(_ROTATION_LINES):
        return "system"
    if _QUEUED_SPAWN_BRIEF.match(t):
        return "spawn_brief"
    if _SEAT_ALIAS.match(t):
        return "seat_wake"
    seats = seat_ids or ()
    # PASS 3b: a bare seat id as the first token is the OPERATOR naming a seat ("pm-skyline is down",
    # "ios-watch-dev is broken"); only a -gN alias first token (above) or a bracket tag is machine.
    m = _BRACKET_HEAD.match(t)
    if m and (m.group(1) in seats or _SEAT_ALIAS.match(m.group(1))):
        return "relay"
    return None


# --- the gateway's chip-dodge (port of api/src/lib/chipDodge.ts) ------------------------------
_BANNER_RE = re.compile(r"^\[LONG-MSG chip-dodge\] ([\s\S]*)… — FULL TEXT \((\d+) chars\): read (\S+)$")
_INJECT_FILE_RE = re.compile(r"^agent-inject-\d+-[0-9a-f]{8}\.md$")
_INJECT_MAX_BYTES = 256 * 1024


def _read_inject_file(path):
    """Open without following a symlink or blocking; a regular file owned by us, bounded."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        st = os.fstat(fd)
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode) or st.st_size > _INJECT_MAX_BYTES:
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None
        data = os.read(fd, _INJECT_MAX_BYTES + 1)
        if len(data) > _INJECT_MAX_BYTES:
            return None
        return data.decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def expand_chip_dodge(text, read=None, dodge_dir=None):
    """The banner the pane received -> what the operator typed (all chipDodge.ts checks)."""
    m = _BANNER_RE.match(str(text or "").strip())
    if not m:
        return text
    head, chars, path = m.group(1), int(m.group(2)), m.group(3)
    ddir = os.path.realpath(dodge_dir or os.environ.get("CHIP_DODGE_TMP_DIR") or "/tmp")
    p = os.path.abspath(path)
    ok = (_INJECT_FILE_RE.match(os.path.basename(p)) and os.path.dirname(p) == ddir and p == path)
    if ok:
        full = (read or _read_inject_file)(p)
        if full is not None and len(full) == chars and " ".join(full.split())[:120] == head:
            return full
    return f"{head}…"


_STRIP_BLOCKS = [re.compile(r"<system-reminder>[\s\S]*?</system-reminder>"),
                 re.compile(r"<local-command-caveat>[\s\S]*?</local-command-caveat>"),
                 re.compile(r"<local-command-stdout>[\s\S]*?</local-command-stdout>"),
                 re.compile(r"<local-command-stderr>[\s\S]*?</local-command-stderr>"),
                 re.compile(r"\s*<page-context>[\s\S]*?</page-context>"),
                 re.compile(r"\s*<voice-call-(live|said)>[\s\S]*?</voice-call-\1>")]
_REACTION_WAKE = re.compile(r'^<reaction from="user:[^"<>\n]*" emoji="[^"<>\n]*" on="[^"<>\n]*"/>')
_INTERRUPT = re.compile(r"^\s*\[Request interrupted by user[^\]]*\]\s*$", re.M)


def sanitize_user_text(text, *, read_inject=None, dodge_dir=None):
    """Port of sanitizeClaudeUserText: what the operator actually typed, harness plumbing removed."""
    t = expand_chip_dodge(str(text or ""), read=read_inject, dodge_dir=dodge_dir)
    if _REACTION_WAKE.match(t.strip()):
        return ""
    for rx in _STRIP_BLOCKS:
        t = rx.sub("", t)
    name = re.search(r"<command-name>\s*([^<]*?)\s*</command-name>", t)
    if name and name.group(1).strip() in ("/model", "/exit", "/quit", "/compact"):
        return ""
    if re.match(r"^/compact(?:[ \t][^\n]*)?$", t.strip()):
        return ""
    if name:
        args = re.search(r"<command-args>\s*([^<]*?)\s*</command-args>", t)
        typed = " ".join(x for x in (name.group(1).strip(), (args.group(1) if args else "").strip()) if x)
        t = re.sub(r"<command-(name|message|args)>[\s\S]*?</command-\1>", "", t)
        t = f"{typed}\n{t}"
    t = _INTERRUPT.sub("", t)
    return t.strip()


# ---------------------------------------------------------------------------------------------
# The Claude Code JSONL reader -> runtime-neutral EVENTS
#   {"k": "prompt", "ts", "text", "machine": None|kind, "via": "turn"|"queued", "uuid", "live_from"}
#   {"k": "queued_machine", "ts", "text", "machine"}      mail/approvals typed in mid-turn (no split)
#   {"k": "hook", "ts"}                                   a Stop-hook continuation (isMeta, no split)
#   {"k": "interrupt", "ts"}                              "[Request interrupted by user ...]"
#   {"k": "api_error", "ts", "text"}                      an API-error / synthetic row: never a reply
#   {"k": "text"|"narration", "ts", "text", "mid"}       assistant words
#   {"k": "call", "ts", "id", "tool", "input"}            a tool call
#   {"k": "result", "ts", "id", "error", "text", "bg"}    its result (bg = toolUseResult hints)
#   {"k": "end", "ts"}                                    stop_reason end_turn / turn_duration
#   {"k": "activity", "ts"}                               any other assistant row (empty thinking)
#   {"k": "notification", "ts", "text"}                   a <task-notification> (completion marker)
# ---------------------------------------------------------------------------------------------
def _parse_ts(ts):
    if not ts or not isinstance(ts, str):
        return None
    try:
        return _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_dt(cut):
    if cut is None:
        return None
    if isinstance(cut, _dt.datetime):
        return cut if cut.tzinfo else cut.replace(tzinfo=_dt.timezone.utc)
    if isinstance(cut, (int, float)):
        return _dt.datetime.fromtimestamp(float(cut), _dt.timezone.utc)
    return _parse_ts(str(cut))


def _iso_ms(d):
    return d.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z" if d else None


def _result_text(content):
    if isinstance(content, list):
        return "".join((x.get("text") or "") for x in content if isinstance(x, dict))
    return str(content if content is not None else "")


_INTERRUPT_ANY = re.compile(r"\[Request interrupted by user[^\]]*\]")
# Rows the harness writes in the assistant's place: an API error, a spend/usage-limit banner, a
# synthetic "no response" stub. They are NOT replies and NOT the seat working.
# (Measured on this box: every such row also carries isApiErrorMessage + model "<synthetic>"; the text
# patterns are the fallback for a build that drops the flags.)
_API_ERROR_TEXT = re.compile(
    r"^(API Error:|Claude AI usage limit reached|You've hit your\b|You're out of (extra usage|usage)|"
    r"Login expired|Credit balance is too low|There's an issue with the selected model|"
    r"The model's tool call could not be parsed|No response requested\.?$|Request timed out)",
    re.I | re.S)


def _is_api_error_row(o, msg):
    if o.get("isApiErrorMessage") is True or msg.get("model") == "<synthetic>":
        return True
    blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
    texts = [b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    return bool(texts) and all(_API_ERROR_TEXT.match(t.strip()) for t in texts) and not any(
        isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)



def read_claude_events(path, cut=None, *, read_inject=None, dodge_dir=None, seat_ids=None):
    """Rows of a Claude Code session file -> events, CUT BY POSITION at the first timestamped row
    later than ``cut`` (the file is append-only: rows after it were written after the cut)."""
    cut_dt = _as_dt(cut)
    events, first_user_seen, last_ts = [], False, None
    pending_queue = []   # queued prompts not yet handed to the model (enqueue w/o remove)

    def _queued(text, raw, ts_s, uuid=None):
        mk = machine_kind(text, seat_ids=seat_ids)
        if mk is not None:
            # PASS 2 (HIGH 2): mail / nudges / approvals typed into the pane mid-turn are not the
            # operator speaking; they never open or split his turn.
            return {"k": "queued_machine", "ts": ts_s, "text": text, "machine": mk, "raw": raw,
                    "via": "queued", "live_from": None}
        return {"k": "prompt", "ts": ts_s, "text": text, "machine": None, "via": "queued",
                "uuid": uuid, "live_from": None, "raw": raw}

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue  # a torn final line while the seat is still writing
            if not isinstance(o, dict):
                continue
            ts_s = o.get("timestamp")
            ts = _parse_ts(ts_s)
            if cut_dt is not None and ts is not None and ts > cut_dt:
                break
            t = o.get("type")
            if ts is not None and (last_ts is None or ts > last_ts):
                last_ts = ts
            if t == "queue-operation":
                # The operator typed while the seat was mid-turn. Claude Code logs `enqueue` at once and
                # writes the queued_command attachment only AT INJECTION (after `remove`), carrying the
                # enqueue timestamp. A cut between the two finds the message ONLY here: it is the
                # "stuck in sending" message, and the capsule has to keep it.
                op, content = o.get("operation"), o.get("content")
                if op == "enqueue" and isinstance(content, str) and content.strip():
                    if content.strip().startswith("<task-notification>"):
                        continue
                    text = sanitize_user_text(content, read_inject=read_inject, dodge_dir=dodge_dir)
                    if text:
                        ev = _queued(text, content, ts_s)
                        pending_queue.append(ev)
                        events.append(ev)
                elif op in ("remove", "popAll", "dequeue"):
                    for ev in pending_queue:
                        if ev["live_from"] is None and (content is None or ev["raw"] == content):
                            ev["live_from"] = ts_s
                            if op == "popAll":
                                # popped back out of the queue (edited, or run as a slash command):
                                # it reaches the model only if an attachment follows.
                                ev["_popped"] = True
                            else:
                                break
                continue
            if t == "attachment":
                a = o.get("attachment") or {}
                if a.get("type") != "queued_command":
                    continue
                kind = (a.get("origin") or {}).get("kind")
                if kind is None and a.get("commandMode") == "task-notification":
                    kind = "task-notification"   # older logs (Sep/early Oct) carry commandMode, not origin.kind
                prompt = str(a.get("prompt") or "")
                if kind == "task-notification":
                    if prompt.strip().startswith("<task-notification>"):
                        events.append({"k": "notification", "ts": ts_s, "text": prompt.strip(),
                                       "mid_turn": True})
                    continue
                if not (kind == "human" or (kind is None and a.get("commandMode") == "prompt")):
                    continue
                # INJECTED here: the turn split moves to this position (the model reads it from now on).
                match = next((e for e in pending_queue if e["raw"] == prompt and not e.get("_injected")),
                             None)
                if match is not None:
                    events.remove(match)
                else:
                    text = sanitize_user_text(prompt, read_inject=read_inject, dodge_dir=dodge_dir)
                    if not text:
                        continue
                    match = _queued(text, prompt, ts_s, o.get("uuid"))
                    pending_queue.append(match)
                match["_injected"] = True
                match["uuid"] = o.get("uuid") or match.get("uuid")
                if match["live_from"] is None:
                    match["live_from"] = _iso_ms(last_ts) or ts_s
                events.append(match)
                continue
            if t not in ("user", "assistant", "system"):
                continue
            if t == "system":
                if o.get("subtype") in ("turn_duration",):
                    events.append({"k": "end", "ts": ts_s})
                continue
            if o.get("isSidechain") is True or o.get("isCompactSummary") is True:
                continue
            msg = o.get("message") or {}
            content = msg.get("content")
            if t == "user":
                if isinstance(content, str):
                    raw = content
                elif isinstance(content, list):
                    raw = "\n".join((b.get("text") or "") for b in content
                                    if isinstance(b, dict) and b.get("type") == "text")
                else:
                    raw = ""
                if o.get("isMeta") is True:
                    # PASS 2 (HIGH 1): a Stop-hook continuation stays inside the turn it continues.
                    if raw.lstrip().startswith("Stop hook feedback"):
                        events.append({"k": "hook", "ts": ts_s})
                    continue
                if _INTERRUPT_ANY.search(raw):
                    events.append({"k": "interrupt", "ts": ts_s})  # PASS 2 (MEDIUM 7)
                if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                                     for b in content):
                    tur = o.get("toolUseResult") if isinstance(o.get("toolUseResult"), dict) else {}
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            events.append({"k": "result", "ts": ts_s, "id": b.get("tool_use_id"),
                                           "error": bool(b.get("is_error")),
                                           "text": _result_text(b.get("content")), "bg": tur})
                    continue
                text = sanitize_user_text(raw, read_inject=read_inject, dodge_dir=dodge_dir)
                if not text:
                    continue
                mk = machine_kind(text, first_user=not first_user_seen, seat_ids=seat_ids)
                first_user_seen = True
                if mk == "task":
                    events.append({"k": "notification", "ts": ts_s, "text": text, "mid_turn": False})
                events.append({"k": "prompt", "ts": ts_s, "text": text, "machine": mk, "via": "turn",
                               "uuid": o.get("uuid"), "live_from": ts_s})
                continue
            # assistant
            if _is_api_error_row(o, msg):  # PASS 2 (HIGH 5)
                txt = " ".join(b.get("text") or "" for b in (content or [])
                               if isinstance(b, dict) and b.get("type") == "text")
                events.append({"k": "api_error", "ts": ts_s, "text": txt})
                continue
            mid = msg.get("id") or ""
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and (b.get("text") or "").strip():
                    events.append({"k": "text", "ts": ts_s, "text": b["text"], "mid": mid})
                elif bt == "thinking":
                    th = b.get("thinking") or ""
                    if not th.strip():
                        events.append({"k": "activity", "ts": ts_s, "mid": mid, "empty_thinking": True})
                    else:
                        events.append({"k": "thinking", "ts": ts_s, "text": th, "mid": mid})
                elif bt == "tool_use":
                    events.append({"k": "call", "ts": ts_s, "id": b.get("id"),
                                   "tool": b.get("name") or "?", "input": b.get("input") or {}})
                else:
                    events.append({"k": "activity", "ts": ts_s, "mid": mid})
            if msg.get("stop_reason") == "end_turn":
                events.append({"k": "end", "ts": ts_s})
    # narration: a thinking block WITH text after an EMPTY thinking block of the same message.id
    # (port of chat-transcript.ts narrationFromThinking); any other thinking stays private activity.
    redacted = set()
    for ev in events:
        if ev.get("empty_thinking"):
            redacted.add(ev["mid"])
        elif ev["k"] == "thinking":
            ev["k"] = "narration" if ev["mid"] in redacted else "activity"
    # popped and never injected: the model never saw it (the API never draws it either).
    events = [e for e in events if not (e.get("via") == "queued" and e.get("_popped")
                                        and not e.get("_injected"))]
    return _dedupe_consumed_queue(events)


def _dedupe_consumed_queue(events):
    """PASS 2 (HIGH 3): a queued operator prompt is dropped ONLY when the NEXT prompt after it is the
    real user turn that consumed it (same text). Never a text match across the session: "go" sent
    and answered at 10:00 and "go" queued at the cut are two messages."""
    out = []
    for i, e in enumerate(events):
        if e["k"] == "prompt" and e["via"] == "queued":
            nxt = next((x for x in events[i + 1:] if x["k"] == "prompt"), None)
            if (nxt is not None and nxt["via"] == "turn" and nxt["machine"] is None
                    and nxt["text"].strip() == e["text"].strip()):
                continue
        out.append(e)
    return out




def _turns(events):
    """Split at operator prompts and at real (non-queued) machine turns. Queued machine lines,
    Stop-hook continuations and notifications stay inside the turn they landed in."""
    turns, cur = [], None
    for i, ev in enumerate(events):
        if ev["k"] == "prompt":
            cur = {"opener": ev, "opener_i": i, "items": []}
            turns.append(cur)
        elif cur is not None:
            cur["items"].append((i, ev))
    return turns


def _operator_facing(items):
    """PASS 3 (LOW): what the operator was told stops at the first Stop-hook continuation that
    follows a reply: text written inside the continuation (mail, queue digests) is the seat talking
    to the hook, not to him. Calls in it still belong to the ledger."""
    said = False
    for n, (_, ev) in enumerate(items):
        if ev["k"] in ("text", "narration"):
            said = True
        elif ev["k"] == "hook" and said:
            return items[:n], items[n:]
    return items, []


def _turn_reply(items):
    """(reply, summary) — the LAST assistant text block; else the last narration '(summary)'."""
    items, _cont = _operator_facing(items)
    texts = [ev for _, ev in items if ev["k"] == "text"]
    if texts:
        last_mid = texts[-1]["mid"]
        # one reply may be several consecutive text blocks of the same message.id
        tail = []
        for ev in reversed(texts):
            if ev["mid"] != last_mid:
                break
            tail.append(ev)
        tail.reverse()
        return {"ts": tail[0]["ts"], "text": "\n\n".join(e["text"] for e in tail), "summary": False}
    narr = [ev for _, ev in items if ev["k"] == "narration"]
    if narr:
        return {"ts": narr[-1]["ts"], "text": narr[-1]["text"], "summary": True}
    return None


_ACTIVITY_KINDS = ("text", "narration", "activity", "call")


def _turn_status(turn, closed):
    """answered / in_progress / unanswered / interrupted for the message that opened ``turn``.
    Decided by what the OPERATOR was told: hook continuations and mid-turn mail never flip it.

    unanswered  = no assistant activity after the message reached the model (a queued message not
                  yet injected is unanswered whatever the model was doing; API-error rows are not
                  activity);
    interrupted = "[Request interrupted by user]" with no activity after it;
    answered    = a reply exists (last text, else the narration summary) and no tool call follows
                  it, OR the calls after it are a Stop-hook continuation (the reply had landed), OR a
                  later prompt closed the turn;
    in_progress = everything else.
    """
    live_from = _parse_ts(turn["opener"].get("live_from"))
    if turn["opener"]["via"] == "queued" and live_from is None:
        return STATUS_UNANSWERED
    items = [(i, ev) for i, ev in turn["items"]
             if live_from is None or (_parse_ts(ev.get("ts")) or live_from) >= live_from]
    facing, continuation = _operator_facing(items)
    if continuation:
        return STATUS_ANSWERED   # the reply landed before the Stop hook; the continuation is not his
    acts = [(i, ev) for i, ev in items if ev["k"] in _ACTIVITY_KINDS]
    stops = [i for i, ev in items if ev["k"] == "interrupt"]
    if stops and not any(i > stops[-1] for i, _ in acts):
        return STATUS_INTERRUPTED
    if not acts:
        return STATUS_UNANSWERED
    reply_i = max((i for i, ev in acts if ev["k"] == "text"), default=None)
    if reply_i is None:
        reply_i = max((i for i, ev in acts if ev["k"] == "narration"), default=None)
    if reply_i is None:
        return STATUS_IN_PROGRESS
    calls_after = [i for i, ev in acts if ev["k"] == "call" and i > reply_i]
    if not calls_after:
        return STATUS_ANSWERED
    # PASS 3 (LOW): text -> tools -> the turn-end marker with no closing text: the turn ENDED and the
    # earlier text is the reply.
    last_end = max((i for i, ev in items if ev["k"] == "end"), default=-1)
    if last_end > max(i for i, _ in acts):
        return STATUS_ANSWERED
    if closed:
        return STATUS_ANSWERED
    return STATUS_IN_PROGRESS




STATUS_WORDS = {STATUS_ANSWERED: "ANSWERED", STATUS_IN_PROGRESS: "IN PROGRESS",
                STATUS_UNANSWERED: "UNANSWERED", STATUS_INTERRUPTED: "INTERRUPTED",
                STATUS_CONTINUED: "CONTINUED"}

# A reply that promises the operator a later report ("I'll report when it finishes", straight or curly apostrophe).
PROMISE_RE = re.compile(
    r"\b(?:I['\u2019]ll|I will|will)\s+(?:report|let you know|tell you|update you|ping you|get back to you|post the result"
    r"|send the result)\b|\b(?:when|once|as soon as)\s+(?:it|they|the\s+\w+(?:\s+\w+)?)\s+(?:finishes|finish|is done"
    r"|are done|completes|complete)\b", re.I)


# ---------------------------------------------------------------------------------------------
# The public entry points. The status loop is the capsule's build_from_events, minus everything that is not the
# verdict (scrub, ledger, git, background probe): no message text leaves this module.
# ---------------------------------------------------------------------------------------------

def status_of_turn(turn, closed):
    """answered / in_progress / unanswered / interrupted for the message that opened ``turn`` (see _turn_status)."""
    return _turn_status(turn, closed)


def exchange_statuses(events):
    """One row per operator message in ``events`` (read_claude_events' output), oldest first:
    {"ts", "uuid", "via", "status", "reply_ts", "promised", "followups"}. ``status`` is the capsule's, computed the
    same way (a later turn closes it; an in-progress turn followed by a queued prompt is CONTINUED). ``promised`` is
    O4: the reply promised a later report (PROMISE_RE) and no job reply followed it."""
    turns = _turns(events)
    last_turn = turns[-1] if turns else None
    last_status = _turn_status(last_turn, closed=False) if last_turn else None
    exchanges, cur = [], None
    for turn in turns:
        mk = turn["opener"]["machine"]
        if mk is None:
            cur = {"opener": turn["opener"], "_turns": [turn]}
            exchanges.append(cur)
        elif mk == "task" and cur is not None:
            if not (turn is last_turn and last_status == STATUS_IN_PROGRESS):
                cur["_turns"].append(turn)
        else:
            cur = None
    pos = {id(t): k for k, t in enumerate(turns)}
    out = []
    for ex in exchanges:
        first = ex["_turns"][0]
        k = pos[id(first)]
        nxt = turns[k + 1] if k + 1 < len(turns) else None
        status = _turn_status(first, nxt is not None)
        if (nxt is not None and nxt["opener"]["via"] == "queued"
                and _turn_status(first, False) == STATUS_IN_PROGRESS and len(ex["_turns"]) == 1):
            status = STATUS_CONTINUED
        reply = _turn_reply(first["items"])
        followups = [r for r in (_turn_reply(t["items"]) for t in ex["_turns"][1:]) if r]
        promised = bool(status == STATUS_ANSWERED and reply and PROMISE_RE.search(reply.get("text") or "")
                        and not followups)
        op = ex["opener"]
        out.append({"ts": op.get("ts"), "uuid": op.get("uuid"), "via": op.get("via"), "status": status,
                    "reply_ts": reply["ts"] if reply else None, "promised": promised, "followups": len(followups)})
    return out


def session_statuses(path, cut=None):
    """exchange_statuses for a Claude Code session file (fail-open: an unreadable file is no rows)."""
    try:
        return exchange_statuses(read_claude_events(path, cut))
    except OSError:
        return []
