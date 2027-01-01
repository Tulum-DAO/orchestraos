"""One offer per real deliverable (gm msg_9041d3bd, 2026-12-31: four cards for one job, none of which named
the job itself).

Before any offer card is filed, the rows waiting for one go through ONE headless `claude -p` pass with
the promises of the last 7 days as context. The pass decides, per waiting row:
  - it restates a recent promise (same person, same piece of work, e.g. a later call repeating an
    earlier one): attach it to that row, no new card;
  - it is part of the same deliverable as other waiting rows for the same person (pull the list,
    filter it, rank it, write the note = one job): one group, one card;
  - only Shaw can do it (pay someone, a call, a meeting, a decision): no offer at all.
Each group carries the deliverable in Shaw's own terms, end to end, and whether it is IntentMagic data
work (which names pm-intentmagic as the owner). The pipeline turns groups into cards
(pipeline._group_offers); this module only builds the prompt, runs the CLI and validates the JSON.

The model's output is never trusted: ids it invents are dropped, a waiting row it forgets becomes its
own group with its old offer, an attach to a different person is refused, and a group that mixes
people is split back into single rows. Two names are one person only when the person key matches or
one client contact lists both (name + aliases); a shared first name is never enough. A failed run returns None and the caller files nothing this
sweep (it retries on the next one); it never falls back to one card per row.

On by POSTCALL_OFFER_GROUPS=1. The subprocess is injected (`runner`) so tests never reach the CLI."""
import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from postcall import effects, extractor, seats

PROMPT_VERSION = "grp-v1"
WINDOW_S = 7 * 86400
DELIVERABLE_CHARS = 160
_PREFIX = ["nice", "-n", "19", "taskset", "-c", "6,7"]


def enabled() -> bool:
    return (os.environ.get("POSTCALL_OFFER_GROUPS") or "").strip() == "1"


@dataclass
class Group:
    new: List[str]                       # waiting row ids this group covers, lead first
    attach_to: Optional[str] = None      # a recent row that already IS this work
    deliverable: Optional[str] = None    # None = keep the row's own offer (the model forgot the row)
    ready_by: str = ""
    intentmagic_data: bool = False
    agent_can_do: bool = True
    notes: List[str] = field(default_factory=list)


PROMPT = f"""[prompt {PROMPT_VERSION}] You turn Shaw's promises from his calls into the REAL pieces of \
work he owes people, so he gets ONE offer per piece of work instead of one per sub-step.

You get NEW promises (each needs an offer) and RECENT promises (already offered or handed in the last \
7 days). For EVERY new promise decide exactly one of:
1. It is the same piece of work as a RECENT promise to the same person (restated on a later call, or a \
sub-step of it): set attach_to to that recent id.
2. Otherwise group it with the other NEW promises to the same person that are parts of the same \
deliverable. Pulling a list, filtering it, ranking the top people, giving it for free as a trial and \
writing a note about it are ONE deliverable. Different deliverables for the same person stay separate \
groups. Never group two different people; names that differ only in spelling are the same person.

For each group write:
- deliverable: what Shaw promised, end to end, in his own terms, starting with a verb and naming the \
person: what it is, what it contains, and for what. At most {DELIVERABLE_CHARS} characters. Never a \
sub-step and never an internal artefact ("draft an internal note", "write a checklist"). Example: \
"Build Dana's trial lead pack: catering and event buyers, owners and founders, ranked top \
prospects".
- ready_by: when it is due, as a short phrase from what was said ("before your next call with Dana", \
"tomorrow morning"), or "".
- intentmagic_data: true when the work is building audiences, intent data, lead or prospect lists, or \
other IntentMagic product or data work.
- agent_can_do: false when only Shaw can do it: paying someone, a call, a meeting, scheduling, a \
decision, something he does in person or with his own hands on a live system. true when an agent can \
do the whole job, short of sending anything as Shaw.
Never invent promises. Every NEW id appears in exactly one group. An attach_to group lists only the \
new ids that restate that one recent promise.

Return ONLY minified JSON, no prose and no code fences:
{{"groups":[{{"new":["<new id>"],"attach_to":"<recent id or empty>","deliverable":"...","ready_by":"...",\
"intentmagic_data":false,"agent_can_do":true}}]}}
"""


def _line(row: Dict, ev: List[Dict]) -> Dict:
    first = ev[0] if ev else {}
    return {"id": row["id"], "person": row.get("person") or "", "promise": row.get("what") or "",
            "offer_now": row.get("offer") or "", "status": row.get("status"),
            "due": row.get("by_when") or "", "call": first.get("label") or "",
            "said": (first.get("excerpt") or "")[:400]}


def build_prompt(new_rows, recent_rows, evidence) -> str:
    """`evidence` maps row id -> its evidence list (the first sighting gives the quote and the call)."""
    doc = {"new": [_line(r, evidence.get(r["id"], [])) for r in new_rows],
           "recent": [_line(r, evidence.get(r["id"], [])) for r in recent_rows]}
    return PROMPT + "\nPROMISES:\n" + json.dumps(doc, ensure_ascii=False, indent=1) + "\n"


def _alias_sets():
    """Every client contact's names (name + aliases), normalized: the only proof that two spellings
    are one person. A shared first name is never enough (two different Alexes)."""
    import glob
    out = []
    for path in sorted(glob.glob(os.path.join(seats.clients_dir(), "*", "client.json"))):
        client = seats._load(path)
        if isinstance(client, dict):
            out.extend(n for n in seats._contacts(client) if len(n) > 1)
    return out


def _same_person(a: Dict, b: Dict, aliases=None) -> bool:
    """Same person key, or both names listed for one client contact."""
    if (a.get("person_key") or "") and a.get("person_key") == b.get("person_key"):
        return True
    na, nb = seats._norm(a.get("person")), seats._norm(b.get("person"))
    return bool(na and nb) and any(na in names and nb in names for names in (aliases or ()))


def validate(parsed, new_rows, recent_rows) -> List[Group]:
    """The model's groups, checked: every waiting row exactly once, nothing invented, one person per group."""
    new = {r["id"]: r for r in new_rows}
    recent = {r["id"]: r for r in recent_rows}
    aliases = _alias_sets()
    seen, out = set(), []
    groups = parsed.get("groups") if isinstance(parsed, dict) else None
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("new"), list):
            continue
        ids = [i for i in dict.fromkeys(x for x in g["new"] if isinstance(x, str)) if i in new and i not in seen]
        if not ids:
            continue
        text = lambda v: " ".join(v.split()) if isinstance(v, str) else ""   # noqa: E731
        deliverable = text(g.get("deliverable"))[:DELIVERABLE_CHARS].strip() or None
        grp = Group(new=ids, deliverable=deliverable, ready_by=text(g.get("ready_by")),
                    intentmagic_data=g.get("intentmagic_data") is True, agent_can_do=g.get("agent_can_do") is not False)
        att = g.get("attach_to") if isinstance(g.get("attach_to"), str) else None
        if att:
            if att in recent and all(_same_person(new[i], recent[att], aliases) for i in ids):
                grp.attach_to = att
            else:
                grp.notes.append(f"attach_to {att} refused (unknown or another person)")
        if not all(_same_person(new[ids[0]], new[i], aliases) for i in ids):
            for i in ids:                        # two people in one group: back to single rows
                out.append(Group(new=[i], notes=["split: group mixed people"]))
                seen.add(i)
            continue
        if deliverable is None and grp.attach_to is None and grp.agent_can_do:
            for i in ids:                        # no deliverable to offer: each row keeps its own offer
                out.append(Group(new=[i], notes=["no deliverable given"]))
                seen.add(i)
            continue
        seen.update(ids)
        out.append(grp)
    for i in new:                                # a row the model forgot is never dropped
        if i not in seen:
            out.append(Group(new=[i], notes=["missing from the model's groups"]))
    return out


def run(new_rows, recent_rows, evidence, *, runner=None, claude_bin=None, model=None,
        timeout=180) -> Optional[List[Group]]:
    """Group the waiting rows. None when the CLI or its output failed (the caller retries next sweep)."""
    if not new_rows:
        return []
    runner = runner or effects._run          # a CLI child keeps the sweep's lock (effects._run)
    argv = _PREFIX + [claude_bin or os.environ.get("POSTCALL_CLAUDE_BIN", "claude"), "-p"]
    model = model or os.environ.get("POSTCALL_EXTRACT_MODEL")
    if model:
        argv += ["--model", model]
    try:
        # Promises and quotes go on stdin, never in argv (world-readable; see extractor.run).
        proc = runner(argv, capture_output=True, text=True, timeout=timeout,
                      input=build_prompt(new_rows, recent_rows, evidence))
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    parsed = extractor.parse_output(proc.stdout)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("groups"), list):
        return None
    try:
        return validate(parsed, new_rows, recent_rows)
    except (TypeError, ValueError, AttributeError, KeyError):
        return None                          # output we cannot read is a failed pass, never a crash
