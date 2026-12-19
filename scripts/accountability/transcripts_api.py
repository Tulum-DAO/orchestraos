"""Friday reads served call recordings. Contract: transcripts-scope.md revision 2.

Pure functions. The gateway adds the routes. Recordings and the people table are read only.
Nothing here prints or logs transcript text, titles, snippets, folder names, or search words.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from accountability import ledger, peer_api

Result = Tuple[int, Dict[str, Any]]

NOT_FOUND = "not found"
NO_RECORDINGS = "no recordings"
TOPIC_NOTE = "topic searches titles and summaries"
SPAN_SKIP_NOTE = "turns without a timestamp were skipped"
SNIPPET_CAP = 240
GIST_FALLBACK_CAP = 600
GIST_CAP = 2000
TURN_BUDGET = peer_api.RESPONSE_BUDGET
FIND_LIMIT_CAP = 50
AROUND_CAP = 900
DEFAULT_PEOPLE_DB = "~/.orchestra/state/tasks.db"
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_TURN_HEAD = re.compile(
    r"^\*\*(?P<speaker>.*?)\*\*(?:\s+_\[(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)\]_)?\s*$"
)
_BARE_TS = re.compile(r"^_\[(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)\]_\s*$")
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

_RESULT_FIELDS = ("recording_id", "title", "date", "duration_s", "category", "people", "snippet")
_PULL_FIELDS = ("recording_id", "title", "date", "duration_s", "category", "people", "gist", "turns",
                "truncated", "next_turn", "note")


def _enter(principal: str, fn: str) -> Optional[Result]:
    """403 unknown, then 403 narrow, then the shared hourly budget. Narrow never reaches the counter."""
    principal = str(principal or "")
    if principal not in peer_api.PEERS:
        peer_api._audit(principal[:64], fn, 403)
        return 403, {"error": "forbidden"}
    if peer_api.profile_of(principal) != "full":
        peer_api._audit(principal, fn, 403)
        return 403, {"error": "forbidden"}
    return peer_api._gate(principal, fn, read=True)


def _root() -> str:
    return os.path.expanduser(os.environ.get("POCKET_RECORDINGS_DIR") or peer_api.DEFAULT_POCKET_DIR)


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _read_text(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _stamp_seconds(stamp: Optional[str]) -> Optional[int]:
    if not stamp:
        return None
    parts = stamp.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def _at_seconds(at: Any) -> Optional[int]:
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return int(at)
    if isinstance(at, str):
        text = at.strip()
        if text.isdigit():
            return int(text)
        return _stamp_seconds(text)
    return None


def _sections(md: str) -> Dict[str, str]:
    """Map a markdown heading to the text under it, up to the next heading of the same or higher level."""
    out: Dict[str, str] = {}
    current, buf = None, []
    for line in md.splitlines():
        if line.startswith("## "):
            if current is not None:
                out[current] = "\n".join(buf).strip()
            current = line[3:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        out[current] = "\n".join(buf).strip()
    return out


def _overview(path: str) -> Tuple[str, List[str]]:
    """Summary text and ## headings. Stops at the Transcript section, so a find does not read its body."""
    summary: List[str] = []
    headings: List[str] = []
    in_summary = False
    try:
        with open(path) as f:
            for line in f:
                line = line.rstrip("\n")
                if line.startswith("## "):
                    if in_summary:
                        in_summary = False
                    heading = line[3:].strip()
                    headings.append(heading)
                    if heading == "Transcript":
                        break
                    in_summary = heading == "Summary"
                    if in_summary:
                        summary = []
                    continue
                if in_summary:
                    summary.append(line)
    except OSError:
        return "", []
    return "\n".join(summary).strip(), headings


def _chunks(text: str, budget: int) -> List[str]:
    """Pieces of at most `budget` characters. Prefer a line boundary. A longer line is cut at the budget."""
    if len(text) <= budget:
        return [text]
    chunks: List[str] = []
    rest = text
    while rest:
        if len(rest) <= budget:
            chunks.append(rest)
            break
        window = rest[:budget]
        cut = window.rfind("\n")
        if cut > 0:
            piece = window[:cut]
        elif cut == 0:
            later = window.find("\n", 1)
            piece = window[:later] if later > 0 else window
        else:
            piece = window
        chunks.append(piece)
        rest = rest[len(piece):]
    return chunks


def _turns(md: str) -> List[Dict[str, Any]]:
    """Turns from the Transcript section. A header with no timestamp has at null.
    A section with no headers at all is one turn."""
    body = _sections(md).get("Transcript", "")
    lines = body.splitlines()
    turns: List[Dict[str, Any]] = []
    speaker, at, buf = None, None, []
    started = False

    def flush() -> None:
        if not started:
            return
        turns.append({"speaker": speaker or "", "at": at, "text": "\n".join(buf).strip()})

    for line in lines:
        head = _TURN_HEAD.match(line)
        bare = _BARE_TS.match(line)
        if head or bare:
            flush()
            started = True
            buf = []
            if head:
                speaker = head.group("speaker").strip()
                at = head.group("ts")
            else:
                speaker = ""
                at = bare.group("ts")
        elif started:
            buf.append(line)
    flush()
    if not turns:
        text = body.strip()
        if text:
            turns.append({"speaker": "", "at": None, "text": text})
    split: List[Dict[str, Any]] = []
    for turn in turns:
        chunks = _chunks(turn["text"], TURN_BUDGET)
        if len(chunks) == 1:
            split.append({"speaker": turn["speaker"], "at": turn["at"], "text": chunks[0]})
        else:
            for number, chunk in enumerate(chunks, start=1):
                split.append({"speaker": turn["speaker"], "at": turn["at"], "text": chunk, "part": number})
    for i, turn in enumerate(split):
        turn["i"] = i
    return split


def _served_ids(cats: Dict[str, List[Optional[str]]], deny: set) -> set:
    """An id is served only when every folder copy is a served category and none is deny-listed.
    Copies are grouped by lowercased id, so one excluded copy withholds the recording."""
    grouped: Dict[str, List[Optional[str]]] = {}
    for rid, copies in cats.items():
        grouped.setdefault(str(rid).strip().lower(), []).extend(copies or [])
    out = set()
    for key, copies in grouped.items():
        if not key or key in deny or not copies:
            continue
        if all(isinstance(c, str) and peer_api._served_category(c) for c in copies):
            out.add(key)
    return out


def _recordings() -> List[Dict[str, Any]]:
    """One row per folder whose recording id is served. Folder names stay inside this process."""
    root = _root()
    cats = peer_api._recording_categories()
    deny = peer_api._denylist()
    served = _served_ids(cats, deny)
    rows = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        meta = _read_json(os.path.join(entry.path, "meta.json"))
        if not meta:
            continue
        rid = str(meta.get("recording_id") or "").lower()
        if rid not in served:
            continue
        summary, headings = _overview(os.path.join(entry.path, "transcript.md"))
        created = str(meta.get("created_at") or "")
        date_m = _DATE.match(created)
        duration = meta.get("duration")
        rows.append({
            "recording_id": rid,
            "folder": entry.name,
            "title": str(meta.get("title") or ""),
            "date": date_m.group(1) if date_m else "",
            "duration_s": duration if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
            "category": str(meta.get("category") or ""),
            "summary": summary,
            "headings": headings,
            "created": created,
        })
    rows.sort(key=lambda r: r["created"], reverse=True)
    # One id, one row. People links on every served folder still count. Newest folder supplies the text.
    merged: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        current = merged.get(row["recording_id"])
        if current is None:
            row["folders"] = {row["folder"]}
            merged[row["recording_id"]] = row
        else:
            current["folders"].add(row["folder"])
    return list(merged.values())


def _people_db() -> str:
    """The env var is the test override. Production reads the live tasks database."""
    return os.path.expanduser(os.environ.get("PEOPLE_DB") or DEFAULT_PEOPLE_DB)


def _people() -> List[Dict[str, Any]]:
    path = _people_db()
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        try:
            found = con.execute(
                "SELECT name, aliases, recording_ids FROM people"
                " WHERE merged_into IS NULL AND tenant_id IN ('shaw', 'operator')"
            ).fetchall()
        except sqlite3.Error:
            return []
    finally:
        con.close()
    out = []
    for row in found:
        try:
            aliases = json.loads(row["aliases"] or "[]")
        except ValueError:
            aliases = []
        try:
            folders = json.loads(row["recording_ids"] or "[]")
        except ValueError:
            folders = []
        names = [str(row["name"])] if row["name"] else []
        names += [a for a in aliases if isinstance(a, str)]
        out.append({
            "names": names,
            "folders": {f for f in folders if isinstance(f, str)},
        })
    return out


def _names_for(folders: set, people: List[Dict[str, Any]]) -> List[str]:
    names = []
    for person in people:
        if folders & person["folders"] and person["names"]:
            names.append(person["names"][0])
    return sorted(set(names))


def _public(row: Dict[str, Any], people: List[Dict[str, Any]], *, snippet: Optional[str] = None,
            gist: Optional[str] = None, turns: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    body = {
        "recording_id": row["recording_id"],
        "title": row["title"],
        "date": row["date"],
        "duration_s": row["duration_s"],
        "category": row["category"],
        "people": _names_for(row["folders"], people),
    }
    if snippet is not None:
        body["snippet"] = snippet
    if gist is not None:
        body["gist"] = gist
    if turns is not None:
        shown = []
        for t in turns:
            item = {"i": t["i"], "speaker": t["speaker"], "at": t["at"], "text": t["text"]}
            if "part" in t:
                item["part"] = t["part"]
            shown.append(item)
        body["turns"] = shown
    return body


def _by_id(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {r["recording_id"]: r for r in rows}


def _resolve(ref: str, rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A served recording for this ref, or None. Missing and excluded are the same None."""
    text = (ref or "").strip()
    by_id = _by_id(rows)
    pocket = peer_api._POCKET_REF.match(text)
    if pocket:
        return by_id.get(pocket.group(1).lower())
    if _UUID.match(text):
        return by_id.get(text.lower())
    oid = None
    if text.startswith("obl_"):
        oid = text
    else:
        card = ledger.by_card(text, os.environ.get("ACCOUNTABILITY_DB"))
        if card:
            oid = card.get("id")
    if not oid:
        return None
    for ev in ledger.evidence(oid, os.environ.get("ACCOUNTABILITY_DB")):
        source_ref = ev.get("source_ref") or ""
        matched = peer_api._POCKET_REF.match(source_ref)
        if matched and matched.group(1).lower() in by_id:
            return by_id[matched.group(1).lower()]
    return None


def _filters_used(person, date_from, date_to, topic) -> List[str]:
    kinds = []
    if person:
        kinds.append("person")
    if date_from or date_to:
        kinds.append("date")
    if topic:
        kinds.append("topic")
    return kinds


def find(principal: str, person: Optional[str] = None, date_from: Optional[str] = None,
         date_to: Optional[str] = None, topic: Optional[str] = None, limit: int = 20) -> Result:
    denied = _enter(principal, "find")
    if denied:
        return denied
    kinds = _filters_used(person, date_from, date_to, topic)
    if not kinds:
        return peer_api._done(principal, "find", (400, {"error": "at least one filter is required"}))
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 20
    cap = max(1, min(cap, FIND_LIMIT_CAP))
    rows = _recordings()
    people = _people()
    if person:
        want = person.casefold()
        folders = set()
        known = False
        for item in people:
            if any(n.casefold() == want for n in item["names"]):
                known = True
                folders |= item["folders"]
        if not known or not any(r["folders"] & folders for r in rows):
            # Unknown, and a known person whose recordings are all excluded, look the same.
            return peer_api._done(principal, "find", (200, {"results": [], "note": NO_RECORDINGS}),
                                   filters=kinds)
        rows = [r for r in rows if r["folders"] & folders]
    if date_from:
        rows = [r for r in rows if r["date"] and r["date"] >= date_from]
    if date_to:
        rows = [r for r in rows if r["date"] and r["date"] <= date_to]
    if topic:
        needle = topic.casefold()
        rows = [r for r in rows if needle in " ".join([r["title"], r["summary"], *r["headings"]]).casefold()]
    chosen = rows[:cap]
    results = [_public(r, people, snippet=r["summary"][:SNIPPET_CAP]) for r in chosen]
    note = TOPIC_NOTE if topic else ""
    return peer_api._done(principal, "find", (200, {"results": results, "note": note}),
                           [r["recording_id"] for r in chosen], filters=kinds)


def _page(turns: List[Dict[str, Any]], start: int) -> Tuple[List[Dict[str, Any]], bool, Optional[int]]:
    out = []
    used = 0
    i = max(0, start)
    while i < len(turns):
        size = len(turns[i].get("text") or "")
        if used + size > TURN_BUDGET:
            return out, True, i
        out.append(turns[i])
        used += size
        i += 1
        if used >= TURN_BUDGET:
            nxt = i if i < len(turns) else None
            return out, nxt is not None, nxt
    return out, False, None


def pull(principal: str, ref: str, mode: str = "gist", at: Any = None, around_s: int = 120,
         from_turn: int = 0) -> Result:
    denied = _enter(principal, "pull")
    if denied:
        return denied
    if mode not in ("gist", "full", "span"):
        return peer_api._done(principal, "pull", (400, {"error": "mode must be gist, full, or span"}))
    center = window = None
    if mode == "span":
        # 400 before any lookup, so a bad span cannot tell a missing recording from an excluded one.
        center = _at_seconds(at)
        if center is None:
            return peer_api._done(principal, "pull", (400, {"error": "span needs at"}), mode=mode)
        try:
            window = int(around_s)
        except (TypeError, ValueError):
            window = 120
        window = max(0, min(window, AROUND_CAP))
    row = _resolve(ref, _recordings())
    if row is None:
        return peer_api._done(principal, "pull", (404, {"error": NOT_FOUND}), mode=mode)
    _load_turns(row)
    people = _people()
    text_out = mode in ("full", "span")
    try:
        start = int(from_turn)
    except (TypeError, ValueError):
        start = 0
    if start < 0:
        start = 0
    if mode == "gist":
        body = _public(row, people, gist=row["gist"])
        return peer_api._done(principal, "pull", (200, body), [row["recording_id"]], text=False, mode=mode)
    if mode == "full":
        turns, truncated, nxt = _page(row["turns"], start)
        body = _public(row, people, turns=turns)
        if truncated:
            body["truncated"] = True
            body["next_turn"] = nxt
        return peer_api._done(principal, "pull", (200, body), [row["recording_id"]], text=text_out, mode=mode)
    kept, used, nxt = [], 0, None
    skipped = any(_stamp_seconds(turn.get("at")) is None for turn in row["turns"])
    for turn in row["turns"]:
        stamp = _stamp_seconds(turn.get("at"))
        if stamp is None:
            continue
        if not (center - window <= stamp <= center + window) or turn["i"] < start:
            continue
        size = len(turn.get("text") or "")
        if used + size > TURN_BUDGET:
            nxt = turn["i"]
            break
        kept.append(turn)
        used += size
    body = _public(row, people, turns=kept)
    if skipped:
        body["note"] = SPAN_SKIP_NOTE
    if nxt is not None:
        body["truncated"] = True
        body["next_turn"] = nxt
    span = {"at": center, "around_s": window}
    return peer_api._done(principal, "pull", (200, body), [row["recording_id"]], text=True, mode=mode,
                           span=span)


def _load_turns(row: Dict[str, Any]) -> None:
    """Parse the one resolved transcript. Find never does this."""
    md = _read_text(os.path.join(_root(), row["folder"], "transcript.md"))
    turns = _turns(md)
    if row["summary"]:
        gist = row["summary"][:GIST_CAP]
    else:
        joined = "\n".join(t["text"] for t in turns if t.get("text"))
        gist = joined[:GIST_FALLBACK_CAP]
    row["turns"] = turns
    row["gist"] = gist
