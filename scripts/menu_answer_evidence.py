"""menu_answer_evidence — did the agent's own log record an answer to this question?

A menu card the bridge mirrored from a Claude Code AskUserQuestion is cleared by menu_bridge.reconcile_orphans once
the menu is gone from the pane. Without more than "not on screen" that waits out a grace (3 ticks and 180 s: a
parked AskUserQuestion reads state=working, so one read without the menu is not proof). The session log IS proof:
the AskUserQuestion tool_use that asked this question, followed by its tool_result, means it was answered, and the
tool_result's timestamp is when. That card is cleared at once, with that time as answered_at (gm msg_eb96fe79: a
card answered in the pane stayed pending ~95 s after its answer, with no answered_at).

The same log also gives a card its FULL question (pending_question): a long question the pane showed only a slice of
is filled from the AskUserQuestion still waiting for its answer (menu_bridge._fill_full_question).

Claude Code only (its log is ~/.claude/projects/<slug>/<session id>.jsonl; CLAUDE_PROJECTS_DIR overrides). Reads at
most the last TAIL_BYTES of the log. Fail-open: anything missing or unreadable is "no evidence" (None), and the
grace decides as before.
"""
import glob
import json
import os
import re

CLAUDE_PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR", os.path.expanduser("~/.claude/projects"))
TAIL_BYTES = 4 * 1024 * 1024
MIN_SLICE = 20          # pending_question: fewer non-space characters than this cannot pin one question
_SID = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z_-]{7,80}\Z")


def _norm(text):
    return re.sub(r"\s+", "", str(text or "")).lower()


def session_log(session_id, projects=None):
    """The Claude Code log of `session_id`, or None. A session id that is not a plain id never reaches glob."""
    if not session_id or not _SID.match(str(session_id)):
        return None
    hits = glob.glob(os.path.join(projects or CLAUDE_PROJECTS, "*", f"{session_id}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def _tail_lines(path, limit=TAIL_BYTES):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - limit)
        f.seek(start)
        data = f.read()
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]                       # the first line may start mid-record
    return lines


def answered_at(session_id, question, projects=None):
    """The ISO time the log's AskUserQuestion that asked `question` got its tool_result, or None. Matches the
    question text with whitespace and case ignored (the card holds the detector's capture of the same words).
    The newest such ask wins: the same question asked again later must be answered again."""
    want = _norm(question)
    if not want:
        return None
    try:
        path = session_log(session_id, projects)
        if not path:
            return None
        asked = {}                               # tool_use id -> the order it was asked in
        answered = {}                            # tool_use id -> tool_result timestamp
        order = 0
        for raw in _tail_lines(path):
            if b"AskUserQuestion" not in raw and b"tool_result" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name") == "AskUserQuestion":
                    qs = (part.get("input") or {}).get("questions") or []
                    if any(isinstance(q, dict) and _norm(q.get("question")) == want for q in qs):
                        order += 1
                        asked[part.get("id")] = order
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in asked:
                    answered[part.get("tool_use_id")] = rec.get("timestamp")
        if not asked:
            return None
        newest = max(asked, key=asked.get)
        return answered.get(newest) or None
    except (OSError, ValueError, TypeError):
        return None


def _label(text):
    return _norm(re.sub(r"[☐☑☒✔✓]", "", str(text or "")).rstrip("…"))


def _labels_match(asked, shown):
    """The ask's option labels are the menu's first options, in order (the menu adds its own "Type something." and
    "Chat about this" after them). A shown label may be the head of the asked one: a narrow pane cuts a long label."""
    asked = [_label(o.get("label") if isinstance(o, dict) else o) for o in asked or []]
    shown = [_label(s) for s in shown or []]
    if not asked or len(asked) > len(shown):
        return False
    return all(s and (a == s or a.startswith(s)) for a, s in zip(asked, shown))


def pending_question(session_id, visible, labels, projects=None):
    """The full question of the newest AskUserQuestion in the log still waiting for its answer (no tool_result) whose
    question CONTAINS `visible` and whose option labels are `labels`, or None.

    `visible` is what the pane showed of a question too long for it: a slice from its middle (the detector's walk
    reaches seven rows up; the pane top can cut it too), maybe ending in the detector's "…". Compared with whitespace
    and case ignored, like answered_at, so a re-wrap at another pane width still matches. Fail-open: anything missing
    or unreadable is None, and the card keeps the visible text."""
    want = _norm(re.sub(r"…\s*\Z", "", str(visible or "").strip()))
    if len(want) < MIN_SLICE:
        return None
    try:
        path = session_log(session_id, projects)
        if not path:
            return None
        found = []                               # (tool_use id, full question), in the order asked
        answered = set()
        for raw in _tail_lines(path):
            if b"AskUserQuestion" not in raw and b"tool_result" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name") == "AskUserQuestion":
                    for q in (part.get("input") or {}).get("questions") or []:
                        if isinstance(q, dict) and isinstance(q.get("question"), str) \
                                and want in _norm(q["question"]) and _labels_match(q.get("options"), labels):
                            found.append((part.get("id"), q["question"]))
                elif part.get("type") == "tool_result":
                    answered.add(part.get("tool_use_id"))
        waiting = [q for tid, q in found if tid not in answered]
        return waiting[-1] if waiting else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def pending_ask(session_id, tool_use_id, projects=None):
    """The `questions` list of the AskUserQuestion with this tool_use id, while it still waits for its answer, or None.

    The structured question a menu card is built from (gm msg_58acf8fd): per question its full text, header,
    multiSelect and options with label, description and preview, none of which the pane shows whole. The bridge
    already proves the card's instance (menu_instance) as this tool_use id. Answered (a tool_result for it), not in
    the log's tail, not a list of question dicts, or any error: None, and the card keeps the pane's text."""
    if not tool_use_id or not isinstance(tool_use_id, str):
        return None
    try:
        path = session_log(session_id, projects)
        if not path:
            return None
        found = None
        tid = tool_use_id.encode()
        for raw in _tail_lines(path):
            if tid not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("id") == tool_use_id \
                        and part.get("name") == "AskUserQuestion":
                    qs = (part.get("input") or {}).get("questions")
                    if isinstance(qs, list) and qs and all(isinstance(q, dict) for q in qs):
                        found = qs
                elif part.get("type") == "tool_result" and part.get("tool_use_id") == tool_use_id:
                    return None                  # answered: nothing to build a card from
        return found
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def answered_notes(session_id, tool_use_id, projects=None):
    """{question: notes} the answer to the AskUserQuestion `tool_use_id` carried (Claude Code records them as the
    tool result's toolUseResult.annotations[question].notes), {} when answered with no note, None when no answer to
    that ask is in the log yet (or any error). The evidence that a pick's note reached the agent (menu_resume_note)."""
    got = answered_result(session_id, tool_use_id, projects)
    return None if got is None else got["notes"]


def answered_result(session_id, tool_use_id, projects=None):
    """{"notes": {question: notes}, "answers": {question: the picked label}} of the answer to the AskUserQuestion
    `tool_use_id` (toolUseResult.annotations / .answers), None when no answer to that ask is in the log yet (or any
    error). A note sent with no pick reads "(notes only)" as its answer (2.1.284)."""
    if not tool_use_id or not isinstance(tool_use_id, str):
        return None
    try:
        path = session_log(session_id, projects)
        if not path:
            return None
        tid = tool_use_id.encode()
        found = None
        for raw in _tail_lines(path):
            if tid not in raw or b"tool_result" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
            if not isinstance(content, list) or not any(
                    isinstance(p, dict) and p.get("type") == "tool_result" and p.get("tool_use_id") == tool_use_id
                    for p in content):
                continue
            tur = rec.get("toolUseResult") if isinstance(rec.get("toolUseResult"), dict) else {}
            ann, ans = tur.get("annotations"), tur.get("answers")
            found = {"notes": {q: a["notes"] for q, a in (ann if isinstance(ann, dict) else {}).items()
                               if isinstance(a, dict) and isinstance(a.get("notes"), str)},
                     "answers": {q: str(a) for q, a in (ans if isinstance(ans, dict) else {}).items()}}
        return found
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def pending_ask_for_parts(session_id, part_questions, projects=None):
    """The `questions` of the newest AskUserQuestion still waiting for its answer that asks exactly these parts, or
    None. For a card with no proven instance (a multi-part card made from a walk): the ask must have one question per
    part, in order, each containing the part's pane text (whitespace, case and a trailing "…" ignored, at least
    MIN_SLICE characters each, like pending_question)."""
    want = [_norm(re.sub(r"…\s*\Z", "", str(q or "").strip())) for q in part_questions or []]
    if not want or any(len(w) < MIN_SLICE for w in want):
        return None
    try:
        path = session_log(session_id, projects)
        if not path:
            return None
        found, answered = [], set()
        for raw in _tail_lines(path):
            if b"AskUserQuestion" not in raw and b"tool_result" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name") == "AskUserQuestion":
                    qs = (part.get("input") or {}).get("questions")
                    if isinstance(qs, list) and len(qs) == len(want) and all(
                            isinstance(q, dict) and w in _norm(q.get("question")) for q, w in zip(qs, want)):
                        found.append((part.get("id"), qs))
                elif part.get("type") == "tool_result":
                    answered.add(part.get("tool_use_id"))
        waiting = [qs for tid, qs in found if tid not in answered]
        return waiting[-1] if waiting else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
