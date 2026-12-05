"""The owner's past calls, READ-ONLY, for Arturo's answers: "the call I had at 3 PM today", "my call with Jordan",
"what did we talk about on our call".

Two stores, and the owner never has to name one:
- WITH_YOU: calls with Arturo itself, one JSON record per call (ARTURO_VOICE_CALLS_DIR, default
  <ORCHESTRA_DIR>/state/voice-calls): started_at / ended_at (epoch) and turns (role user / arturo / tool, text).
- OTHERS: calls the owner recorded with other people, a folder per recording (ARTURO_RECORDINGS_DIR, default
  ~/pocket-recordings): meta.json (title, created_at UTC, duration seconds) and transcript.md ("## Summary" and other
  notes, then "## Transcript").
call_kind() picks the store from the owner's own words ("my call with Jordan", "the prospect call" -> OTHERS; "our
call", "you said" -> WITH_YOU; anything else -> BOTH, each hit labelled with its store).

What is spoken: the store, the local start time, the length and the summary (a recording's Summary section; for a call
with Arturo, the owner's first lines). A transcript only on an explicit ask, capped. Nothing outside the two folders is
ever read, symlinks included.

people_named(): a bare first name can mean more than one person. It lists everyone that name matches across the
received messages (by sender and channel) and the recent recordings, so Arturo asks "which one?" instead of answering
from the first match.
"""
import json
import os
import re
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone

from services.arturo import messages_read as mr

REC_ENV = "ARTURO_RECORDINGS_DIR"
PEOPLE_ENV = "ARTURO_PEOPLE_URL"      # the people table (one row per person: channels, recording_ids), read-only
VC_ENV = "ARTURO_VOICE_CALLS_DIR"
WITH_YOU, OTHERS, BOTH = "with_you", "others", "both"
LABEL = {WITH_YOU: "[your call with me]", OTHERS: "[recorded call]"}
TRANSCRIPT_MAX_CHARS = 6000
SUMMARY_SAY_WORDS = 90
GIST_MIN_WORDS = 4           # a call with Arturo is summed up by the owner's first lines of at least this many words
FIND_MAX = 5
AROUND_S = 90 * 60           # "about 3 PM": a call that started within 90 minutes of it
AROUND_MAX = 3               # ... the nearest few, not every call that day
PEOPLE_DAYS = 7              # recordings this recent count as people the owner "talked with earlier"
CHANNELS = {"imessage": "iMessage", "whatsapp": "WhatsApp"}

_WITH_YOU = re.compile(r"\bour (call|chat|conversation|talk)\b|\bwe (talked|spoke|discussed|chatted|were talking)\b"
                       r"|\byou (said|told|mentioned|suggested|promised)\b|\b(with|to) you\b|\blast time we\b")
_OTHERS = re.compile(r"\b(call|meeting|conversation|chat)s? (i had )?with (?!you\b)\w+|\b(call|meeting) i had\b"
                     r"|\bi had (with|at)\b|\b(prospect|client|sales|discovery|intro|partner)s? (call|meeting)\b"
                     r"|\brecord(ed|ing)\b|\bpocket\b|\bdid (?!you\b|we\b)\w+ (say|mention|tell|ask)\b")


def default_rec_root():
    return os.environ.get(REC_ENV) or os.path.expanduser("~/pocket-recordings")


def default_vc_root():
    base = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    return os.environ.get(VC_ENV) or os.path.join(base, "state", "voice-calls")


def call_kind(said):
    s = str(said or "").lower()
    if _WITH_YOU.search(s):
        return WITH_YOU
    if _OTHERS.search(s):
        return OTHERS
    return BOTH


def _inside(path, parent):
    """path's real location, if it sits directly in parent's real location; else None (symlinks resolved)."""
    real = os.path.realpath(path)
    return real if os.path.dirname(real) == os.path.realpath(parent) else None


def _read(path, parent):
    real = _inside(path, parent)
    if not real:
        return None
    try:
        with open(real) as f:
            return f.read()
    except OSError:
        return None


def _sections(md):
    """(head, summary): the text above '## Transcript' (summary + notes, never the spoken words) and the Summary."""
    head = md.split("\n## Transcript", 1)[0]
    m = re.search(r"^## Summary\s*\n(.*?)(?=^## |\Z)", head, re.S | re.M)
    return head, (m.group(1).strip() if m else "")


def _recording(root, slug):
    d = _inside(os.path.join(root, slug), root)
    meta = _read(os.path.join(d, "meta.json"), d) if d else None
    if not meta:
        return None
    try:
        meta = json.loads(meta)
        created = datetime.strptime(meta["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        duration = float(meta.get("duration") or 0)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    head, summary = _sections(_read(os.path.join(d, "transcript.md"), d) or "")
    title = str(meta.get("title") or slug)
    return {"id": slug, "store": OTHERS, "title": title, "created_at": int(created), "duration": duration,
            "summary": summary, "_text": title + "\n" + head}


def _voice_call(root, name):
    raw = _read(os.path.join(root, name), root)
    try:
        rec = json.loads(raw) if raw else None
        started, ended = float(rec["started_at"]), float(rec.get("ended_at") or rec["started_at"])
        turns = [t for t in rec.get("turns") or [] if isinstance(t, dict)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    said = [str(t.get("text") or "") for t in turns if t.get("role") == "user" and t.get("text")]
    gist = [x for x in said if len(x.split()) >= GIST_MIN_WORDS]          # "Hey, you" says nothing about the call
    spoken = [str(t.get("text") or "") for t in turns if t.get("role") in ("user", "arturo") and t.get("text")]
    return {"id": name[:-5], "store": WITH_YOU, "title": "Call with me", "created_at": int(started),
            "duration": max(0.0, ended - started), "summary": " / ".join(gist[:2]), "_text": "\n".join(spoken),
            "_turns": turns}


def _all(kind, rec, vc):
    out = []
    if kind in (OTHERS, BOTH):
        try:
            names = os.listdir(rec)
        except OSError:
            names = []
        out += [r for r in (_recording(rec, n) for n in names if not n.startswith(".")) if r]
    if kind in (WITH_YOU, BOTH):
        try:
            names = os.listdir(vc)
        except OSError:
            names = []
        out += [r for r in (_voice_call(vc, n) for n in names if n.endswith(".json") and not n.startswith(".")) if r]
    return sorted(out, key=lambda r: r["created_at"], reverse=True)


def _clock(around):
    """'3 PM', '3pm', '15:00', '3:30 pm' -> (hour, minute); None if unreadable."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?\s*", str(around or "").lower())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3):
        h = h % 12 + (12 if m.group(3).startswith("p") else 0)
    return (h, mi) if h < 24 and mi < 60 else None


def _word(word, text):
    return re.search(rf"\b{re.escape(word)}\b", text, re.I) is not None


def _public(r):
    return {k: v for k, v in r.items() if not k.startswith("_")}


def find(kind=BOTH, who=None, about=None, date=None, around=None, rec_root=None, vc_root=None, tz=None, now=None):
    """Calls matching every given filter, newest first (or nearest to `around`): who/about = words in the title or the
    notes (a recording) or in what was said (a call with Arturo); date = 'today', 'yesterday' or YYYY-MM-DD in tz;
    around = a clock time that day."""
    recs = _all(kind, rec_root or default_rec_root(), vc_root or default_vc_root())
    if who:
        recs = [r for r in recs if _word(who, r["_text"])]
    if about:
        words = [w for w in re.findall(r"\w+", about) if len(w) > 2]
        recs = [r for r in recs if all(_word(w, r["_text"]) for w in words)]
    if date:
        day = mr.resolve_date(date, tz=tz, now=now if now is not None else time.time())
        recs = [r for r in recs if datetime.fromtimestamp(r["created_at"], tz).strftime("%Y-%m-%d") == day]
        hm = _clock(around)
        if hm:
            y, mo, d = (int(x) for x in day.split("-"))
            target = datetime(y, mo, d, hm[0], hm[1], tzinfo=tz).timestamp()
            recs = sorted((r for r in recs if abs(r["created_at"] - target) <= AROUND_S),
                          key=lambda r: abs(r["created_at"] - target))[:AROUND_MAX]
    return [_public(r) for r in recs[:FIND_MAX]]


def _at(ts, tz):
    return datetime.fromtimestamp(ts, tz).strftime("%a %-I:%M %p")


def say_found(recs, tz=None, empty="No call matches that."):
    if not recs:
        return empty
    lines = []
    for r in recs:
        words = r["summary"].split()
        gist = " ".join(words[:SUMMARY_SAY_WORDS]) + (" ..." if len(words) > SUMMARY_SAY_WORDS else "")
        name = f"{r['title']} " if r["store"] == OTHERS else ""
        lines.append(f"- {LABEL[r['store']]} {_at(r['created_at'], tz)}, {round(r['duration'] / 60)} min: "
                     f"{name}(id {r['id']}). {gist or 'No summary.'}")
    return "\n".join(lines)


def transcript(call_id, rec_root=None, vc_root=None):
    """What was said on one call, capped; None for an unknown id or anything outside the two folders."""
    cid = str(call_id or "")
    if not re.fullmatch(r"[\w][\w.-]*", cid) or ".." in cid:
        return None
    if cid.startswith("vc_"):
        rec = _voice_call(vc_root or default_vc_root(), cid + ".json")
        if not rec:
            return None
        who = {"user": "Owner", "arturo": "Arturo"}
        body = "\n".join(f"{who[t['role']]}: {t['text']}" for t in rec["_turns"]
                         if t.get("role") in who and t.get("text"))
    else:
        root = rec_root or default_rec_root()
        d = _inside(os.path.join(root, cid), root)
        md = _read(os.path.join(d, "transcript.md"), d) if d else None
        if md is None:
            return None
        body = md.split("\n## Transcript", 1)[-1].strip()
    return body[:TRANSCRIPT_MAX_CHARS] + (" [...cut]" if len(body) > TRANSCRIPT_MAX_CHARS else "")


def load_people(url=None, timeout=2.0):
    """The people table's rows (name, aliases JSON, context with a [people_sync] block); [] when it can't be read."""
    url = url or os.environ.get(PEOPLE_ENV) or "http://127.0.0.1:8888/api/people"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — no table means the check falls back to the stores alone
        return []
    rows = data.get("people") if isinstance(data, dict) else data
    return [p for p in rows or [] if isinstance(p, dict) and p.get("name")]


def _names(person):
    """The row's name and aliases (a list, or the earlier JSON string)."""
    aliases = person.get("aliases")
    if isinstance(aliases, str):
        try:
            aliases = json.loads(aliases or "[]")
        except ValueError:
            aliases = []
    return [str(person["name"])] + [a for a in aliases if isinstance(a, str)] if isinstance(aliases, list) \
        else [str(person["name"])]


def _sync(person):
    """(channels, recording ids, last_contact): the row's columns, else the earlier [people_sync] block keys."""
    if isinstance(person.get("channels"), list) or isinstance(person.get("recording_ids"), list):
        return ([c for c in person.get("channels") or [] if isinstance(c, str)],
                [r for r in person.get("recording_ids") or [] if isinstance(r, str)],
                str(person.get("last_contact") or ""))
    m = re.search(r"\[people_sync\](.*?)\[/people_sync\]", str(person.get("context") or ""), re.S)
    block = m.group(1) if m else ""
    field = lambda k: (re.search(rf"^{k}:\s*(.*)$", block, re.M) or [None, ""])[1].strip()     # noqa: E731
    try:
        recs = [r for r in json.loads(field("recordings") or "[]") if isinstance(r, str)]
    except (ValueError, TypeError):
        recs = []
    return [c.strip() for c in field("channels").split(",") if c.strip()], recs, field("last_contact")


def _describe(person, recs, tz):
    channels, ids, _ = _sync(person)
    parts = []
    chans = [CHANNELS[c] for c in channels if c in CHANNELS]
    if chans:
        parts.append(" and ".join(chans) + " messages")
    known = sorted((recs[i] for i in ids if i in recs), key=lambda r: r["created_at"], reverse=True)
    if known:
        latest = f"'{known[0]['title']}' {_at(known[0]['created_at'], tz)}"
        parts.append(f"recorded call {latest}" if len(known) == 1 else f"recorded calls, latest {latest}")
    return f"{person['name']} ({'; '.join(parts)})" if parts else str(person["name"])


def people_named(name, store=None, rec_root=None, tz=None, now=None, people=None):
    """Everyone a bare first name could mean: every received-message sender the search would match (one per sender and
    channel, number-only senders by the name the intake service gave them), and the recent recordings that mention the
    name but none of those people's full names or aliases."""
    now = now if now is not None else time.time()
    table = load_people() if people is None else people
    all_recs = _all(OTHERS, rec_root or default_rec_root(), None)
    by_id = {r["id"]: r for r in all_recs}
    v = name.lower()
    matched = [p for p in table if any(v in n.lower() for n in _names(p))]
    matched.sort(key=lambda p: _sync(p)[2], reverse=True)               # most recently in touch first
    people, full, covered, covered_recs = [], [], set(), set()
    for p in matched:                                # the people table: one candidate per PERSON, calls included
        people.append(_describe(p, by_id, tz))
        full += _names(p)
        covered |= {n.lower() for n in _names(p)}
        covered_recs |= set(_sync(p)[1])
    try:
        with closing(mr._connect(store)) as conn:
            rows = conn.execute(
                "SELECT sender, source FROM items WHERE (from_me IS NULL OR from_me = 0) AND "
                "lower(coalesce(sender, '')) LIKE ? ESCAPE '\\' GROUP BY sender, source ORDER BY max(ts) DESC",
                (mr._like(name),)).fetchall()
            contacts = mr._contacts(conn)
            named = []
            for key in mr.contact_keys(contacts, name):     # number-only senders the intake service has named
                src = conn.execute(f"SELECT source FROM items i WHERE {mr._key_sql('sender')} = ?"
                                   " ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
                named.append((contacts[key][0], src["source"] if src else "", contacts[key][1]))
    except mr.StoreUnavailable:
        rows, named = [], []
    for r in rows:                                   # senders the table does not know yet
        full.append(r["sender"])
        if r["sender"].lower() not in covered:
            people.append(f"{r['sender']} ({CHANNELS.get(r['source'], r['source'])} messages)")
    for contact, source, aliases in named:
        full += [contact] + aliases
        if not {n.lower() for n in [contact] + aliases} & covered:
            people.append(f"{contact} ({CHANNELS.get(source, source or 'unknown')} messages)")
    spoken = name[:1].upper() + name[1:]
    for rec in all_recs:                             # recent calls no known person accounts for
        if rec["created_at"] < now - PEOPLE_DAYS * 86400:
            break
        if rec["id"] in covered_recs:
            continue
        if _word(name, rec["_text"]) and not any(_word(f, rec["_text"]) for f in full):
            people.append(f"the {spoken} from the recorded call '{rec['title']}' ({_at(rec['created_at'], tz)}; "
                          f"no surname on record)")
    return people
