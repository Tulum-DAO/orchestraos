"""Which voice in a recording is the owner's: scored against a voice profile, SHADOW only.

A speaker embedding model turns up to CAP_S of each speaker's longest turns into a vector; the owner's
profile is the latest PROFILE_MAX vectors from recordings the owner confirmed (edited in Pocket, or a
which-voice answer), never a recorder's name guess. A call's top-scoring voice is assigned only when it
scores THRESHOLD or more AND beats the runner-up by MARGIN; otherwise the decision abstains and still names
the likely voice. In shadow the only write is one log line per (call, content hash): no card, no label.

The model runs in its own venv as a child process (VOICEPRINT_PYTHON, voice_embed.py), through the heavy
wrapper (VOICEPRINT_HEAVY): one job at a time, memory capped. This module needs only the standard library.

    python3 -m postcall.voiceprint enroll            # add newly confirmed recordings to the profile
    python3 -m postcall.voiceprint shadow --limit 4  # score up to 4 unscored calls, newest first
    python3 -m postcall.voiceprint report            # assigned / abstained / agreed / disagreed
"""
import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

THRESHOLD = 0.70        # calibrated on held-out owner-confirmed recordings: 22 right, 0 wrong, 8 asked of 30
MARGIN = 0.15
PROFILE_MAX = 50
CAP_S = 60.0            # speech per speaker fed to the model; one long recorder segment is cut to this
FLOOR_S = 8.0           # a speaker with less speech is never scored
MIN_TURN_S = 1.5
SCORED_STATUSES = ("recorded", "no_card", "failed_final")


# --------------------------------------------------------------------------- pure parts

def decide(scores, threshold=THRESHOLD, margin=MARGIN):
    """The decision for one call's {voice label: score}. A lone scorable voice has its whole score as margin."""
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if not ranked:
        return {"decision": "abstain", "reason": "no_voice", "label": None, "top": None,
                "runner_up_label": None, "runner_up": None, "margin": None}
    (label, top), runner = ranked[0], (ranked[1] if len(ranked) > 1 else (None, 0.0))
    gap = top - runner[1]
    out = {"label": label, "top": top, "runner_up_label": runner[0],
           "runner_up": runner[1] if runner[0] is not None else None, "margin": gap}
    if top < threshold:
        return {"decision": "abstain", "reason": "below_threshold", **out}
    if gap < margin:
        return {"decision": "abstain", "reason": "close_runner_up", **out}
    return {"decision": "assign", "reason": None, **out}


def plan_clips(spans, cap=CAP_S, floor=FLOOR_S):
    """The (start, end) clips to embed: longest turns first, cut so the total never passes `cap`;
    [] when the speaker has less than `floor` seconds in all."""
    if sum(e - s for s, e in spans) < floor:
        return []
    clips, total = [], 0.0
    for s, e in sorted(spans, key=lambda p: p[0] - p[1]):
        e = min(e, s + cap - total)
        if e - s < 0.5:
            break
        clips.append((s, e))
        total += e - s
    return clips


_LINE = re.compile(r"^\[(?:(\d{1,2}):)?(\d{1,3}):(\d{2})\] ([^:\n]+?):", re.M)


def _text_turns(text):
    """[{speaker, start, end}] from Pocket's newer transcript string, one "[MM:SS] LABEL: text" line per
    turn (hours as [H:MM:SS]). A turn ends at the next line's stamp; the last line has no end, so it is
    left out."""
    heads = [(int(h or 0) * 3600 + int(m) * 60 + int(sec), label.strip())
             for h, m, sec, label in _LINE.findall(text if isinstance(text, str) else "")]
    return [{"speaker": label, "start": t, "end": nxt} for (t, label), (nxt, _) in zip(heads, heads[1:])]


def speaker_spans(transcript):
    """{label: [(start, end), ...]} for every turn of MIN_TURN_S or more in a Pocket transcript.json:
    its segment list, or (Pocket's newer shape, no segments) its timestamped transcript string."""
    out = {}
    segs = transcript.get("transcriptSegments") if isinstance(transcript, dict) else None
    if not (isinstance(segs, list) and segs) and isinstance(transcript, dict):
        segs = _text_turns(transcript.get("transcript"))
    for g in segs if isinstance(segs, list) else []:
        if not isinstance(g, dict):
            continue
        try:
            s, e = float(g.get("start") or 0), float(g.get("end") or 0)
        except (TypeError, ValueError):
            continue
        label = g.get("speaker") or "?"
        if isinstance(label, str) and e - s >= MIN_TURN_S:
            out.setdefault(label, []).append((s, e))
    return out


def _unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a, b):
    return sum(x * y for x, y in zip(_unit(a), _unit(b)))


class Profile:
    """The owner's voice: the latest PROFILE_MAX vectors, one per confirmed recording, as a JSON file."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.entries = json.load(f).get("entries") or []
        except (OSError, ValueError):
            self.entries = []

    def refs(self):
        return {e["ref"] for e in self.entries}

    def add(self, ref, at, vec):
        if ref in self.refs():
            return
        self.entries.append({"ref": ref, "at": at or "", "vec": list(vec)})
        self.entries = sorted(self.entries, key=lambda e: e["at"], reverse=True)[:PROFILE_MAX]

    def centroid(self):
        if not self.entries:
            return None
        dim = len(self.entries[0]["vec"])
        return _unit([sum(e["vec"][i] for e in self.entries) / len(self.entries) for i in range(dim)])

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"entries": self.entries}, f)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- recordings + ledger

def _index(pocket_root):
    """{recording id: (folder, meta)} for every recording folder with audio."""
    out = {}
    try:
        names = os.listdir(pocket_root)
    except OSError:
        return out
    for name in names:
        d = os.path.join(pocket_root, name)
        try:
            with open(os.path.join(d, "meta.json")) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        rid = meta.get("recording_id") if isinstance(meta, dict) else None
        if isinstance(rid, str) and rid and os.path.exists(os.path.join(d, "audio.m4a")):
            out[rid] = (d, meta)
    return out


def _spans(folder):
    try:
        with open(os.path.join(folder, "transcript.json")) as f:
            return speaker_spans(json.load(f))
    except (OSError, ValueError):
        return {}


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _applied_answers(ledger_path):
    """{call id: [labels]} from which-voice answers the owner gave that were applied."""
    out = {}
    try:
        with _ro(ledger_path) as c:
            rows = c.execute("SELECT call_id, labels_json FROM voice_requests WHERE state='applied'").fetchall()
    except sqlite3.Error:
        return out
    for cid, labels in rows:
        try:
            decoded = json.loads(labels or "[]")
        except ValueError:
            continue
        got = [str(x) for x in decoded if x] if isinstance(decoded, list) else []
        if got:
            out[cid] = got
    return out


def _owner_label(spans):
    from .extract import _shaw_names, norm_name
    names = _shaw_names()
    return next((label for label in spans if norm_name(label) in names), None) if names else None


def confirmed(pocket_root, ledger_path):
    """Recordings whose owner voice the owner confirmed: [{"ref", "label", "at", "folder"}]."""
    idx, answers, out = _index(pocket_root), _applied_answers(ledger_path), []
    for rid, (folder, meta) in idx.items():
        try:
            label = None
            if f"pocket:{rid}" in answers:
                label = answers[f"pocket:{rid}"][0]
            elif meta.get("owner_edited_at"):
                label = _owner_label(_spans(folder))
            if label and label in _spans(folder):
                out.append({"ref": os.path.basename(folder), "label": label,
                            "at": str(meta.get("created_at") or ""), "folder": folder})
        except Exception as err:          # one odd recording never stops the rest
            print(f"confirmed: {os.path.basename(folder)}: {err}", file=sys.stderr)
    return sorted(out, key=lambda c: c["at"])


# --------------------------------------------------------------------------- the embedder (child process)

def _state():
    from .effects import state_dir
    return os.path.join(state_dir(), "voiceprint")


def embed_via_child(folder, clips):
    """{label: vector or None} from voice_embed.py in the voiceprint venv, through the heavy wrapper."""
    py = os.environ.get("VOICEPRINT_PYTHON") or os.path.expanduser("~/.orchestra/venvs/voice-id/bin/python")
    heavy = os.environ.get("VOICEPRINT_HEAVY") or os.path.expanduser("~/.orchestra/scripts/heavy")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_embed.py")
    with tempfile.TemporaryDirectory() as tmp:
        req, out = os.path.join(tmp, "req.json"), os.path.join(tmp, "out.json")
        with open(req, "w") as f:
            json.dump({"audio": os.path.join(folder, "audio.m4a"), "clips": clips,
                       "model_dir": os.path.join(_state(), "model")}, f)
        r = subprocess.run([heavy, py, script, req, out], capture_output=True, text=True, timeout=1800,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not os.path.exists(out):
            raise RuntimeError(f"voice_embed rc={r.returncode}: {(r.stderr or r.stdout or '')[-300:]}")
        with open(out) as f:
            return json.load(f)


def _clips(spans, labels=None):
    return {label: c for label, sp in spans.items() if (labels is None or label in labels)
            and (c := plan_clips(sp))}


# --------------------------------------------------------------------------- commands

def enroll(pocket_root, ledger_path, *, embed=embed_via_child, profile_path=None):
    """Add each confirmed recording not yet in the profile. Returns how many were added."""
    prof = Profile(profile_path or os.path.join(_state(), "profile.json"))
    added = 0
    for c in confirmed(pocket_root, ledger_path):
        if c["ref"] in prof.refs():
            continue
        clips = _clips(_spans(c["folder"]), {c["label"]})
        if not clips:
            continue
        try:
            vec = embed(c["folder"], clips).get(c["label"])
        except Exception as err:          # one bad recording never stops enrolment
            print(f"enroll: {c['ref']}: {err}", file=sys.stderr)
            continue
        if vec:
            prof.add(c["ref"], c["at"], vec)
            added += 1
    if added:
        prof.save()
    return added


def _logged(log_path):
    try:
        with open(log_path) as f:
            return {(r["call_id"], r["content_hash"]) for r in map(json.loads, f) if r.get("call_id")}
    except (OSError, ValueError):
        return set()


def shadow(pocket_root, ledger_path, *, embed=embed_via_child, profile_path=None, log_path=None, limit=None,
           threshold=THRESHOLD, margin=MARGIN, now=None):
    """Score up to `limit` processed calls not yet logged for their content hash, newest first, and log
    each decision. Recordings in the profile are not scored. Returns how many were logged."""
    prof = Profile(profile_path or os.path.join(_state(), "profile.json"))
    centre = prof.centroid()
    if centre is None:
        return 0
    log_path = log_path or os.path.join(_state(), "shadow.jsonl")
    done, idx = _logged(log_path), _index(pocket_root)
    marks = ",".join("?" * len(SCORED_STATUSES))
    with _ro(ledger_path) as c:
        calls = c.execute(f"SELECT call_id, content_hash FROM calls WHERE status IN ({marks})"
                          " ORDER BY created_at DESC", SCORED_STATUSES).fetchall()
    logged = 0
    for cid, chash in calls:
        if limit is not None and logged >= limit:
            break
        if not isinstance(cid, str):
            continue
        hit = idx.get(cid.split(":", 1)[1]) if cid.startswith("pocket:") else None
        if (cid, chash) in done or hit is None or os.path.basename(hit[0]) in prof.refs():
            continue
        row = {"call_id": cid, "content_hash": chash, "at": now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "threshold": threshold, "margin_min": margin, "profile_size": len(prof.entries)}
        try:
            clips = _clips(_spans(hit[0]))
            vecs = embed(hit[0], clips) if clips else {}
            raw = {label: cosine(v, centre) for label, v in vecs.items() if v}
            raw = {label: x for label, x in raw.items() if math.isfinite(x)}
            row.update(decide(raw, threshold, margin))          # decided on unrounded scores; rounded to log
            row.update(scores={label: round(x, 4) for label, x in raw.items()},
                       **{k: round(row[k], 4) for k in ("top", "runner_up", "margin") if row.get(k) is not None})
        except Exception as err:          # logged once for this content hash: no retry loop, the rest still score
            row.update(decision="error", error=str(err)[-300:])
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        with open(log_path, "a") as f:
            f.write(json.dumps(row) + "\n")
        logged += 1
    return logged


def report(pocket_root, ledger_path, *, log_path=None):
    """Counts over the shadow log (latest row per call), against what the owner confirmed for that call."""
    rows = {}
    try:
        with open(log_path or os.path.join(_state(), "shadow.jsonl")) as f:
            for r in map(json.loads, f):
                rows[r["call_id"]] = r
    except (OSError, ValueError):
        pass
    answers, idx = _applied_answers(ledger_path), _index(pocket_root)
    errors = {cid for cid, r in rows.items() if r.get("decision") == "error"}
    out = {"scored": len(rows) - len(errors), "errors": len(errors), "assigned": 0, "abstained": 0,
           "owner_confirmed": 0, "agreed": 0, "disagreed": 0, "disagreements": []}
    for cid, r in sorted(rows.items()):
        if cid in errors:
            continue
        out["assigned" if r["decision"] == "assign" else "abstained"] += 1
        owner = answers.get(cid)
        if owner is None:
            hit = idx.get(cid.split(":", 1)[1]) if cid.startswith("pocket:") else None
            if hit and hit[1].get("owner_edited_at") and (lbl := _owner_label(_spans(hit[0]))):
                owner = [lbl]
        if owner is None:
            continue
        out["owner_confirmed"] += 1
        if r["decision"] != "assign":
            continue
        if r["label"] in owner:
            out["agreed"] += 1
        else:
            out["disagreed"] += 1
            out["disagreements"].append({"call_id": cid, "assigned": r["label"], "owner": owner})
    return out


def main(argv=None):
    from .effects import ledger_path, mode
    from .sweep import pocket_root
    p = argparse.ArgumentParser(prog="python3 -m postcall.voiceprint", description=__doc__.split("\n")[0])
    p.add_argument("command", choices=("enroll", "shadow", "report"))
    p.add_argument("--limit", type=int, default=4)
    a = p.parse_args(argv)
    led, root = ledger_path("live" if mode() == "live" else "shadow"), pocket_root()
    if a.command == "enroll":
        print(json.dumps({"enrolled": enroll(root, led)}))
    elif a.command == "shadow":
        print(json.dumps({"logged": shadow(root, led, limit=a.limit)}))
    else:
        print(json.dumps(report(root, led), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
