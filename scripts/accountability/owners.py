"""Who already owns this work? Checked before any source cards an offer (gm GO msg_593df4c8).

Shaw 2026-12-01: "shouldn't you already be aware of the efforts being done by pm-intentmagic?"
A call card offered a trial-launch checklist while a pm-intentmagic seat already owned the trial
launch. Two places know who owns work:
  1. the register: another row for the same person and the same thing, already offered/handed/
     delivered, names its owning agent;
  2. the fleet: every LIVE seat's prompt opens with a one-line title naming its lane
     ("# intentmagic-self-serve-trial: free-trial onboarding (signup -> builder -> ...)").
     A T2 seat's work belongs to its PM (registry reports_to), who receives obligations.
A seat match needs two shared content words, one of them rare across the fleet's titles, so one
common word ("trial run of the stove") never claims an obligation.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from accountability import ledger

PROMPTS_DIR = "~/.orchestra/prompts"
REGISTRY_JSON = "~/.orchestra/registry.json"
RARE_DF = 3            # a word in at most this many seat titles is distinctive
MIN_HITS = 2
# Words too common in fleet titles or obligations to say anything about ownership.
_GENERIC = {"build", "page", "user", "users", "setting", "account", "test", "plan", "review",
            "answer", "deliver", "create", "intent", "audience", "owner", "personal", "business",
            "whether", "decide", "take", "look", "make", "with", "from", "into", "next", "days",
            "public", "app", "site", "tool", "fix", "issue", "flow", "data", "list", "new", "open",
            "run", "task", "work", "seat", "agent", "dev", "lead", "call", "email", "text", "turn"}
_SHORT_OK = {"api", "qa", "sms", "seo", "mcp", "ios", "gtm", "crm"}
_OWNED_STATUSES = ("offered", "handed", "delivered", "reply_offered")
_cache: Dict[str, Any] = {}


def reset_cache() -> None:
    _cache.clear()


def _paths() -> tuple:
    return (os.path.expanduser(os.environ.get("ORCHESTRA_PROMPTS_DIR", PROMPTS_DIR)),
            os.path.expanduser(os.environ.get("ORCHESTRA_REGISTRY_JSON", REGISTRY_JSON)))


def _seat_titles() -> List[Dict[str, Any]]:
    """[{seat, owner, tokens}] for every online seat with a prompt title. Cached per process."""
    if "titles" in _cache:
        return _cache["titles"]
    prompts, reg_path = _paths()
    try:
        with open(reg_path) as f:
            reg = json.load(f)
    except (OSError, ValueError):
        reg = {}
    agents = reg.get("agents", reg) if isinstance(reg, dict) else {}
    out = []
    for name, a in agents.items():
        if not isinstance(a, dict) or a.get("status") != "online":
            continue
        try:
            with open(os.path.join(prompts, f"{name}.md")) as f:
                first = f.readline().strip()
        except OSError:
            continue
        title = first.lstrip("# ").split(":", 1)[-1]
        parent = a.get("reports_to") or ""
        owner = parent if a.get("tier") == "T2" and parent and parent != "gm" else name
        out.append({"seat": name, "owner": owner, "tokens": _content(ledger._tokens(title))})
    df: Dict[str, int] = {}
    for s in out:
        for t in s["tokens"]:
            df[t] = df.get(t, 0) + 1
    _cache["df"] = df
    _cache["titles"] = out
    return out


def _content(tokens: set) -> set:
    owner = {w.lower() for n in (os.environ.get("OWNER_NAMES") or "").split(",") for w in n.split()}
    return {t for t in tokens if (len(t) >= 4 or t in _SHORT_OK) and t not in _GENERIC and t not in owner}


def _hits(what_tokens: set, title_tokens: set) -> List[str]:
    return sorted(x for x in what_tokens if any(ledger._tok_eq(x, y) for y in title_tokens))


def owner_of(what: str, person: str, *, exclude: Optional[str] = None,
             path: Optional[str] = None) -> Optional[Dict[str, str]]:
    """{"seat": owner to hand it to, "evidence": why} or None when nobody owns it yet."""
    con = ledger.connect(path)
    try:
        pk = ledger.person_key(person)
        marks = ",".join("?" * len(_OWNED_STATUSES))
        for r in con.execute(f"SELECT id, what, owning_agent, status FROM obligations"
                             f" WHERE status IN ({marks}) AND person_key=? AND owning_agent IS NOT NULL",
                             (*_OWNED_STATUSES, pk)):
            if r["id"] != exclude and ledger.similarity(what, r["what"]) >= ledger.MATCH_RATIO:
                return {"seat": r["owning_agent"],
                        "evidence": f"register {r['id']} ({r['status']}): {r['what']}"}
    finally:
        con.close()
    want = _content(ledger._tokens(what))
    titles = _seat_titles()
    df = _cache.get("df", {})
    best = None
    for s in titles:
        h = _hits(want, s["tokens"])
        rare = [x for x in h if min((df.get(y, 0) for y in s["tokens"] if ledger._tok_eq(x, y)),
                                    default=99) <= RARE_DF]
        if len(h) >= MIN_HITS and rare and (best is None or len(h) > len(best[1])):
            best = (s, h)
    if best is None:
        return None
    s, h = best
    return {"seat": s["owner"], "evidence": f"{s['seat']} (live seat; shared: {', '.join(h)})"}


def route(row: Dict[str, Any], path: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Before carding `row`: if someone already owns the work, hand the row to them (no card)
    and return the hit; else None and the caller cards it as usual."""
    hit = owner_of(row["what"], row.get("person") or "", exclude=row["id"], path=path)
    if hit:
        ledger._set(row["id"], path, status="handed", owning_agent=hit["seat"])
    return hit
