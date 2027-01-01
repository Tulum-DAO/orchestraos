"""One offer per real deliverable (gm msg_9041d3bd, 2026-12-31: four cards for one job, none of which named
the job itself).

Before any offer card is filed, the rows waiting for one go through ONE headless `claude -p` pass with
the promises of the last 7 days as context (both directions, every source, including another source's
rows still waiting for their own offer). The pass decides, per waiting row:
  - it restates a recent promise (same person, same piece of work, e.g. a later call repeating an
    earlier one, or a message that asked for it): attach it to that row, no new card (a row another
    source has not carded yet is merged into it, and that source files the one card);
  - it is part of the same deliverable as other waiting rows for the same person (pull the list,
    filter it, rank it, write the note = one job): one group, one card;
  - only Shaw can do it (pay someone, a call, a meeting, a decision): no offer at all.
Each group also says whether the job is prep: internal, reversible, reaching nobody outside (research, a
data pull, a draft for Shaw). With POSTCALL_PREP_DEFAULT=1 a prep job gets no card: the pipeline hands it to
its owner at once (pipeline._hand_prep) and the person's brief shows it in progress (gm msg_d77a7cc1).
Each group carries the deliverable in Shaw's own terms, end to end, and whether it is IntentMagic data
work (which names pm-intentmagic as the owner). The pipeline turns groups into cards
(pipeline._group_offers); this module only builds the prompt, runs the CLI and validates the JSON.

The model's output is never trusted: ids it invents are ignored and an attach to a different person is
refused; a malformed group, a forgotten row, a group that mixes people or an offer with no deliverable
fails the whole pass. Two names are one person only when the person key matches or
one client contact lists both (name + aliases); a shared first name is never enough. A failed run returns None and the caller files nothing this
sweep (it retries on the next one); it never falls back to one card per row.

On by POSTCALL_OFFER_GROUPS=1. The subprocess is injected (`runner`) so tests never reach the CLI."""
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from postcall import effects, extractor, seats

PROMPT_VERSION = "grp-v3"
WINDOW_S = 7 * 86400
DELIVERABLE_CHARS = 160


def enabled() -> bool:
    return (os.environ.get("POSTCALL_OFFER_GROUPS") or "").strip() == "1"


@dataclass
class Group:
    new: List[str]                       # waiting row ids this group covers, lead first
    attach_to: Optional[str] = None      # a recent row that already IS this work
    deliverable: Optional[str] = None    # None = keep the row's own offer (the model forgot the row)
    intentmagic_data: bool = False
    agent_can_do: bool = True
    prep: bool = False                   # internal, reversible, no outside contact: handed with no card
    notes: List[str] = field(default_factory=list)


PROMPT = f"""[prompt {PROMPT_VERSION}] You turn Shaw's promises from his calls into the REAL pieces of \
work he owes people, so he gets ONE offer per piece of work instead of one per sub-step.

You get NEW promises (each needs an offer) and RECENT ones from the last 7 days: things Shaw promised \
or was asked to do, from his calls and his messages, already offered or handed, or still waiting for an \
offer of their own (status "open"). For EVERY new promise decide exactly one of:
1. It is the same piece of work as a RECENT one for the same person (restated on a later call, asked \
in a message and promised on a call, or a sub-step of it): set attach_to to that recent id.
2. Otherwise group it with the other NEW promises to the same person that are parts of the same \
deliverable. Pulling a list, filtering it, ranking the top people, giving it for free as a trial and \
writing a note about it are ONE deliverable. Different deliverables for the same person stay separate \
groups. Never group two different people; names that differ only in spelling are the same person.

For each group write:
- deliverable: what Shaw promised, end to end, in his own terms, starting with a verb and naming the \
person: what it is, what it contains, and for what. At most {DELIVERABLE_CHARS} characters. Never a \
sub-step and never an internal artefact ("draft an internal note", "write a checklist"). No dates or \
times in it at all, and never a relative one ("tomorrow", "tonight", "next week"): the card adds the \
due date itself. Example: \
"Build Dana's trial lead pack: catering and event buyers, owners and founders, ranked top \
prospects".
- intentmagic_data: true when the work is building audiences, intent data, lead or prospect lists, or \
other IntentMagic product or data work.
- agent_can_do: false when only Shaw can do it: paying someone, a call, a meeting, scheduling, a \
decision, something he does in person or with his own hands on a live system. true when an agent can \
do the whole job, short of sending anything as Shaw.
- prep: true ONLY when the whole job is internal and reversible and reaches nobody outside: research, \
pulling data or audiences, a draft for Shaw to read, a page staged that nobody outside sees. false when \
it needs Shaw's judgment or approval, money, his voice (anything sent or said as him), or any contact \
with someone outside. When unsure, false.
Never invent promises. Every NEW id appears in exactly one group. An attach_to group lists only the \
new ids that restate that one recent promise.

Return ONLY minified JSON, no prose and no code fences:
{{"groups":[{{"new":["<new id>"],"attach_to":"<recent id or empty>","deliverable":"...",\
"intentmagic_data":false,"agent_can_do":true,"prep":false}}]}}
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


# A relative date goes stale the day after the card is filed (gm msg_92696688): never in a title.
_RELATIVE = re.compile(
    r"[,;]?\s*\b(?:(?:by|before|on|for|until|later)\s+)?(?:(?:early|late)\s+)?(?:tonight|today|tomorrow"
    r"(?:\s+(?:morning|afternoon|evening|night))?|yesterday|this\s+(?:morning|afternoon|evening|week|weekend|month)"
    r"|next\s+(?:week|month|call|meeting|time)|later\s+(?:today|tonight|this\s+week)|asap|right\s+away)\b", re.I)


def strip_relative(text: str) -> str:
    out = " ".join(_RELATIVE.sub("", text or "").split()).strip(" ,;:-")
    return out or (text or "").strip()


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


class BadOutput(ValueError):
    """The model's groups cannot be used as given: the whole pass counts as failed."""


def validate(parsed, new_rows, recent_rows) -> List[Group]:
    """The model's groups, checked strictly. Any malformed group, a waiting row left out, a group that
    mixes people, or an offer with no deliverable fails the WHOLE pass (BadOutput): the caller files
    nothing new and retries, never one card per row. Ids the model invented are ignored; an attach to
    an unknown row or another person is refused and the group stands on its own deliverable."""
    new = {r["id"]: r for r in new_rows}
    recent = {r["id"]: r for r in recent_rows}
    aliases = _alias_sets()
    groups = parsed.get("groups") if isinstance(parsed, dict) else None
    if not isinstance(groups, list):
        raise BadOutput("no groups list")
    seen, out = set(), []
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("new"), list) \
                or not all(isinstance(x, str) for x in g["new"]):
            raise BadOutput(f"malformed group: {str(g)[:80]}")
        for key in ("deliverable", "attach_to"):
            if g.get(key) is not None and not isinstance(g[key], str):
                raise BadOutput(f"malformed {key}")
        ids = [i for i in dict.fromkeys(g["new"]) if i in new]
        if any(i in seen for i in ids):
            raise BadOutput("a row in two groups")
        if not ids:
            continue
        if not all(_same_person(new[ids[0]], new[i], aliases) for i in ids):
            raise BadOutput("a group mixes people")
        deliverable = strip_relative(" ".join((g.get("deliverable") or "").split()))[:DELIVERABLE_CHARS].strip() or None
        grp = Group(new=ids, deliverable=deliverable, intentmagic_data=g.get("intentmagic_data") is True,
                    agent_can_do=g.get("agent_can_do") is not False)
        grp.prep = g.get("agent_can_do") is True and g.get("prep") is True   # both explicit, never a guess
        att = g.get("attach_to") or None
        if att:
            if att in recent and all(_same_person(new[i], recent[att], aliases) for i in ids):
                grp.attach_to = att
            else:
                grp.notes.append(f"attach_to {att} refused (unknown or another person)")
        if grp.agent_can_do and grp.attach_to is None and deliverable is None:
            raise BadOutput("an offer with no deliverable")
        seen.update(ids)
        out.append(grp)
    missing = [i for i in new if i not in seen]
    if missing:
        raise BadOutput(f"rows left out: {missing}")
    return out


def run(new_rows, recent_rows, evidence, *, runner=None, claude_bin=None, model=None,
        timeout=180) -> Optional[List[Group]]:
    """Group the waiting rows. None when the CLI or its output failed (the caller retries next sweep)."""
    if not new_rows:
        return []
    runner = runner or effects._run          # a CLI child keeps the sweep's lock (effects._run)
    argv = extractor._PREFIX + [claude_bin or os.environ.get("POSTCALL_CLAUDE_BIN", "claude"),
                                *extractor.NO_TOOLS, "-p"]      # no tools: it reads call quotes (#1046)
    model = model or os.environ.get("POSTCALL_EXTRACT_MODEL")
    if model:
        argv += ["--model", model]
    try:
        # Promises and quotes go on stdin, never in argv (world-readable; see extractor.run).
        proc = runner(argv, capture_output=True, text=True, timeout=timeout, env=effects.headless_env(),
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
    except (BadOutput, TypeError, ValueError, AttributeError, KeyError):
        return None                          # output we cannot use is a failed pass, never a crash
