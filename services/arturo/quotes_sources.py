"""Readers for the quotes store (plan step 2). Each reader yields normalised `Turn`s, and `FileDone` marks
after each source file it finished, and counts every raw row it saw (`raw`) and every row it skipped, by reason
(`skips`). A raw row is either skipped for one named reason or yielded; nothing goes missing in between.

Sources (all read-only):
  cli        $QUOTES_CLI_ROOT/*/*.jsonl (default ~/.claude/projects): transcript user turns. Speaker is the
             operator by elimination: transcript metadata cannot prove a turn was typed, so it is never marked
             as proven. Machine-made turns are skipped by CLI_SKIP, a data table, one named reason per row.
  cli-day    $QUOTES_DAY_ROOT/YYYY-MM-DD.jsonl (default $ORCHESTRA_DIR/dream/facts): the dream day files, the only
             copy of CLI turns whose transcript is gone. surface=cli rows only; one conversation per agent per day,
             marked session_lost.
  voice      $ORCHESTRA_DIR/state/arturo/threads.db (turns), state/arturo/unified-conversation.jsonl and
             state/unified-conversation.jsonl; channels voice and jarvis-voice; both sides of the call.
  recording  $QUOTES_RECORDINGS_ROOT/<slug>/{meta.json,transcript.json} (default ~/pocket-recordings): every
             transcript segment. Named labels map to people through exact aliases; generic labels stay NULL.

De-duplication (Dedup) is shared by quotes_sync's write path and its reconcile pass, so both make the same call.
"""
import json
import os
import re
import sqlite3
import sys
import time
import zlib
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from services.arturo import quotes_redact as qr
from services.arturo import quotes_store as qs

# --- the CLI skip list (pm-nod ruling 2a): data, one named reason per row, tested row by row ------------------
# kind: "project-dir" = the transcript's project directory starts with the pattern; "field" = a row field
# (handled in CliReader._field_reason); "shape" = what is left of the text after a strip step; "prefix" = the
# text (system reminders cut, leading whitespace dropped) starts with the pattern; "regex" = re.match on it;
# "search" = re.search anywhere in it. The first matching row names the reason.
CLI_SKIP = (
    ("tmp-project", "project-dir", "-tmp-"),                   # sessions run from a temp/scratchpad dir: harness probes
    ("sidechain", "field", "isSidechain"),
    ("meta", "field", "isMeta"),
    ("sdk-entrypoint", "field", "entrypoint=sdk-*"),
    ("tool-result", "field", "tool_result"),
    ("system-reminder-only", "shape", "<system-reminder> blocks only"),
    ("agent-pointer", "regex", r"/tmp/agent-\S+\s*\Z"),         # a turn that is only a /tmp/agent-* pointer
    ("msg-from", "prefix", "[MSG from"),
    ("stop-hook", "prefix", "Stop hook feedback:"),
    ("task-notification", "prefix", "<task-notification>"),
    ("approval-resolved", "prefix", "[APPROVAL RESOLVED"),
    ("queue-digest", "prefix", "[QUEUE-DIGEST]"),
    ("directive", "prefix", "[DIRECTIVE"),
    ("long-msg", "prefix", "[LONG-MSG"),
    ("wal-delta", "prefix", "[WAL DELTA]"),
    ("promote", "prefix", "[PROMOTE]"),
    ("usage-limit", "prefix", "Your claude.ai usage limit"),
    ("command-name", "prefix", "<command-name>"),
    ("local-command", "prefix", "<local-command-"),
    ("command-message", "prefix", "<command-message>"),
    ("compaction-summary", "prefix", "Context: This summary will be shown in a"),
    ("rotation-retired", "prefix", "[ROTATION] You were RETIRED"),
    ("request-interrupted", "prefix", "[Request interrupted by user"),
    ("hydrate-digest", "prefix", "ingest your hydrate digest"),
    ("fwd-from", "prefix", "[fwd from "),
    ("cron", "prefix", "[cron] "),
    ("voice-call-ended", "regex", r"(?s).{0,40}?Voice call ended"),     # anywhere in the first 40 chars
    ("check-inbox", "prefix", "Check your inbox"),
    ("bash-output", "prefix", "<bash-"),
    ("login-switched", "prefix", "The shared Claude login was switched"),
    ("seat-init", "regex", r"You are [^\n]{1,80}?\. Read /tmp/agent-init"),
    ("seat-tag-mail", "regex", r"\[[a-z0-9-]+-g\d+\] "),
    ("gm-broadcast", "regex", r"gm: (usage limit named|the shared Claude login)"),
    ("seat-resumed", "regex", r"You are [\w.-]+, resumed \(session"),
    ("seat-successor", "regex", r"You are the successor for canonical seat"),
    ("seat-promoted", "regex", r"You are the newly promoted CANONICAL"),
    # round 2 (pm-nod ruling 3): relayed words are not the operator's typed turn, and fleet ids mean machine text
    ("from-tag", "prefix", "[from "),
    ("msg-id", "search", r"\bmsg_[0-9a-f]{8}(?:_\d+)?\b"),
    ("decision-id", "search", r"\bDEC-\d{6,}\b"),
    ("direct-inject", "search", r"(?i)direct inject"),
    # round 2 (ruling 4): more fleet prefixes and the headless job prompts
    ("relay-stage", "prefix", "RELAY STAGE"),
    ("manual-rotation", "prefix", "MANUAL ROTATION"),
    ("rotation-grade", "prefix", "ROTATION GRADE"),
    ("wake-from", "prefix", "WAKE from "),
    ("include-long-msg", "prefix", "Include [LONG-MSG"),
    ("probe", "regex", r"probe \d+ \("),
    ("goal-extraction", "prefix", "You are a goal-extraction agent"),
    ("memory-extraction", "prefix", "You are a memory extraction agent"),
    ("distill-recording", "prefix", "Distill this recorded conversation"),
    ("classify-recording", "prefix", "Classify each Pocket recording"),
    ("dream-agent", "prefix", "# You are the Dream Agent"),
    ("security-review", "prefix", "Review this change for security"),
    ("role-play", "prefix", "You are role-playing a real person"),
    ("agent-prompt", "search", r"(?m)^You are (?:a|an|the) [\w -]{3,40}(?:agent|reviewer|assistant)\b"),
    # round 3: spawn/succession prompts, harness probes, bracket tags, headless jobs, continuations, pointers
    ("spawn-prompt", "regex", r"You are [a-z0-9][\w.-]*-[\w.-]*,"),       # "You are <hyphenated-seat>, ..."
    ("askuser-probe", "regex", r"(?:Call|Use) the AskUserQuestion tool"),
    ("warm-up", "prefix", "warm up:"),
    ("reply-ok", "regex", r"(?is).{0,60}?\breply (?:with )?(?:just )?(?:the word )?[\"']?ok\b"),
    ("bracket-tag", "regex", r"\[[^\]]{0,60}(?:\b[A-Z]{4,}\b|/)[^\]]*\]"),  # after [telegram]/[IMAGE:] handling
    ("json-job", "regex", r"(?s).{0,300}?(?:(?i:emit (?:a )?JSON)|Output ONLY a JSON)"),
    ("for-each", "prefix", "For each of the following"),
    ("continued-session", "prefix", "This session is being continued from a previous conversation"),
    ("new-task", "prefix", "--- NEW TASK"),
    ("via-seat", "regex", r"(?s).{0,80}?\(via [a-z0-9-]+\)"),
    ("read-tmp", "regex", r"Read /tmp/\S+\s+\S"),                     # an instruction pointer, not a bare one
    # the operator named in the third person: built from the operator's aliases (quotes_link.Registry)
    # round 4: seat tags, caps or role headers, rotation notices, AskUserQuestion harnesses, mid-turn injects
    ("gm-seat-tag", "regex", r"\[(?:gm|[a-z0-9-]+-g\d+|[a-z0-9-]+-gen\d+)\]"),
    ("seat-tag-shout", "regex", r"\[[a-z0-9-]+\]\s+[A-Z]{3,}"),
    ("caps-header", "regex", r"#{1,3} [A-Z][A-Z ]{3,}\b"),
    ("role-header", "regex", r"#{1,3} You are\b"),
    ("you-were", "regex", r"You were (?:resumed|rotated|promoted|retired|seated)\b"),
    ("askuser-invoke", "regex", r"(?is).{0,100}?\b(?:invoke|call|use)\b.{0,30}\bAskUserQuestion\b"),
    ("embedded-inject", "search", r"\[from [a-z0-9-]+\]"),
    ("relayed", "regex", r"(?is).{0,30}?\brelay(?:ing|ed)?\b"),        # "relay" starting in the first 30 chars
    ("operator-third-person", "operator", "third-person patterns over the operator alias set"),
)
_TEXT_RULES = tuple((r, k, p if k == "prefix" else re.compile(p)) for r, k, p in CLI_SKIP
                    if k in ("prefix", "regex", "search"))
_TMP_PREFIX = next(p for r, k, p in CLI_SKIP if k == "project-dir")

# Skip reasons whose turns are machine-made wording: the near-machine corpus (quotes_near). Only explicit-marker
# machine turns: every CLI_SKIP text row and the sdk entrypoint. Not tool results, meta, pasted-only or
# attachment-only (no machine wording); not template-derived turns (the operator sends one long instruction to
# several seats, so a repeated text is not proof of a machine); and not `relayed` / `operator-third-person`: those
# carry the operator's own words, relayed, and as references they would pull genuine operator turns towards
# "machine".
MACHINE_REASONS = frozenset(
    {r for r, k, _ in CLI_SKIP if k in ("prefix", "regex", "search")} - {"relayed"}
) | {"sdk-entrypoint"}
REF_MIN_CHARS = 40             # = quotes_near.NEAR_MIN_CHARS: a shorter machine line ("ok") is not a reference

# Skips decided by the words of a turn (audit-skips samples these for a hand check). Not the structural ones
# (tool-result, meta, sidechain, sdk-entrypoint, tmp-project, no-uuid, actor-*, after-horizon) and not the
# outcomes that leave no words (unparseable, bad-ts, empty, attachment-only, system-reminder-only).
TEXT_RULE_SKIPS = frozenset(
    {r for r, k, _ in CLI_SKIP if k in ("prefix", "regex", "search", "operator")}
) | {"pasted-only", "template-repeat"}
MACHINE_TEXT_CHARS = 1000      # = quotes_budget.EMBED_CHARS: MiniLM reads ~256 wordpieces, the rest adds nothing

# Outcomes of the strip steps (not machine markers, so not in CLI_SKIP): attachment-only, pasted-only, empty.
PASTED_MIN_CHARS = 12          # ruling 2c: under this many characters left after the cut is pasted-only
DAY_SKIP_ACTORS = ("hook", "headless", "injected", "unknown")  # day-file actors that are not a person typing
VOICE_CHANNELS = ("voice", "jarvis-voice")
VOICE_OPERATOR_ROLES = ("user",)                                # threads.db: the caller's side
ASSISTANT_LABELS = ("assistant", "system")                      # the agent's side, plus $QUOTES_ASSISTANT_LABELS

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_ATTACH = re.compile(r"\[(?:IMAGE|FILE): [^\]\n]*\]")
_TELEGRAM = re.compile(r"\A\s*\[telegram\]\s*")
_PASTE = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content>|<pasted_content\b[^>]*>.*\Z", re.S)
_TYPE_USER = re.compile(r'"type"\s*:\s*"user"')


def default_cli_root():
    return Path(os.environ.get("QUOTES_CLI_ROOT") or Path.home() / ".claude" / "projects")


def default_day_root():
    return Path(os.environ.get("QUOTES_DAY_ROOT") or qs.orchestra_dir() / "dream" / "facts")


def default_recordings_root():
    return Path(os.environ.get("QUOTES_RECORDINGS_ROOT") or Path.home() / "pocket-recordings")


@dataclass
class Turn:
    source: str                    # C1 source: cli | cli-day | voice | recording
    source_ref: str
    turn_key: str
    conv_source: str               # conversations.source: cli | voice | recording
    ts: str
    seq: int
    speaker: object
    speaker_raw: object
    speaker_how: str
    text: str
    locator: str
    pasted: int = 0
    meta: dict = field(default_factory=dict)
    uuid: object = None            # cli: message uuid; cli-day: the cited transcript uuid, when the row has one
    title: object = None
    cwd: object = None
    session_lost: bool = False
    map_to: object = None          # recording: the person this named label is an exact alias of
    conv_meta: dict = field(default_factory=dict)
    raw_hash: object = None        # cli-day: seen_hash of the row's raw text, to match skipped transcript turns

    @property
    def quote_id(self):
        return qs.quote_id(self.source, self.source_ref, self.turn_key)

    @property
    def conv_id(self):
        return qs.conv_id_for(self.source, self.source_ref)

    @property
    def text_hash(self):
        return qs.key_hash(self.text)


@dataclass
class FileDone:
    source: str
    key: str
    sig: str


def _sig(*paths):
    parts = []
    for p in paths:
        try:
            st = os.stat(p)
            parts.append(f"{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


# --- CLI text cleaning --------------------------------------------------------------------------------------

def text_skip_reason(text):
    """The CLI_SKIP reason whose prefix/regex/search row matches `text`, or None."""
    s = (text or "").lstrip()
    for reason, kind, pat in _TEXT_RULES:
        if kind == "prefix":
            hit = s.startswith(pat)
        else:
            hit = pat.match(s) if kind == "regex" else pat.search(s)
        if hit:
            return reason
    return None


def _cut_pasted(text):
    """Ruling 2c: cut <pasted_content> spans, a quoted mail paragraph that starts with a [MSG from line, and runs
    of 3+ '>'-quoted lines. Returns (text, pasted)."""
    out = _PASTE.sub("", text)
    pasted = out != text
    lines = out.split("\n")
    keep = [True] * len(lines)
    i = 0
    while i < len(lines):
        s = lines[i].lstrip()
        if s.startswith("[MSG from"):
            j = i
            while j < len(lines) and lines[j].strip():
                keep[j] = False
                j += 1
            pasted, i = True, j
            continue
        if s.startswith(">"):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith(">"):
                j += 1
            if j - i >= 3:
                for k in range(i, j):
                    keep[k] = False
                pasted = True
            i = j
            continue
        i += 1
    return "\n".join(ln for ln, k in zip(lines, keep) if k), pasted


def clean_cli_text(raw, had_attachment=False, operator_re=None):
    """(skip_reason or None, text, pasted 0/1, channel or None) for one CLI turn's text.

    System reminders are cut first; [IMAGE: ...] / [FILE: ...] markers and a leading [telegram] tag are cut
    (channel='telegram'); then the CLI_SKIP text rows are checked, and the operator-third-person row when
    `operator_re` (quotes_link.Registry.third_person_re) is given; then pasted blocks are cut."""
    raw = raw or ""
    t = _REMINDER.sub("", raw)
    if not t.strip():
        if t != raw:
            return "system-reminder-only", "", 0, None
        return ("attachment-only" if had_attachment else "empty"), "", 0, None
    t2 = _ATTACH.sub("", t)
    attached = had_attachment or t2 != t
    channel = None
    m = _TELEGRAM.match(t2)
    if m:
        t2, channel = t2[m.end():], "telegram"
    reason = text_skip_reason(t2)
    if reason:
        return reason, "", 0, None
    if operator_re is not None and operator_re.search(t2):
        return "operator-third-person", "", 0, None
    if not t2.strip():
        return ("attachment-only" if attached else "empty"), "", 0, None
    t3, pasted = _cut_pasted(t2)
    t3 = t3.strip()
    if pasted and len(t3) < PASTED_MIN_CHARS:
        return "pasted-only", "", 1, None
    if not t3:
        return "empty", "", 0, None
    return None, t3, int(pasted), channel


# --- readers ------------------------------------------------------------------------------------------------

SEEN_MIN_CHARS = 12            # a seen turn shorter than this ("yes", "go on") is too common to match a day row on


def seen_hash(raw):
    """Hash of a turn's raw text (system reminders cut) for matching day rows against transcript turns, or None
    when it is too short to match on."""
    cut = qr.redact(_REMINDER.sub("", raw or ""))[0]        # hashed as stored: redacted, placeholders folded
    return qs.key_hash(cut) if len(qs.key_text(cut)) >= SEEN_MIN_CHARS else None


_ATTACHED = re.compile(r"\[[^\]\n]{0,200}\battach(?:ed|ment|ments)?\b[^\]\n]{0,200}\]", re.IGNORECASE)


def strip_attachments(text):
    """Text without attachment markers ([IMAGE: ...], [FILE: ...], "[... attached ...]")."""
    return _ATTACHED.sub("", _ATTACH.sub("", text or ""))


def machine_row(raw):
    """(hash, embed text) of a machine turn. Reminders, attachment markers and a telegram tag are cut; the hash
    covers the FULL remaining text (two long prompts that differ only late are two refs); the embed text is its
    redacted head, cut to MACHINE_TEXT_CHARS of normalised text (all MiniLM would read anyway). A turn with fewer
    than REF_MIN_CHARS left gets an empty embed text: it is not a reference."""
    cut = _TELEGRAM.sub("", strip_attachments(_REMINDER.sub("", raw or ""))).strip()
    head = qr.redact(cut[:MACHINE_TEXT_CHARS * 4])[0]
    text = qs.key_text(head)[:MACHINE_TEXT_CHARS]
    return qs.key_hash(cut), (text if len(text) >= REF_MIN_CHARS else "")


def machine_text(raw):
    """The text a machine turn is embedded by (machine_row's embed text)."""
    return machine_row(raw)[1]


def _content_text(content):
    """(text, had_attachment) of a transcript message's content (a str, or a list of typed items)."""
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return "", False
    texts, attached = [], False
    for it in content:
        if isinstance(it, dict) and it.get("type") == "text":
            texts.append(it.get("text") or "")
        elif isinstance(it, dict) and it.get("type") in ("image", "document"):
            attached = True
    return "\n".join(texts), attached


class _Reader:
    source = ""
    reg = None

    @property
    def _op_re(self):
        return self.reg.third_person_re if self.reg is not None else None

    def __init__(self, checkpoint=None):
        self.raw = 0
        self.skips = Counter()
        self.unchanged = 0             # files skipped because their checkpoint matched
        self.checkpoint = checkpoint or {}

    def _skip(self, reason):
        self.skips[reason] += 1


class CliReader(_Reader):
    source = "cli"

    def __init__(self, root=None, reg=None, checkpoint=None, cache=None, budget=None):
        super().__init__(checkpoint)
        self.root = Path(root or default_cli_root())
        self.reg = reg
        self.cache = cache             # ScanCache: what an unchanged file yielded last time, by file signature
        self.budget = budget
        self.parsed = 0                # files actually parsed (not served from the cache)
        self.skip_log = []             # (reason, locator) of every turn skipped by a TEXT_RULE_SKIPS rule
        self.seen = []                 # (uuid, seen_hash, ts, skipped) for EVERY user turn read, skipped ones too
        self.machine = []              # (hash, ts, text, locator) of turns skipped for a MACHINE_REASONS reason

    def _count_files(self):
        return len(list(self.root.glob("*/*.jsonl"))) if self.root.is_dir() else 0

    @staticmethod
    def _first_ts(path):
        """The file's earliest row timestamp: files are read earliest first, so the first copy of a turn that a
        resumed or forked session copied under the same uuid is the one that owns it."""
        best = None
        try:
            with open(path, errors="replace") as f:
                for i, line in enumerate(f):
                    if i >= 200 and best:
                        break
                    if '"timestamp"' not in line:
                        continue
                    try:
                        ts = qs.iso_utc(json.loads(line).get("timestamp"))
                    except (ValueError, TypeError, AttributeError):
                        continue
                    best = ts if best is None or ts < best else best
        except OSError:
            pass
        return best or "9999"

    def __iter__(self):
        if not self.root.is_dir():
            return
        todo = []
        for p in self.root.glob("*/*.jsonl"):
            sig = _sig(p)
            if self.checkpoint.get(str(p)) == sig:
                self.unchanged += 1
                continue
            hit = self.cache.get(str(p), sig) if self.cache is not None else None
            todo.append((hit["first_ts"] if hit else self._first_ts(p), str(p), p, sig, hit))
        todo.sort(key=lambda x: x[:2])
        t0, n = time.monotonic(), 0
        for first, key, p, sig, hit in todo:
            if n and self.budget is not None:
                self.budget.check("scan")
            n += 1
            if hit is not None:
                turns = self._replay(hit)
            else:
                turns = self._read_and_cache(p, key, sig, first)
            yield from turns
            yield FileDone(self.source, key, sig)
            if n % SCAN_PROGRESS_FILES == 0:
                print(json.dumps({"phase": "scan", "files": n, "of": len(todo), "parsed": self.parsed,
                                  "files_per_s": round(n / max(time.monotonic() - t0, 1e-9), 1)}),
                      file=sys.stderr, flush=True)

    def _read_and_cache(self, p, key, sig, first):
        raw0, skips0, seen0, mach0, log0 = (self.raw, Counter(self.skips), len(self.seen), len(self.machine),
                                            len(self.skip_log))
        turns = list(self._read(p))
        self.parsed += 1
        if self.cache is not None:
            self.cache.put(key, sig, {"first_ts": first, "raw": self.raw - raw0,
                                      "skips": dict(self.skips - skips0), "seen": self.seen[seen0:],
                                      "machine": self.machine[mach0:], "skip_log": self.skip_log[log0:],
                                      "turns": [asdict(t) for t in turns]})
        return turns

    def _replay(self, hit):
        self.raw += hit["raw"]
        self.skips.update(hit["skips"])
        self.seen.extend(tuple(r) for r in hit["seen"])
        self.machine.extend(tuple(r) for r in hit["machine"])
        self.skip_log.extend(tuple(r) for r in hit["skip_log"])
        return [Turn(**d) for d in hit["turns"]]

    def _field_reason(self, r, tmp):
        if tmp:
            return "tmp-project"
        if r.get("isSidechain"):
            return "sidechain"
        if r.get("isMeta"):
            return "meta"
        if str(r.get("entrypoint") or "").startswith("sdk-"):
            return "sdk-entrypoint"
        content = (r.get("message") or {}).get("content")
        if "toolUseResult" in r or (isinstance(content, list) and any(
                isinstance(it, dict) and it.get("type") == "tool_result" for it in content)):
            return "tool-result"
        return None

    def _read(self, path):
        tmp = path.parent.name.startswith(_TMP_PREFIX)
        try:
            f = open(path, errors="replace")
        except OSError:
            return
        with f:
            for lineno, line in enumerate(f, 1):
                if '"user"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    if _TYPE_USER.search(line):
                        self.raw += 1
                        self._skip("unparseable")
                    continue
                if not isinstance(r, dict) or r.get("type") != "user":
                    continue
                self.raw += 1
                content, had_attachment = _content_text((r.get("message") or {}).get("content"))
                uuid = r.get("uuid")
                try:
                    ts = qs.iso_utc(r.get("timestamp"))
                except (ValueError, TypeError):
                    ts = None
                reason = self._field_reason(r, tmp)
                text = pasted = channel = None
                if not reason:
                    reason, text, pasted, channel = clean_cli_text(content, had_attachment, self._op_re)
                if not reason and not uuid:
                    reason = "no-uuid"
                if not reason and ts is None:
                    reason = "bad-ts"
                if uuid:
                    self.seen.append((uuid, seen_hash(content), ts, bool(reason)))
                if reason:
                    self._skip(reason)
                    if reason in TEXT_RULE_SKIPS:
                        self.skip_log.append((reason, f"{path}#{uuid}" if uuid else f"{path}:{lineno}"))
                    if reason in MACHINE_REASONS:
                        mh, mt = machine_row(content)
                        if mt:
                            self.machine.append((mh, ts, mt, f"{path}#{uuid}"))
                    continue
                text, n_red = qr.redact(text)
                session = r.get("sessionId") or path.stem
                src, ref, key = qs.key_cli(session, uuid)
                meta = {"channel": channel} if channel else {}
                if n_red:
                    meta["redacted"] = n_red
                yield Turn(src, ref, key, "cli", ts, lineno, self.reg.operator if self.reg else "operator",
                           (r.get("message") or {}).get("role") or "user", "by-elimination", text,
                           f"{path}#{uuid}", pasted, meta, uuid=uuid, cwd=r.get("cwd"),
                           conv_meta={"cwd": r.get("cwd"), "project_dir": path.parent.name})


class CliDayReader(_Reader):
    source = "cli-day"

    def __init__(self, root=None, reg=None, checkpoint=None, horizon=None):
        super().__init__(checkpoint)
        self.root = Path(root or default_day_root())
        self.reg = reg
        self.horizon = horizon         # keep only rows before the earliest transcript user turn (None: no cut)
        self.skip_log = []             # (reason, locator) of every row skipped by a TEXT_RULE_SKIPS rule

    def __iter__(self):
        if not self.root.is_dir():
            return
        for p in sorted(self.root.glob("????-??-??.jsonl")):
            sig = _sig(p)
            if self.checkpoint.get(str(p)) == sig:
                self.unchanged += 1
                continue
            yield from self._read(p)
            yield FileDone(self.source, str(p), sig)

    def _read(self, path):
        day = path.stem
        with open(path, errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    if '"cli"' in line:
                        self.raw += 1
                        self._skip("unparseable")
                    continue
                if not isinstance(r, dict) or r.get("surface") != "cli":
                    continue
                self.raw += 1
                actor = r.get("actor")
                if actor in DAY_SKIP_ACTORS:
                    self._skip(f"actor-{actor}")
                    continue
                try:
                    ts = qs.iso_utc(r.get("ts"))
                except (ValueError, TypeError):
                    self._skip("bad-ts")
                    continue
                if self.horizon is not None and ts >= self.horizon:
                    self._skip("after-horizon")        # the transcripts hold this period; they are the source
                    continue
                raw_text = r.get("text") or ""
                reason, text, pasted, channel = clean_cli_text(raw_text, operator_re=self._op_re)
                if reason:
                    self._skip(reason)
                    if reason in TEXT_RULE_SKIPS:
                        self.skip_log.append((reason, f"{path}:{lineno}"))
                    continue
                text, n_red = qr.redact(text)
                agent = r.get("agent") or "unknown"
                src, ref, key = qs.key_cli_day(agent, day, ts, text)
                cite = r.get("citation") if isinstance(r.get("citation"), dict) else {}
                meta = {"channel": channel} if channel else {}
                if cite.get("uuid"):
                    meta["cited_uuid"] = cite["uuid"]
                if n_red:
                    meta["redacted"] = n_red
                yield Turn(src, ref, key, "cli", ts, lineno, self.reg.operator if self.reg else "operator", actor,
                           "by-elimination", text, f"{path}:{lineno}", pasted, meta, uuid=cite.get("uuid"),
                           session_lost=True, conv_meta={"agent": agent, "day": day}, raw_hash=seen_hash(raw_text))


def voice_speaker(raw, reg):
    """(speaker, speaker_how) from a voice row's role/from field."""
    if raw is None or not str(raw).strip():
        return None, "unattributed"
    n = " ".join(str(raw).casefold().split())
    extra = {a.strip().casefold() for a in os.environ.get("QUOTES_ASSISTANT_LABELS", "").split(",") if a.strip()}
    if n in VOICE_OPERATOR_ROLES or (reg and reg.operator_label(raw)):
        return (reg.operator if reg else "operator"), "source-field"
    if n in ASSISTANT_LABELS or n in extra:
        return "assistant", "source-field"
    person = reg.person_for_label(raw) if reg else None
    return (person, "source-field") if person else (None, "unattributed")


class VoiceReader(_Reader):
    """threads.db first, then the two unified logs: the first copy of a turn seen is the one kept."""
    source = "voice"

    def __init__(self, orchestra_dir=None, reg=None, checkpoint=None):
        super().__init__(checkpoint)
        od = Path(orchestra_dir or qs.orchestra_dir())
        self.threads_db = od / "state" / "arturo" / "threads.db"
        self.logs = [("state/arturo/unified-conversation.jsonl", od / "state" / "arturo" / "unified-conversation.jsonl"),
                     ("state/unified-conversation.jsonl", od / "state" / "unified-conversation.jsonl")]
        self.reg = reg
        self.raw_by_store = Counter()

    def __iter__(self):
        # small stores: always read whole, so cross-store de-dup always sees every copy
        yield from self._threads()
        for store, p in self.logs:
            yield from self._log(store, p)

    def _threads(self):
        if not self.threads_db.exists():
            return
        con = sqlite3.connect(f"file:{self.threads_db}?mode=ro", uri=True, timeout=5.0)
        try:
            has_threads = con.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone()
            sql = ("SELECT t.thread_id, t.seq, t.role, t.content, t.ts, th.title FROM turns t LEFT JOIN threads th "
                   "ON th.id = t.thread_id ORDER BY t.thread_id, t.seq") if has_threads else \
                  "SELECT thread_id, seq, role, content, ts, NULL FROM turns ORDER BY thread_id, seq"
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
        for tid, seq, role, content, ts, title in rows:
            self.raw += 1
            self.raw_by_store["threads.db"] += 1
            text = (content or "").strip()
            if not text:
                self._skip("empty")
                continue
            text, n_red = qr.redact(text)
            speaker, how = voice_speaker(role, self.reg)
            src, ref, key = qs.key_voice_thread(tid, seq)
            yield Turn(src, ref, key, "voice", qs.iso_utc(float(ts)), int(seq), speaker, role, how, text,
                       f"threads.db:{tid}:{seq}", meta={"redacted": n_red} if n_red else {}, title=title or None,
                       conv_meta={"store": "threads.db"})

    def _log(self, store, path):
        if not path.exists():
            return
        with open(path, errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                self.raw += 1
                self.raw_by_store[store] += 1
                try:
                    r = json.loads(line)
                except ValueError:
                    self._skip("unparseable")
                    continue
                if not isinstance(r, dict):
                    self._skip("unparseable")
                    continue
                channel = r.get("channel")
                if channel not in VOICE_CHANNELS:
                    self._skip("channel-not-voice")
                    continue
                role = r.get("role") if r.get("role") is not None else r.get("from")
                text = r.get("content") if "content" in r else r.get("text")
                text = (text or "").strip() if isinstance(text, str) else ""
                if not text:
                    self._skip("empty")
                    continue
                try:
                    ts = qs.iso_utc(r.get("ts") or r.get("timestamp"))
                except (ValueError, TypeError):
                    self._skip("bad-ts")
                    continue
                text, n_red = qr.redact(text)
                src, ref, key = qs.key_voice_log(r.get("conversation_id"), channel, ts, r.get("message_id"), role, text)
                speaker, how = voice_speaker(role, self.reg)
                meta = {"channel": channel}
                if n_red:
                    meta["redacted"] = n_red
                yield Turn(src, ref, key, "voice", ts, lineno, speaker, role, how, text, f"{path}:{lineno}",
                           meta=meta, conv_meta={"store": store, "channel": channel})


class RecordingReader(_Reader):
    source = "recording"

    def __init__(self, root=None, reg=None, checkpoint=None):
        super().__init__(checkpoint)
        self.root = Path(root or default_recordings_root())
        self.reg = reg
        self.recordings = {"seen": 0, "no_segments": 0, "all_generic": 0, "diarized_flag": 0}

    def __iter__(self):
        if not self.root.is_dir():
            return
        for d in sorted(p for p in self.root.iterdir() if p.is_dir()):
            mp, tp = d / "meta.json", d / "transcript.json"
            if not tp.exists():
                continue
            sig = _sig(mp, tp)
            if self.checkpoint.get(str(d)) == sig:
                self.unchanged += 1
                continue
            yield from self._read(d, mp, tp)
            yield FileDone(self.source, str(d), sig)

    def _read(self, d, mp, tp):
        try:
            meta = json.loads(mp.read_text()) if mp.exists() else {}
            tr = json.loads(tp.read_text())
        except (OSError, ValueError):
            self.recordings["seen"] += 1
            self.recordings["no_segments"] += 1
            return
        meta = meta if isinstance(meta, dict) else {}
        tr = tr if isinstance(tr, dict) else {}
        self.recordings["seen"] += 1
        if meta.get("diarized") is True:
            self.recordings["diarized_flag"] += 1
        segs = tr.get("transcriptSegments")
        if not isinstance(segs, list) or not segs:
            self.recordings["no_segments"] += 1
            return
        segs = [s if isinstance(s, dict) else {} for s in segs]
        if all(qs.is_generic(s.get("speaker")) for s in segs):
            self.recordings["all_generic"] += 1
        rid = str(meta.get("recording_id") or tr.get("recordingId") or d.name)
        title = meta.get("title") or tr.get("recordingTitle") or None
        base = meta.get("created_at") or tr.get("recordingDate")
        try:
            base_s = qs.epoch(qs.iso_utc(base)) if base else None
        except (ValueError, TypeError):
            base_s = None
        conv_meta = {"slug": d.name, "category": meta.get("category"), "diarized": meta.get("diarized")}
        for idx, s in enumerate(segs):
            self.raw += 1
            text = s.get("text") if isinstance(s.get("text"), str) else ""
            text = text.strip()
            if not text:
                self._skip("empty")
                continue
            try:
                start = float(s.get("start") or 0)
                end = float(s.get("end") or start)
            except (TypeError, ValueError):
                start = end = 0.0
            label = s.get("speaker") if isinstance(s.get("speaker"), str) else None
            map_to = None
            if label and not qs.is_generic(label) and self.reg:
                map_to = self.reg.person_for_label(label)
            text, n_red = qr.redact(text)
            src, ref, key = qs.key_recording(rid, idx, start)
            ts = qs.iso_utc(base_s + start) if base_s is not None else None
            meta = {"start": start, "end": end}
            if n_red:
                meta["redacted"] = n_red
            yield Turn(src, ref, key, "recording", ts, idx, None, label, "unattributed", text,
                       f"recording:{rid}:{idx}:{start:g}-{end:g}", meta=meta,
                       title=title, map_to=map_to, conv_meta=conv_meta)


# --- the scan cache -----------------------------------------------------------------------------------------

SCAN_CACHE_VERSION = 2         # bump when what the CLI reader yields changes for the same input
SCAN_PROGRESS_FILES = 500      # a scan progress line on stderr every this many files


class ScanCache:
    """What the CLI reader got from each transcript file, keyed by the file's signature (size, mtime) and by a
    key over the rules that shaped it (CLI_SKIP, the machine reasons, the redaction rules, the operator alias set,
    the cut limits and SCAN_CACHE_VERSION). A full transcript scan measured ~19 min on the host; with this, a
    resumed or repeated build parses only new or changed files. Lives in quotes.db (scan_cache); dropping the
    table only costs a rescan. write=False (reconcile) reads it and never writes."""

    def __init__(self, con, reg, write=True):
        self.con, self.write = con, write
        parts = [SCAN_CACHE_VERSION, CLI_SKIP, sorted(MACHINE_REASONS), [(r.kind, r.regex.pattern) for r in qr.RULES],
                 reg.operator if reg else None, sorted(reg.operator_aliases) if reg else None, PASTED_MIN_CHARS,
                 SEEN_MIN_CHARS, MACHINE_TEXT_CHARS]
        self.key = qs.norm_hash(json.dumps(parts, default=str))
        self.pending = 0
        if write:
            con.execute("DELETE FROM scan_cache WHERE rules_key IS NOT ?", (self.key,))

    def coverage(self, root=None):
        """(transcript files now, files this cache can serve as they are): a stat per file, nothing parsed."""
        try:
            have = set(self.con.execute("SELECT path, sig FROM scan_cache WHERE rules_key = ?", (self.key,)))
        except sqlite3.Error:
            have = set()
        root = Path(root or default_cli_root())
        files = list(root.glob("*/*.jsonl")) if root.is_dir() else []
        return len(files), sum(1 for p in files if (str(p), _sig(p)) in have)

    def get(self, path, sig):
        try:
            row = self.con.execute("SELECT payload FROM scan_cache WHERE path = ? AND sig = ? AND rules_key = ?",
                                   (path, sig, self.key)).fetchone()
        except sqlite3.Error:
            return None
        return json.loads(zlib.decompress(row[0])) if row else None

    def put(self, path, sig, payload):
        if not self.write:
            return
        self.con.execute("INSERT INTO scan_cache(path, sig, rules_key, payload) VALUES (?, ?, ?, ?) ON CONFLICT(path) "
                         "DO UPDATE SET sig = excluded.sig, rules_key = excluded.rules_key, payload = excluded.payload",
                         (path, sig, self.key, zlib.compress(json.dumps(payload).encode("utf-8"), 6)))
        self.pending += 1
        if self.pending >= 50:
            self.con.commit()
            self.pending = 0


# --- de-duplication -----------------------------------------------------------------------------------------

DAY_WINDOW_S = 120.0           # a day-file row and a transcript turn with the same text within 2 min are one turn
VOICE_WINDOW_S = 2.0           # one voice copy per (text, speaker, ts within 2 s)


class Dedup:
    """Decides, for each turn, whether it is a copy of one already kept. `check` returns the merge reason or None
    (keep it). quotes_sync loads it from the store, so later runs see earlier ones; reconcile starts it empty."""

    def __init__(self):
        self.seen = set()
        self.cli_uuid = {}                         # transcript uuid -> quote_id that owns it
        self.day_uuid = {}                         # uuid a kept day row cites -> its quote_id
        self.by_hash = defaultdict(list)           # (source, text hash) -> [(epoch s, speaker key, quote_id)]
        self.transcript_uuids = set()              # every transcript user turn seen, skipped ones included
        self.skipped_hashes = set()                # seen_hash of every transcript user turn the CLI reader skipped
        self.horizon = None                        # earliest transcript user turn: day rows must come before it

    def note_seen(self, rows):
        """Record transcript user turns (uuid, seen_hash, ts, skipped), from CliReader.seen or cli_seen."""
        for uuid, h, ts, skipped in rows:
            if uuid:
                self.transcript_uuids.add(uuid)
            if skipped and h:
                self.skipped_hashes.add(h)
            if ts and (self.horizon is None or ts < self.horizon):
                self.horizon = ts

    @classmethod
    def from_db(cls, con):
        d = cls()
        d.note_seen(con.execute("SELECT uuid, raw_hash, ts, skipped FROM cli_seen"))
        for qid, source, turn_key, text, ts, speaker, raw, meta in con.execute(
                "SELECT quote_id, source, turn_key, text, ts, speaker, speaker_raw, meta FROM quotes "
                "WHERE source IN ('cli', 'cli-day', 'voice')"):
            h = qs.key_hash(text)
            if source == "cli":
                d.cli_uuid[turn_key] = qid
            elif source == "cli-day":
                cited = json.loads(meta or "{}").get("cited_uuid")
                if cited:
                    d.day_uuid[cited] = qid
            if ts:
                d.by_hash[(source, h)].append((qs.epoch(ts), speaker or raw, qid))
        return d

    def _near(self, source, t, window, same_speaker):
        if not t.ts:
            return False
        e = qs.epoch(t.ts)
        who = t.speaker or t.speaker_raw
        for e2, who2, qid in self.by_hash.get((source, t.text_hash), ()):
            if qid != t.quote_id and abs(e2 - e) <= window and (not same_speaker or who2 == who):
                return True
        return False

    def check(self, t):
        qid = t.quote_id
        if qid in self.seen:
            return "same-key"
        if t.source == "cli":
            owner = self.cli_uuid.get(t.uuid)
            if owner and owner != qid:
                return "uuid"
            if t.uuid in self.day_uuid:
                return "day-uuid"
            if self._near("cli-day", t, DAY_WINDOW_S, False):
                return "day-text"
        elif t.source == "cli-day":
            if t.uuid and (t.uuid in self.cli_uuid or t.uuid in self.transcript_uuids):
                return "transcript-uuid"           # it cites a transcript turn: that turn decides, kept or skipped
            if t.raw_hash and t.raw_hash in self.skipped_hashes:
                return "transcript-skipped-text"   # the transcript reader skipped this text as machine-made
            if self._near("cli", t, DAY_WINDOW_S, False):
                return "cli-text"
        elif t.source == "voice":
            if self._near("voice", t, VOICE_WINDOW_S, True):
                return "voice-copy"
        return None

    def add(self, t):
        qid = t.quote_id
        self.seen.add(qid)
        if t.source == "cli":
            self.cli_uuid.setdefault(t.uuid, qid)
        elif t.source == "cli-day" and t.uuid:
            self.day_uuid.setdefault(t.uuid, qid)
        if t.source in ("cli", "cli-day", "voice") and t.ts:
            self.by_hash[(t.source, t.text_hash)].append((qs.epoch(t.ts), t.speaker or t.speaker_raw, qid))
