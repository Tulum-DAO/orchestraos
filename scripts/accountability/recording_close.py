"""A recorded call closes the "call X" row it answers (gm GO; proof by effect, never a time guess).

A row is a CALL row when its line leads with call / phone / talk to / catch up with / get on a call /
meet (with) ... and its person has a FULL name (a bare first name never matches a speaker). Its
evidence is the first Pocket recording made AFTER the row was first seen whose transcript has that
full name as a diarized speaker (`**Name**` lines in transcript.md).

  * A bare call-back / catch-up row ("Call Kit back", "Catch up with Kit when it suits") closes on
    that recording alone.
  * A TOPIC row ("Call Kit about the contract", "... to agree on payments") closes only when Jev,
    reading the transcript, says the topic was discussed (noul >= YES). The transcript line that best
    matches the topic is stored as the evidence quote.
  * An unproven topic row is NOT closed and gets no card note and no question: the person's brief
    item carries a context line instead ("you spoke with Kit on Dec 28"; briefs reads `call_seen`).

Each row is checked once per recording (`call_seen`), so Jev is asked again only when a newer
recording with that person lands. Rows and call_seen are written only by `run(apply=True)`; opening
the register (either mode) runs its usual migrations and creates call_seen if missing. A closed row's
card_id is returned: the caller retires that card (the register cannot). The owner's own rows never
match (he speaks on every recording).
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

try:
    from . import ledger, stakes, wording
except ImportError:  # run as a script
    import ledger, stakes, wording  # type: ignore

YES = 0.7
ROOT = "~/pocket-recordings"
EXCERPT_CAP = 6000     # transcript chars Jev reads, centred on the best-matching line
CLOSE_STATUSES = ("open", "offered", "declined")

_CALL = re.compile(
    r"^\s*(?:(?:\w+\s+){0,2}to\s+)?(?:call|phone|ring|talk (?:to|with)|speak (?:to|with)|catch up with|"
    r"(?:get|hop|jump) on a call with|have a call with|meet(?: with)?)\b", re.I)
_TOPIC = re.compile(r"\b(?:about|regarding|re:|discuss|agree|go over|review|decide|confirm|finali[sz]e|"
                    r"settle|sort out|walk (?:him|her|them) through|present|pitch)\b", re.I)
# a diarized turn: "**Name** _[mm:ss]_" inside the transcript section (bold in a summary is not a speaker)
_SPEAKER = re.compile(r"^\*\*([^*]+)\*\*\s+_\[\d", re.M)

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_seen (
  obligation_id  TEXT PRIMARY KEY,
  recording      TEXT NOT NULL,      -- the recording directory (~-relative)
  recording_ts   INTEGER NOT NULL,
  verdict        TEXT NOT NULL CHECK (verdict IN ('closed_bare','closed_topic','unproven')),
  quote          TEXT,
  checked_at     INTEGER NOT NULL
);
"""


def connect(path: Optional[str] = None):
    con = ledger.connect(path)
    con.executescript(SCHEMA)
    return con


def is_call_row(what: str) -> bool:
    return bool(_CALL.search(what or ""))


def is_topic(what: str) -> bool:
    return bool(_TOPIC.search(what or ""))


def _full(name: str) -> Optional[str]:
    n = " ".join((name or "").split()).lower()
    return n if len(n.split()) >= 2 else None


def recordings(root: str = ROOT) -> List[Dict[str, Any]]:
    """Every recording with a creation time and its named speakers (unknown/numbered ones dropped)."""
    out = []
    for d in sorted(glob.glob(os.path.join(os.path.expanduser(root), "*", ""))):
        try:
            with open(os.path.join(d, "meta.json")) as f:
                at = json.load(f).get("created_at")
            with open(os.path.join(d, "transcript.md")) as f:
                text = f.read()
        except (OSError, ValueError):
            continue
        if not at:
            continue
        ts = int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp())
        speakers = {" ".join(s.split()).lower() for s in _SPEAKER.findall(_body(text))
                    if not re.match(r"(?i)(unknown speaker|speaker_?\d)", s.strip())}
        out.append({"ts": ts, "dir": d, "speakers": speakers, "text": text})
    out.sort(key=lambda r: r["ts"])
    return out


def _tilde(d: str) -> str:
    home = os.path.expanduser("~")
    return "~" + d[len(home):] if d.startswith(home) else d


def _body(text: str) -> str:
    i = text.find("## Transcript")
    return text[i:] if i >= 0 else text


def best_line(text: str, what: str) -> str:
    """The transcript line sharing the most content words with the task (the evidence quote)."""
    want = ledger._tokens(what)
    best, score = "", 0
    for line in _body(text).splitlines():
        line = line.strip()
        if not line or line.startswith(("**", "#")):
            continue
        s = len(want & ledger._tokens(line))
        if s > score:
            best, score = line, s
    return best[:300]


def _excerpt(text: str, quote: str) -> str:
    body = _body(text)
    i = body.find(quote) if quote else -1
    if i < 0 or len(body) <= EXCERPT_CAP:
        return body[:EXCERPT_CAP]
    start = max(0, i - EXCERPT_CAP // 2)
    return body[start:start + EXCERPT_CAP]


TOPIC_Q = {"discussed": {
    "type": "noul",
    "instructions": ("`transcript` is a recorded call. `task` is something the owner said he would talk "
                     "about with `person`. Did this call actually discuss that topic (not just mention the "
                     "person or schedule another call)?"),
    "criteria": {"true": "the topic was discussed on this call", "false": "the topic was not discussed"}}}


def _yes(answer: Dict[str, Any]) -> bool:
    a = (answer or {}).get("discussed") if isinstance(answer, dict) else None
    try:
        return isinstance(a, dict) and float(a.get("noul") or 0) >= YES
    except (TypeError, ValueError):
        return False


def candidates(recs: List[Dict[str, Any]], path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Open call rows + the first recording after their first sighting with the full name as a speaker.
    A row already checked against that same recording is skipped."""
    con = connect(path)
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT o.id, o.person, o.what, o.direction, o.status, o.created_at, o.card_id,"
            " (SELECT MIN(e.ts) FROM evidence e WHERE e.obligation_id=o.id) AS first_seen,"
            " c.recording_ts AS seen_ts FROM obligations o LEFT JOIN call_seen c ON c.obligation_id=o.id"
            f" WHERE o.status IN ({','.join('?' * len(CLOSE_STATUSES))}) AND o.direction IN ('promised','asked')",
            CLOSE_STATUSES)]
    finally:
        con.close()
    owners = {n.lower() for n in wording.owner_names()}
    if not owners:
        return []             # fail closed: without OWNER_NAMES the owner's own rows cannot be told apart
    out = []
    for r in rows:
        full = _full(r["person"])
        if not full or not is_call_row(r["what"]):
            continue
        if full in owners:
            continue          # the owner speaks on every recording: never his own row
        # the first recording after the row was first seen AND after the one already checked, so an
        # unproven topic is asked again when a newer call with that person lands
        after = max(r["first_seen"] or r["created_at"], r["seen_ts"] or 0)
        rec = next((x for x in recs if x["ts"] > after and full in x["speakers"]), None)
        if rec is None:
            continue
        out.append({**r, "recording": rec})
    return out


def run(decide: Callable, *, now: Optional[int] = None, path: Optional[str] = None, root: str = ROOT,
        apply: bool = False, recs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Check every candidate. apply=False is the dry run: verdicts only, no row or call_seen written."""
    now = int(now if now is not None else time.time())
    recs = recordings(root) if recs is None else recs
    counts: Dict[str, Any] = {"candidates": 0, "closed_bare": 0, "closed_topic": 0, "unproven": 0,
                              "errors": 0, "rows": []}
    for c in candidates(recs, path):
        counts["candidates"] += 1
        rec, what = c["recording"], c["what"]
        quote = best_line(rec["text"], what)
        if not is_topic(what):
            verdict = "closed_bare"
        else:
            try:
                ans = decide({"task": what, "person": c["person"], "transcript": _excerpt(rec["text"], quote)},
                             TOPIC_Q)["answers"]
            except Exception:
                counts["errors"] += 1
                continue
            verdict = "closed_topic" if _yes(ans) else "unproven"
        counts[verdict] += 1
        counts["rows"].append({"id": c["id"], "verdict": verdict, "recording": _tilde(rec["dir"]),
                               "card_id": c.get("card_id")})   # a closed row's card: the caller retires it
        if apply:
            if _apply(c, rec, verdict, quote if verdict == "closed_topic" else None, now, path) is False:
                counts[verdict] -= 1
                counts["rows"].pop()
                counts["skipped_moved"] = counts.get("skipped_moved", 0) + 1
    return counts


def _apply(c: Dict[str, Any], rec: Dict[str, Any], verdict: str, quote: Optional[str], now: int,
           path: Optional[str]) -> Optional[bool]:
    where = _tilde(rec["dir"])
    cur = ledger.get(c["id"], path)
    if cur is None or cur["status"] not in CLOSE_STATUSES:
        return False          # closed or moved since candidates() read it: leave it (record would add a row)
    if verdict.startswith("closed"):
        d = datetime.fromtimestamp(rec["ts"], stakes.tz())
        label = f"Call with {(c['person'] or 'them').split()[0]} ({d.strftime('%b')} {d.day})"   # owner-facing
        got = ledger.record(person=c["person"], what=c["what"], direction=c["direction"], source="postcall:recording",
                      source_ref=f"recording:{os.path.basename(rec['dir'].rstrip('/'))}#call-held:{c['id']}",
                      ts=rec["ts"], match_id=c["id"], similar=False, excerpt=quote or "",
                      label=label, path=path)   # the recording path stays in source_ref + call_seen
        if got["id"] != c["id"]:
            return False      # the row moved meanwhile (closed elsewhere): never close a stand-in
        ledger.mark_done(c["id"], path)
    con = connect(path)
    try:
        with con:
            con.execute("INSERT OR REPLACE INTO call_seen VALUES (?,?,?,?,?,?)",
                        (c["id"], where, rec["ts"], verdict, quote, now))
    finally:
        con.close()


def spoke_lines(path: Optional[str] = None) -> Dict[str, int]:
    """Row id -> recording time, for unproven topic rows (the brief's "you spoke with X on <date>")."""
    con = connect(path)
    try:
        return dict(con.execute("SELECT obligation_id, recording_ts FROM call_seen WHERE verdict='unproven'"))
    finally:
        con.close()


def live_decide(state, questions):
    import sys
    sys.path.insert(0, os.path.expanduser("~/orchestra-overlay/scripts"))
    from jev.client import default_decide
    return default_decide(state, questions)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Close call rows a recorded call answers (dry run by default).")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    print(json.dumps(run(live_decide, apply=a.apply), indent=1))
