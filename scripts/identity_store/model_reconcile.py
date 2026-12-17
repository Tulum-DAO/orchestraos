"""generations.model truth reconcile — Identity Layer v1 (gm msg_07fbad31 + addendum
msg_df23bfaa). The migrate 'unknown' class: 213 generations carry model NULL/''/'unknown'
(the collect.py ctx% 1.43 root cause — an unknown model made the jsonl ctx fallback poison).

For each canonical row with a NON-retired generation and model in (NULL,'','unknown'),
resolve the model BY EFFECT, in PRECEDENCE (never guess):
  (a) the live sid transcript ``~/.claude/projects/<dir>/<sid>.jsonl`` newest type=assistant
      entry's ``model`` field;
  (b) the pane pid-tree cmdline ``--model X`` if present;
  (c) codex rollout session_meta model / gemini declared model (runtime meta);
  (d) else leave 'unknown' + LOUD reason=model:unresolvable.

SERVICE rows are set to the explicit constant 'n/a' (enum-style), NOT unknown, so the guard
excludes them by value. PROVISIONAL rows are LEFT to the bg lane. Writes go through the
sanctioned ``identity_writer.update_session(fields={'model':X})`` (the ADDENDUM added 'model'
to the mutable set + a write-time assert), then project_now. Dry-run by default; ``--apply``.
"""
import argparse
import json
import os
import re
import subprocess

from scripts.identity_store import identity_writer, orchestra_db

import sys
# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402


UNKNOWN = (None, "", "unknown")
_LLM = ("claude", "codex", "gemini")


def _db_path(od):
    return os.path.join(od, "state", "orchestra-registry.db")


def _model_from_transcript(sid):
    if not sid:
        return None
    try:
        from scripts import sid_invariants as SI
        path = SI.find_transcript(sid)
    except Exception:
        path = None
    if not path or not os.path.exists(str(path)):
        return None
    model = None
    try:
        with open(str(path)) as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") == "assistant":
                    m = (o.get("message", {}) or {}).get("model") or o.get("model")
                    if m:
                        model = m
    except OSError:
        return None
    return model


def _model_from_cmdline(tmux):
    """(b) pane pid-tree cmdline --model X."""
    if not tmux:
        return None
    r = subprocess.run(["tmux", "list-panes", "-t", tmux, "-F", "#{pane_pid}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    pids = r.stdout.split()
    seen = set()
    while pids:
        pp = pids.pop().strip()
        if not pp or pp in seen:
            continue
        seen.add(pp)
        try:
            with open(f"/proc/{pp}/cmdline", "rb") as fh:
                args = fh.read().decode(errors="replace").split("\x00")
        except OSError:
            args = []
        for i, a in enumerate(args):
            if a == "--model" and i + 1 < len(args) and args[i + 1]:
                return args[i + 1]
            if a.startswith("--model="):
                return a.split("=", 1)[1]
        kids = subprocess.run(["pgrep", "-P", pp], capture_output=True, text=True)
        pids += kids.stdout.split()
    return None


def resolve_model(row):
    """Precedence (a)->(d). Returns (model_or_None, reason)."""
    m = _model_from_transcript(row["session_id"])
    if m:
        return m, "transcript"
    m = _model_from_cmdline(row["tmux"])
    if m:
        return m, "cmdline"
    # (c) runtime meta: codex/gemini declared model on the generation row's note/doc.
    if row.get("declared_model"):
        return row["declared_model"], "runtime-meta"
    return None, "model:unresolvable"


# A person's own `/model` in the pane leaves only the CLI's line in the transcript (a gateway switch is stored by the
# gateway; its Set line is not newer than its own 'last' record, so it is never re-adopted here). Taken as the seat's stored model once the seat ANSWERED on it (gm msg_0900e7c2, 12-17: a switch
# that is not stored is lost at the next rotation). The CLI's own words, ANSI bold included:
#   <local-command-stdout>Set model to \x1b[1mclaude-opus-4-8[1m]\x1b[22m</local-command-stdout>
#   <local-command-stdout>Set model to Opus 5.5 (1M context)</local-command-stdout>
_SET_LINE = re.compile(r"<local-command-stdout>\s*Set model to\s+(.+?)\s*</local-command-stdout>", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MODEL_ID = re.compile(r"claude-[a-z]+-\d[a-z0-9-]*(?:\[1m\])?")
TRANSCRIPT_TAIL_BYTES = 1024 * 1024        # every online seat, every 15 min: the newest switch only


def _base(model):
    return re.sub(r"\[[^\]]*\]$", "", model or "")


def _set_model_id(display, answered):
    """The id a "Set model to <display>" line names: the id itself when the CLI printed one, else the model the
    seat answered on when the display names it (family + version), with [1m] when the display says 1M."""
    d = _ANSI.sub("", display).strip().strip("`").split(" and saved")[0].split(" for this session")[0].strip()
    m = _MODEL_ID.fullmatch(d)
    if m:
        return m.group(0)
    answered = re.sub(r"-\d{8}$", "", answered or "")
    a = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?", answered)
    if not a:
        return None
    ver = a.group(2) + (f".{a.group(3)}" if a.group(3) else "")
    low = d.lower()
    if a.group(1) in low and re.search(rf"(?<![\d.]){re.escape(ver)}(?![\d]|\.\d)", low):
        return answered + ("[1m]" if "1m" in low else "")
    return None


def explicit_switch(path, tail_bytes=TRANSCRIPT_TAIL_BYTES):
    """(model id, line timestamp) of the NEWEST `/model` switch in this transcript, once an assistant answered on
    it after the line; None when there is none, it is not answered yet, or the answer is on another model."""
    try:
        with open(str(path), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - tail_bytes))
            lines = f.read().splitlines()
    except OSError:
        return None
    answered = None
    for raw in reversed(lines):
        if b"Set model to" not in raw and b'"assistant"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if o.get("type") == "assistant":
            m = (o.get("message") or {}).get("model")
            if answered is None and isinstance(m, str) and m and not m.startswith("<"):
                answered = re.sub(r"-\d{8}$", "", m)
            continue
        msg = o.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        text = content if isinstance(content, str) else " ".join(
            c.get("text", "") for c in (content or []) if isinstance(c, dict))
        hit = _SET_LINE.findall(text or "")
        if not hit:
            continue
        if answered is None:
            return None                      # switched, not answered on yet: the next pass decides
        mid = _set_model_id(hit[-1], answered)
        return (mid, o.get("timestamp")) if mid and _base(mid) == _base(answered) else None
    return None


def _transcript_path(sid):
    """The NEWEST file for this sid (a sid can sit in two project dirs; find_transcript takes the first by name)."""
    import glob
    root = os.environ.get("SID_PROJECTS") or os.path.join(
        os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
    hits = glob.glob(os.path.join(root, "*", f"{sid}.jsonl"))
    if hits:
        return max(hits, key=lambda h: os.path.getmtime(h))
    try:
        from scripts import sid_invariants as SI
        return SI.find_transcript(sid)
    except Exception:
        return None


def _switch_in_transcript(sid):
    if not sid:
        return None
    path = _transcript_path(sid)
    return explicit_switch(path) if path and os.path.exists(str(path)) else None


def _gateway_switch_at(orchestra_dir, tmux):
    """When the gateway last SWITCHED this session (agent-model-pending.json 'last', the same file the gateway
    writes): a Set line older than that is not the seat's current pick (a stored sid lagging its pane)."""
    p = os.environ.get("AGENT_MODEL_PENDING_FILE") or os.path.join(orchestra_dir, "state", "agent-model-pending.json")
    try:
        with open(p) as fh:
            last = (json.load(fh).get("last") or {}).get(tmux) or {}
    except (OSError, ValueError, AttributeError):
        return None
    return last.get("at") if last.get("outcome") == "switched" else None


def _ts(iso):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _pending_sessions(orchestra_dir):
    """Sessions with a switch still waiting in agent-model-pending.json: their transcript is behind the pick."""
    p = os.environ.get("AGENT_MODEL_PENDING_FILE") or os.path.join(orchestra_dir, "state", "agent-model-pending.json")
    try:
        with open(p) as fh:
            return set((json.load(fh).get("pending") or {}).keys())
    except (OSError, ValueError, AttributeError):
        return set()


def _is_green_alias(row, roots):
    """A green's '<root>-g<N>' pseudo-lineage (generation 1, base a lineage too). Never adopted from: its pane may
    still be on the old model while the blue's pick waits for it, and its write reaches the real slot the promote
    takes (shims.model_peers), which would bring the old model back (grok-gm review on #946). A green's own switch
    goes through the gateway, which stores it."""
    m = re.match(r"^(?P<base>.+)-g\d+$", row["root"])
    return bool(m) and row.get("generation") == 1 and m["base"] in roots


def adopt(stored, switch, gateway_at):
    """The id to store from a transcript switch, or None. The full id counts ([1m] or not), but a 1M seat is
    never moved to the 200k variant of the same model (not offered to seats: agent_model.NOT_FOR_SEATS)."""
    if not switch:
        return None
    mid, at = switch
    if mid == stored:
        return None
    if _base(mid) == _base(stored) and (stored or "").endswith("[1m]") and not mid.endswith("[1m]"):
        return None
    g, t = _ts(gateway_at), _ts(at)
    if g is not None and (t is None or t <= g):
        return None
    return mid


def reconcile(orchestra_dir, *, apply=False):
    conn = orchestra_db.get_connection(_db_path(orchestra_dir))
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT c.root AS root, c.tmux_session AS tmux, c.status AS status, "
            "l.runtime AS runtime, g.session_id AS session_id, g.model AS model, "
            "g.note AS declared_model, g.promoted_at AS promoted_at, g.generation AS generation "
            "FROM canonical c JOIN generations g ON g.id=c.generation_id "
            "LEFT JOIN lineages l ON l.root=c.root "
            "WHERE g.retired_at IS NULL")]
        roots = {r["root"] for r in rows}
    finally:
        conn.close()
    pending = _pending_sessions(orchestra_dir)

    resolved, unresolved, services, skipped, switched = [], [], [], [], []
    for r in rows:
        if r["model"] not in UNKNOWN:
            if (r["runtime"] == "claude" and r["status"] == "online" and not _is_green_alias(r, roots)
                    and (r["tmux"] or r["root"]) not in pending):
                m = adopt(r["model"], _switch_in_transcript(r["session_id"]),
                          _gateway_switch_at(orchestra_dir, r["tmux"] or r["root"]))
                if m:
                    switched.append({"root": r["root"], "runtime": "claude", "model": m, "from": r["model"],
                                     "reason": "set-model-in-transcript"})
            continue
        rt = r["runtime"]
        if rt == "service":
            services.append(r["root"])
            continue
        if r["status"] == "provisional":
            skipped.append(r["root"])       # LEAVE provisional to the bg lane
            continue
        if rt not in _LLM:
            skipped.append(r["root"])
            continue
        model, reason = resolve_model(r)
        if model:
            resolved.append({"root": r["root"], "runtime": rt, "model": model,
                             "reason": reason})
        else:
            unresolved.append({"root": r["root"], "runtime": rt,
                               "reason": reason})

    if apply:
        for item in resolved:
            identity_writer.update_session(orchestra_dir, item["root"],
                                           {"model": item["model"]})
        for root in services:
            identity_writer.update_session(orchestra_dir, root, {"model": "n/a"})
        for item in switched:
            identity_writer.update_session(orchestra_dir, item["root"], {"model": item["model"]})
        if resolved or services or switched:
            identity_writer.project_now(orchestra_dir)

    return {"applied": bool(apply), "scanned": len(rows),
            "resolved": resolved, "unresolved": unresolved,
            "services": services, "skipped_provisional_or_nonllm": skipped, "switched": switched}


def main(argv=None):
    ap = argparse.ArgumentParser(description="generations.model truth reconcile (dry-run default)")
    ap.add_argument("--dir", default=os.environ.get(
        "ORCHESTRA_DIR", str(_data_dir())))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    rep = reconcile(a.dir, apply=a.apply)
    by_rt = {}
    for it in rep["resolved"]:
        by_rt.setdefault(it["runtime"], {}).setdefault(it["reason"], 0)
        by_rt[it["runtime"]][it["reason"]] += 1
    print(json.dumps({
        "applied": rep["applied"], "scanned": rep["scanned"],
        "resolved_count": len(rep["resolved"]), "resolved_by_runtime_reason": by_rt,
        "unresolved_count": len(rep["unresolved"]),
        "unresolved": rep["unresolved"][:20],
        "services_set_na": len(rep["services"]),
        "switched": rep["switched"],
        "skipped_provisional_or_nonllm": len(rep["skipped_provisional_or_nonllm"]),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
