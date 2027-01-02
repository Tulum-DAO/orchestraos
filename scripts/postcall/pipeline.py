"""process(call): floor -> extract -> ground -> card (design §1-§4)."""
from dataclasses import dataclass, field, replace

import datetime as dt
import hashlib
import json
import os
import re
import time

from . import calendar_ics, card, deadlines, dedupe, extract, nudge, offer_groups, participants, seats, sources
from .effects import Effect
from .ledger import MAX_CALL_ATTEMPTS, _parse as ledger_parse

# A timeframe that means "before our next meeting" (design §3 rule 3).
_NEXT_CALL = re.compile(r"\bnext\s+(?:call|meeting|sync)\b|\bbefore\s+we\s+talk\b|\bnext\s+time\s+we\s+talk\b",
                        re.I)
# Meeting logistics (an invite or call link; scheduling, moving, duplicating or booking a meeting) is
# recorded but never offered. Narrow on purpose: the logistics must LEAD the phrase ("draft a calendar
# invite", "reschedule the call with X"), and the meeting word must end its noun phrase, so "set up a
# demo database", "booking links" or "a brief explaining how to schedule a call" stay real work.
_MEETING_WORD = r"(?:meeting|call|sync|follow-?up|demo|session|time|slot)s?"
_MEETING_END = r"(?=\s*(?:$|[.,;:!?)]|(?:with|for|to|on|at|by|in|from|between|before|after|and|or|next|this|"\
               r"tomorrow|today|tonight)\b))"
_LOGISTICS = re.compile(
    r"^\s*(?:(?:draft|send|prepare|create|write|make|get|put|add)\s+(?:\S+\s+){0,2}?)?(?:"
    r"(?:calendar|meeting|zoom|meet|teams|call)\s+(?:invite|invitation|hold|link)s?(?:\s+(?:details|info))?" + _MEETING_END
    + r"|(?:(?:re)?schedul(?:e|es|ed|ing)|mov(?:e|es|ed|ing)|duplicat(?:e|es|ed|ing)|book(?:s|ed|ing)?"
    r"|set(?:ting)?\s+up)\s+(?:(?:a|an|the|our|their|his|her|my|your|next|this|that|new|another|follow-?up"
    r"|\w+'s|\w+day)\s+){0,3}" + _MEETING_WORD + _MEETING_END + r")", re.I)


@dataclass
class Result:
    status: str
    items: list = field(default_factory=list)
    reason: str | None = None
    dupes: dict = field(default_factory=dict)


_DONE = ("carded", "recorded", "no_card", "no_card_dupes", "skipped_floor")


def register_mode():
    """POSTCALL_CARDS=register: cards come only from the obligations register
    (DESIGN_postcall-register-switch.md). Anything else keeps the per-call card."""
    return (os.environ.get("POSTCALL_CARDS") or "call").strip().lower() == "register"


def owner_shaw_labels(call):
    """Shaw's voice on a recording he labelled himself (gm msg_fa411175): when the call carries his edit
    marker and a label is exactly one of his configured full names, every label carrying a configured
    form of his name is his ("Shaw Cole" + "Shaw"). Without the marker the full name may be Pocket's
    own owner-name guess, and a near-name ("Sean") is always a guess: both return () (the normal flow)."""
    if not call.owner_labeled:
        return ()
    names = extract._shaw_names()
    labels = list(dict.fromkeys(lab for lab, _, _ in extract.turns(call.transcript)))
    if not any(extract.norm_name(lab) in names and " " in extract.norm_name(lab) for lab in labels):
        return ()
    return tuple(lab for lab in labels if extract.norm_name(lab) in names)


def process(call, *, ledger, extractor, effects):
    # Shaw's answer to "which voice is you?" counts only for the transcript he answered about.
    labels = ledger.voice_override(call.call_id, call.content_hash) or owner_shaw_labels(call)
    if labels:
        call = replace(call, shaw_labels=labels)
    prior = ledger.call_row(call.call_id)
    if prior and prior["status"] in _DONE and prior["content_hash"] == call.content_hash:
        ledger.run_pending(effects)
        return Result("already_processed")
    if prior and prior["status"] == "failed_final" and prior["content_hash"] == call.content_hash:
        return Result("failed_final", reason=prior["last_error"])   # manual review; a new transcript retries
    reason = sources.below_floor(call)
    if reason:
        ledger.set_call_status(call.call_id, "skipped_floor", content_hash=call.content_hash, error=reason)
        return Result("skipped_floor", reason=reason)

    # A re-extraction is told what the call already produced, so it can say what it restates (design §5).
    existing = ledger.occurrences(call.call_id) if prior else []
    extraction = extractor(call, existing=_for_prompt(existing)) if existing else extractor(call)
    if not extraction.ok:
        ledger.set_call_status(call.call_id, "failed_retry", content_hash=call.content_hash,
                               error=extraction.error or "extractor failed", error_kind="extractor")
        return Result("failed_retry", reason=extraction.error)

    stats = {}
    try:
        items = extract.ground(call, extraction, stats)
    except extract.AttributionError as e:
        kept = _kept_on_reingest(ledger, call, prior, existing)
        if kept:
            ledger.set_call_status(call.call_id, "carded" if ledger.has_card(call.call_id) else "recorded",
                                   content_hash=call.content_hash, error=f"{kept}; {e}"[:500],
                                   error_kind="kept_on_reingest")
            ledger.run_pending(effects)
            return Result("kept_on_reingest", reason=str(e))
        ledger.set_call_status(call.call_id, "failed_retry", content_hash=call.content_hash, error=str(e),
                               error_kind="attribution", candidates=len((extraction.raw or {}).get("items") or []))
        return Result("failed_retry", reason=str(e))
    if not items:
        lost = stats.get("ambiguous") or (call.shaw_labels and stats.get("dropped"))
        # Every item fell to an ambiguous quote (or, after Shaw's answer, to a speaker conflict): the call
        # ends with no card, but error_kind "dropped" puts it on the daily alarm (codex #911 r2).
        ledger.set_call_status(call.call_id, "no_card", content_hash=call.content_hash,
                               error=f"{stats['dropped']} item(s) dropped" if lost else None,
                               error_kind="dropped" if lost else None)
        if call.shaw_labels and stats.get("dropped"):
            # Shaw answered, yet every item fell to an ambiguous quote or a speaker conflict: report it,
            # never lose the call silently.
            ledger.set_voice_state(call.call_id, call.content_hash, "applied_empty",
                                   error=f"{stats['dropped']} item(s) dropped after the answer")
        return Result("no_card")

    # Participants before dedupe and the card, so verified items can auto-link (design §2a, §5).
    events = calendar_ics.load(_calendar_path())
    roster = participants.resolve(call, extraction.raw, events, shaw_emails=_shaw_emails(), contacts=())
    items = participants.apply_trust(items, roster)

    all_items = _card_items(call, items, sources.shaw_location(), roster=roster, events=events)
    # Only items never asked before (design §1 "Revisions"): a re-ingest never re-asks or re-links one,
    # and an item that may restate an earlier occurrence of this call is asked with ⚠ (design §5).
    fresh = _reconcile(ledger, call, list(zip(items, all_items)), existing)
    if not fresh:
        status = "carded" if ledger.has_card(call.call_id) else (
            prior["status"] if prior and prior["status"] in _DONE else "no_card")
        ledger.set_call_status(call.call_id, status, content_hash=call.content_hash)
        ledger.run_pending(effects)
        return Result("no_new_items", items=items)
    items, new_items = [it for it, _ in fresh], [ci for _, ci in fresh]
    revision = ledger.card_revision(call.call_id, call.content_hash)
    card_items, meta, dupes = dedupe.link(ledger, call, items, new_items)
    if register_mode():
        return _record(call, ledger, effects, items, new_items, card_items, meta, dupes)
    if not card_items:
        ledger.set_call_status(call.call_id, "no_card_dupes", content_hash=call.content_hash)
        ledger.run_pending(effects)
        return Result("no_card_dupes", items=items, dupes=dupes)
    pages = card.build(title=call.title, items=card_items, now=_now(), **_card_context(call, all_items, roster))
    extra = "".join([f"\nAlready tracked, due date moved: {dupes['due_moved']}" if dupes["due_moved"] else "",
                     f"\nAlready done/dropped: {dupes['already_closed']}" if dupes["already_closed"] else ""])
    planned = []
    for n, page in enumerate(pages, 1):
        payload = {"title": page.title, "summary": page.summary + extra, "questions": page.questions,
                   "frozen": page.frozen, "decide_by": page.decide_by}
        planned.append((Effect(effect_id=f"card:{call.call_id}:r{revision}:p{n}", kind="card", payload=payload),
                        page.frozen))
    ledger.plan_cards(planned, call_id=call.call_id, meta=meta, content_hash=call.content_hash)
    ledger.set_call_status(call.call_id, "carded", content_hash=call.content_hash)
    ledger.run_pending(effects)
    return Result("carded", items=items, dupes=dupes)


def _kept_on_reingest(ledger, call, prior, existing):
    """Why a re-ingest that failed attribution keeps the call as it was, or None (gm GO msg_ce55cfb8). Only
    a call that already produced occurrences, on the try that would otherwise make it failed_final (the
    earlier tries still retry, so a re-pull that adds items gets its chances), when every earlier quote is
    still in the new transcript (locate_quote's normalization, the one grounding uses) and Shaw has not
    answered "which voice" for this transcript. A Pocket folder move re-pulls a recording with a new hash
    and generic labels; nothing it said changed, so it is not a failure. A missing quote fails as before."""
    if not prior or not existing:
        return None
    same = prior["status"] == "failed_retry" and prior["content_hash"] == call.content_hash
    tries = (prior.get("attempts") or 0) if same else 0
    if tries + 1 < MAX_CALL_ATTEMPTS:
        return None
    if ledger.voice_override(call.call_id, call.content_hash):
        return None
    if not all(o.get("quote") and extract.locate_quote(o["quote"], call.transcript) for o in existing):
        return None
    return f"kept_on_reingest: all {len(existing)} earlier quote(s) found in the new transcript"


# --- the obligations register (DESIGN_postcall-register-switch.md) ------------------------------------

def _record(call, ledger, effects, items, new_items, card_items, meta, dupes):
    """One register row per new item (promised: Shaw's own; owed: a participant's promise to him),
    and an evidence line on the existing row for an occurrence auto-linked to an earlier call."""
    tz, _, _ = deadlines.zone_at_call(call.created_at, sources.shaw_location())
    planned = []
    for ci in card_items:
        match_key, offer_ok = None, True
        same = ledger._commitment_by_cmt(ci.uncertain_match["cmt"]) if ci.uncertain_match else None
        if same and same.get("first_call") == call.call_id:
            # A re-transcribed call restating its own earlier occurrence: the same row (flagged, so
            # no offer either way).
            match_key, offer_ok = _link_target(ledger, effects, same["key"])
            if match_key is _SETTLED:
                continue
        p = _obligation_payload(call, ci, tz, match_key=match_key, offer_ok=offer_ok)
        if p:
            planned.append((Effect(f"obl:{ci.key}", "obligation", p), ci.key))
    kept = {ci.key for ci in card_items}
    for ci in new_items:
        if ci.key in kept:
            continue
        row = ledger._commitment(ci.key) or {}
        target = ledger._commitment_by_cmt(row.get("linked_cmt")) if row.get("linked_cmt") else None
        if target and not target.get("closed_at"):
            match_key, offer_ok = _link_target(ledger, effects, target["key"])
            if match_key is _SETTLED:
                continue
            p = _obligation_payload(call, ci, tz, match_key=match_key, offer_ok=offer_ok)
            if p:
                planned.append((Effect(f"obl:{ci.key}", "obligation", p), None))
    if not planned and not card_items:
        ledger.set_call_status(call.call_id, "no_card_dupes", content_hash=call.content_hash)
        ledger.run_pending(effects)
        return Result("no_card_dupes", items=items, dupes=dupes)
    ledger.plan_obligations(planned, call_id=call.call_id, meta=meta, content_hash=call.content_hash)
    ledger.set_call_status(call.call_id, "recorded", content_hash=call.content_hash)
    ledger.run_pending(effects)
    return Result("recorded", items=items, dupes=dupes)


_SETTLED = object()


def _link_target(ledger, effects, key):
    """(match_key, offer allowed) for an occurrence that restates commitment `key`.
    - its `obl:` intent is still planned / sent: attach once it lands (recording waits);
    - its row is open work: attach, offer allowed;
    - its row is finished (done / dropped / delivered): (_SETTLED, False) = record nothing; a settled
      obligation never comes back as a new row or a second card (owed rows included);
    - no `obl:` intent, or it failed for good (a commitment from before the switch, or a register
      error): a new row with no offer."""
    from accountability import ledger as acct
    eff = ledger.obligation_effect(key=key, any_state=True)
    if eff is None or eff["state"] not in ("confirmed", "planned", "sent"):
        return None, False
    if eff["state"] != "confirmed":
        return key, True
    row = acct.get(eff["external_id"], path=effects.register_path)
    if row is None:
        return None, False
    if row["status"] not in acct.MATCHABLE_STATUSES:
        return _SETTLED, False
    return key, True


def _epoch(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _owner_names():
    return [n.strip() for n in (os.environ.get("POSTCALL_SHAW_NAMES") or "").split(",") if n.strip()]


def _obligation_payload(call, ci, tz, match_key=None, offer_ok=True):
    from zoneinfo import ZoneInfo

    from accountability import card_shape
    from accountability import ledger as acct
    if ci.owner not in ("shaw", "participant"):
        return None                                    # promises between two other people: context only
    # An unidentified counterpart is never the recording's title; nor offered (no one to act for).
    unknown = not ci.counterpart or ci.counterpart == "unidentified"
    person = acct.UNKNOWN_PERSON if unknown else ci.counterpart
    due = _epoch(ci.due.due_ts) if ci.due.due_ts else None
    by_when = dt.datetime.fromtimestamp(due, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M") if due else None
    offer = None
    # An offer only when an agent can really act and nothing on the item needs Shaw's own check (⚠).
    if (offer_ok and not unknown and ci.owner == "shaw" and ci.agent_work and ci.seat and not card._flagged(ci)
            and not any(_LOGISTICS.search(t or "") for t in (ci.agent_work, ci.text))):
        who = "an agent" if ci.route else ci.seat
        work = card_shape.short_offer(ci.agent_work, _owner_names())
        offer = f"want {who} to {work[:1].lower() + work[1:]} {card_shape.back_by(due, now=time.time(), tz=tz)}?"
    return {"person": person, "what": ci.text, "direction": "promised" if ci.owner == "shaw" else "owed",
            "source": "postcall", "source_ref": f"{call.call_id}#{ci.key}", "ts": int(_epoch(call.created_at)),
            "excerpt": f'"{ci.quote}" ({ci.citation})', "sender": "You" if ci.owner == "shaw" else person,
            "label": f"Call: {call.title}", "by_when": by_when, "offer": offer,
            # Provenance for peer_api's excerpt rule (gm msg_53488c41): Pocket's own category; none stays NULL.
            "source_category": None if call.category == "uncategorized" else call.category,
            "owning_agent": ci.seat if offer else None, "match_key": match_key,
            **({"any_person": True} if unknown else {}),
            "dispatch": {"key": ci.key, "seat": ci.seat, "agent_work": ci.agent_work, "route": ci.route,
                         "item": {"text": ci.text, "counterpart": ci.counterpart, "due_ts": ci.due.due_ts,
                                  "due_source": ci.due.due_source, "quote": ci.quote, "citation": ci.citation,
                                  "call_title": call.title}}}


def _owner_tz():
    try:
        return sources.shaw_location().get("tz") or "America/Cancun"
    except (OSError, ValueError):
        return "America/Cancun"


def _decide_by(row, now, tz):
    """24 h out, or the row's own deadline when that is sooner (and still ahead)."""
    from accountability import card_shape
    from accountability import ledger as acct
    at = now + 86400
    try:
        from zoneinfo import ZoneInfo
        due = dt.datetime.fromisoformat(row.get("by_when") or "").replace(tzinfo=ZoneInfo(tz)).timestamp()
    except ValueError:
        due = None
    if due and now < due < at:
        at = due
    return card_shape.when_label(at, tz)


def _with_recording_links(c, evidence):
    """The card with each recording its evidence came from linked in the body, once each (gm 2026-12-13:
    every post-call card carries its recording's link; title links are not clickable)."""
    urls = [u for u in dict.fromkeys(sources.recording_url((e.get("source_ref") or "").split("#")[0])
                                     for e in evidence if e.get("source") == "postcall") if u]
    if not urls:
        return c
    lines = ["Open the recording: " + u for u in urls]
    return {**c, "summary": c["summary"] + "\n\n" + "\n".join(lines)}


def file_register(ledger, adapter, *, now=None):
    """Offers for rows a call found first that an agent can act on, and the first overdue reminder of
    an owed row (its one card); each through the effect log (op_key = effect id), then marked on the
    register once confirmed. A crash between confirm and mark re-marks on the next sweep."""
    from accountability import card_shape
    from accountability import ledger as acct
    now = time.time() if now is None else now
    reg, tz = adapter.register_path, _owner_tz()
    # Close a meeting whose time has passed before any new offer is planned, so a
    # meeting that is already over never gets its first card.
    for row in acct.close_passed_events(now, tz, path=reg, source_prefix="postcall"):
        cid = row.get("card_id")
        # A register card is an approval request: card_answers() reads questionnaires only.
        if not cid or adapter.request_answer(cid)[0] != "pending":
            continue
        _retire_once(ledger, f"retire-event:{row['id']}", cid,
                     "The meeting time has passed; anything from the meeting comes from its recording.")
    _recover_prep(ledger, acct, reg)             # a claimed prep job is finished whatever the flags say now
    waiting = _not_covered(ledger, acct, reg, acct.needing_card(path=reg, source_prefix="postcall", now=now, tz=tz))
    state, failed = None, None
    if offer_groups.enabled() and not waiting:
        _failed_batch(ledger, None)              # nothing waiting: any failure streak is over
    if offer_groups.enabled() and waiting:
        try:
            state = _group_offers(acct, reg, adapter, ledger, waiting, now)
        except GroupingFailed as e:
            state, failed = _load_groups(), e      # rows decided before still go out; the rest wait
        waiting = [acct.get(r["id"], path=reg) or r for r in waiting
                   if (state.get(r["id"]) or {}).get("lead") == r["id"] and not state[r["id"]].get("prep")]
    for row in waiting:
        g = (state or {}).get(row["id"]) or {}
        members = [m for m in g.get("members") or [] if acct.get(m, path=reg)]
        ev = [e for oid in [row["id"], *members] for e in acct.evidence(oid, path=reg)]
        c = card_shape.offer_card(row, ev, decide_by=_decide_by(row, now, tz), tz=tz)
        if members:
            c = _list_promises(c, row, [acct.get(m, path=reg) for m in members])
        c = _with_recording_links(c, ev)
        extra = {"members": members, "deliverable": g["deliverable"]} if g.get("deliverable") else {}
        # Each row's work as this card shows it: a Yes covers and sends this, whatever a hand edit says later (#1030 r9).
        extra["filed"] = {r["id"]: {"fp": _fp(r), "what": r.get("what")}
                          for r in [row, *[acct.get(m, path=reg) for m in members]] if r}
        ledger.plan(Effect(_offer_eid(ledger, row["id"]), "offer", {**c, "obligation": row["id"], **extra}),
                    call_id=None)
    _mark_repushes(ledger, adapter, acct, reg)
    to_draft = []
    for row in acct.reminders_due(now, tz, path=reg, source_prefix="postcall"):
        if _close_finished_chase(ledger, adapter, acct, reg, row, now):
            continue
        if row["card_id"] is None:
            # No reminder card (gm msg_d65b9593): an overdue owed row is the "they owe you" line on the person's
            # brief, with a nudge drafted for him to send if he wants (after this sweep's cards are out, below).
            to_draft.append(row)
            continue
        _remind_quietly(ledger, adapter, acct, reg, row, now, tz)
    _drop_answered_repushes(ledger)
    ledger.run_pending(adapter)
    _mark_repushes(ledger, adapter, acct, reg)
    for row in to_draft[:NUDGES_PER_SWEEP]:      # a CLI pass each: the rest wait for the next sweep
        _draft_nudge(acct, reg, row, now)
    answered, cov = _answered_cards(ledger), ledger.coverage()
    # A row another dispatch carries unchanged is never put (back) on a card (issue #1027).
    elsewhere = lambda r, rid: (cov.get(r["id"]) or {}).get("fps", {}).get(_fp(r)) not in (None, rid)   # noqa: E731
    pending = {}
    retiring = {json.loads(e["payload_json"]).get("questionnaire") for e in ledger.effects() if e["kind"] == "retire"}

    def still_pending(rid):
        """This re-mark is only the crash-between-confirm-and-mark repair: onto a card that can still be answered,
        never a retired, expired or answered one (a row freed by a retire stays free)."""
        if rid not in pending:
            # A card this ledger set out to retire is never re-marked onto, even while that retire retries.
            pending[rid] = rid not in retiring and adapter.request_answer(rid)[0] == "pending"
        return pending[rid]
    for e in ledger.effects():
        if e["kind"] not in ("offer", "remind") or e["state"] != "confirmed":
            continue
        if e["external_id"] in answered:
            continue            # answered and applied: a row open with no card now was reopened by hand (#1027)
        oid = json.loads(e["payload_json"])["obligation"]
        row = acct.get(oid, path=reg)
        if row is None:
            continue
        if e["kind"] == "offer":
            if row["card_id"] is None and row["status"] == "open" and not elsewhere(row, e["external_id"]) \
                    and still_pending(e["external_id"]):
                _mark_on_new_card(acct, reg, oid, e["external_id"])
            # The other promises of the same deliverable ride on the lead's one card.
            for m in json.loads(e["payload_json"]).get("members") or []:
                mrow = acct.get(m, path=reg)
                if mrow and mrow["card_id"] is None and mrow["status"] == "open" and not elsewhere(mrow, e["external_id"]) \
                        and still_pending(e["external_id"]):
                    _mark_on_new_card(acct, reg, m, e["external_id"])
        elif e["kind"] == "remind" and row["card_id"] is None and row["status"] == "open" \
                and still_pending(e["external_id"]):
            acct.mark_offered(oid, e["external_id"], path=reg)     # the reminder is the owed row's card
            acct.mark_reminded(oid, now=now, path=reg)
    if failed is not None:
        raise failed


def _mark_on_new_card(acct, reg, oid, cid):
    """The row goes on card `cid`, its reminder clock cleared: the grace interval is the card's, so a stamp from an
    earlier card never retires this one minutes after it went out (#1043)."""
    acct._set(oid, reg, status="offered", card_id=cid, last_reminded_at=None)


def _not_covered(ledger, acct, reg, waiting):
    """Rows waiting for a card, less those an earlier dispatch already carries (issue #1027), whatever the flags.
    A covered row reopened by hand with the same person and work gets no card: its work is already with its
    owner. One whose work was rewritten since is no longer covered, and its old grouping decision goes with it,
    so it is decided afresh; the dispatch it rode on is never decided again."""
    cov = ledger.coverage()
    out, state = [], None
    for r in waiting:
        c, fp = cov.get(r["id"]), _fp(r)
        if c is not None and fp in c["fps"]:
            continue                             # dispatched on this very work before (now or any earlier wording)
        if c is not None and not ledger.rewrite_seen(r["id"], fp):
            # Rewritten: undo its old decision first, then note it (a crash in between redoes it, never skips it).
            state = _load_groups() if state is None else state
            if (state.get(r["id"]) or {}).get("prep") != "claimed" and state.pop(r["id"], None) is not None:
                _save_groups(state)
            # Its offer still names the old work: a card asks about the work as the row says it now.
            what = (r.get("what") or "").strip()
            if what:
                offer = f"want {r.get('owning_agent') or 'an agent'} to {what[:1].lower() + what[1:]}?"
                acct._set(r["id"], reg, offer=offer)
                r = {**r, "offer": offer}
            ledger.mark_rewrite_seen(r["id"], fp)
        out.append(r)
    return out


def _uncovered(ledger, acct, reg, ids, src, fps=None):
    """`ids` less the rows a dispatch other than `src` already carries on their work: `fps` {row: fingerprint}
    where given (the work a card showed), else the row as it is now."""
    cov = ledger.coverage()
    out = []
    for i in ids:
        fp = (fps or {}).get(i) or _fp(acct.get(i, path=reg))
        if (cov.get(i) or {}).get("fps", {}).get(fp) in (None, src):
            out.append(i)
    return out


class GroupingFailed(RuntimeError):
    """The grouping pass could not run; nothing new is offered this sweep (the next one retries)."""


def _groups_path():
    from .effects import state_dir
    return os.path.join(state_dir(), "offer-groups.json")


def _load_groups():
    try:
        with open(_groups_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_groups(data):
    path = _groups_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _recent_rows(acct, reg, adapter, now, exclude):
    """The grouping context: everything Shaw promised or was asked in the last 7 days, from any source,
    that already has a card or an owner, plus another source's rows still waiting for their own offer
    (a message about the same job: the call row is merged into it, gm msg_f3eb59d7). An offered row whose
    card can no longer be answered (retired, expired) is left out: nothing may ride on a dead card."""
    con = acct.connect(reg)
    try:
        marks = ",".join("?" * len(_RECENT_STATUSES))
        rows = [dict(r) for r in con.execute(
            f"SELECT {acct._PUBLIC_COLS} FROM obligations o WHERE direction IN ('promised','asked')"
            f" AND created_at>=? AND (status IN ({marks}) OR ({_WAITING_ELSEWHERE})) ORDER BY created_at",
            (now - offer_groups.WINDOW_S, *_RECENT_STATUSES))]
    finally:
        con.close()
    return [r for r in rows if r["id"] not in exclude
            and (r["status"] != "offered" or _card_open(adapter, r.get("card_id")))]


# Open, with an offer and no card yet, and first seen by another source: that source's loop files it.
_WAITING_ELSEWHERE = ("o.status='open' AND o.offer IS NOT NULL AND o.card_id IS NULL AND COALESCE((SELECT source"
                      " FROM evidence e WHERE e.obligation_id=o.id ORDER BY e.id LIMIT 1), '') NOT LIKE 'postcall%'")


def _waiting_elsewhere(acct, reg, oid):
    con = acct.connect(reg)
    try:
        return con.execute(f"SELECT 1 FROM obligations o WHERE id=? AND {_WAITING_ELSEWHERE}", (oid,)).fetchone() is not None
    finally:
        con.close()


def _card_open(adapter, cid):
    return bool(cid) and adapter.request_answer(cid)[0] == "pending"


_RECENT_STATUSES = ("offered", "handed", "delivered", "reply_offered")


def _group_owner(g, rows):
    """Who a Yes hands the whole job to: pm-intentmagic for IntentMagic data work; else the client's own
    seat the row already names; else postcall-dev, never a bare "gm" (gm msg_9041d3bd)."""
    if g.intentmagic_data and seats.is_live("pm-intentmagic"):
        return "pm-intentmagic"
    for i in g.new:
        seat = rows[i].get("owning_agent")
        if seat and seat != "gm":
            return seat
    return "postcall-dev"


def _fp(row):
    """What a grouping decision was made on: who and what. A change (a rename, a re-extraction) voids it."""
    return f"{acct_person_key(row.get('person'))}|{row.get('what') or ''}" if row else None


def acct_person_key(name):
    from accountability import ledger as acct
    return acct.person_key(name or "")


def _offers_for(ledger, oid):
    """This ledger's offer effects for one register row, oldest first: [(effect id, state)]."""
    return [(e["effect_id"], e["state"]) for e in ledger.effects()
            if e["kind"] == "offer" and json.loads(e["payload_json"]).get("obligation") == oid]


def _answered_cards(ledger):
    """Card ids whose answer was applied here (a rack was planned for them)."""
    return {json.loads(e["payload_json"]).get("request") for e in ledger.effects() if e["kind"] == "rack"}


def _offer_eid(ledger, oid):
    """offer:<row>, or offer:<row>:g<n> once every earlier offer for the row is finished: voided unsent (obsolete),
    or sent with Shaw's answer already applied (acked). A re-decided group, or a row reopened by hand whose work
    was rewritten (issue #1027), gets a card of its own instead of colliding with the dead id. A sent offer whose
    answer is not applied yet keeps its id: a crash between its confirm and the register mark re-marks it, never
    files a second card."""
    effs = [e for e in ledger.effects() if e["kind"] == "offer"
            and json.loads(e["payload_json"]).get("obligation") == oid]
    if not effs:
        return f"offer:{oid}"
    acked = _answered_cards(ledger)
    if all(e["state"] == "obsolete" or (e["state"] == "confirmed" and e["external_id"] in acked) for e in effs):
        return f"offer:{oid}:g{len(effs) + 1}"
    return f"offer:{oid}"


def _reconcile_groups(state, waiting, acct, reg, ledger):
    """Drop saved decisions that no longer hold, so their rows are decided again, and stop any offer
    still held for a group that no longer stands (ledger.obsolete: a planned effect never goes out).
    - a group whose lead or a member is gone or changed (person or work) is voided whole, unless its
      card is already out;
    - a member whose lead will never be carded (not open-and-leading, and no card out) is orphaned;
    - a no-offer or attached row that is waiting again is re-decided."""
    ids = {r["id"] for r in waiting}
    out = lambda oid: any(st == "confirmed" for _, st in _offers_for(ledger, oid))   # noqa: E731
    changed = False

    def void(lead):
        nonlocal changed
        g = state.pop(lead, None) or {}
        for m in g.get("members") or []:
            if (state.get(m) or {}).get("member_of") == lead:
                state.pop(m)
        for eid, _st in _offers_for(ledger, lead):
            ledger.obsolete(eid)                         # only a planned (unsent) one changes
        changed = True

    for lead, d in list(state.items()):
        if d.get("lead") != lead or out(lead) or d.get("prep"):
            continue                                     # a card is out, or a prep job was claimed: final
        rows = [lead, *(d.get("members") or [])]
        fps = d.get("fps") or {}
        cur = {i: acct.get(i, path=reg) for i in rows}
        if any(cur[i] is None or (i in fps and _fp(cur[i]) != fps[i]) for i in rows) \
                or cur[lead]["status"] != "open":
            void(lead)
    for i in list(ids):
        d = state.get(i)
        if d is None or d.get("lead") == i:
            continue
        lead = d.get("member_of")
        if lead and (state.get(lead) or {}).get("lead") == lead:
            continue                                     # the lead's group still stands (checked above)
        if lead and out(lead):
            continue                                     # the card is out: the member rides on it
        state.pop(i)
        changed = True
    return changed


def _group_offers(acct, reg, adapter, ledger, waiting, now):
    """Decide each waiting row once (state file, keyed by row id): lead of a group, member riding on a
    lead's card, attached to a recent row that already is this work, or no offer (only Shaw can do it).
    Returns the state. Raises GroupingFailed when the pass fails; a decision stays until it no longer
    holds (_reconcile_groups)."""
    state = _load_groups()
    if _reconcile_groups(state, waiting, acct, reg, ledger):
        _save_groups(state)
    todo = [r for r in waiting if r["id"] not in state]
    if not todo:
        _failed_batch(ledger, None)
        return state
    recent = _recent_rows(acct, reg, adapter, now, {r["id"] for r in todo})
    rows = {r["id"]: {**r, "person_key": acct.person_key(r.get("person") or "")} for r in todo + recent}
    ev = {i: acct.evidence(i, path=reg) for i in rows}
    try:
        groups = offer_groups.run([rows[r["id"]] for r in todo], [rows[r["id"]] for r in recent], ev)
    except Exception as e:                       # noqa: BLE001 - any failure of the pass holds, never crashes filing
        raise GroupingFailed(f"offer grouping pass failed ({_failed_batch(ledger, todo)}): {e!r}") from e
    if groups is None:
        raise GroupingFailed(f"offer grouping pass failed ({_failed_batch(ledger, todo)})")
    _failed_batch(ledger, None)
    fp = lambda i: _fp(rows.get(i))                  # noqa: E731
    for g in groups:
        if g.attach_to and g.agent_can_do:
            # Re-read the target now (the pass can take minutes; other writers share the register).
            x = acct.get(g.attach_to, path=reg)
            ok = x is not None and ((x["status"] == "offered" and _card_open(adapter, x["card_id"]))
                                    or x["status"] in ("handed", "delivered", "reply_offered")
                                    or _waiting_elsewhere(acct, reg, x["id"]))
            if not ok:
                g.attach_to = None
                g.notes.append("attach target no longer takes riders")
                if g.deliverable is None:
                    continue                     # nothing to offer on its own yet: decided on the next sweep
        # Apply each decision in ONE register transaction, and only to rows still exactly as the pass saw
        # them (open, no card, same person and work): a row another writer changed meanwhile is left
        # undecided and goes to the next sweep's pass (codex #1020 r3).
        if not g.agent_can_do:
            def no_offer(con):
                t = int(time.time())
                for i in g.new:
                    con.execute("UPDATE obligations SET offer=NULL, owning_agent=NULL, updated_at=? WHERE id=?", (t, i))
                    if _has_table(con, "person_row_class"):      # intake-dev's person briefs (PR #1024)
                        con.execute("INSERT OR REPLACE INTO person_row_class (obligation_id, only_you, source, at)"
                                    " VALUES (?,1,'postcall',?)", (i, t))
            if _apply_tx(acct, reg, rows, g.new, no_offer):
                for i in g.new:
                    state[i] = {"no_offer": True, "fp": fp(i), "v": offer_groups.PROMPT_VERSION}
        elif g.attach_to and x["status"] == "open":
            # Another source's row still waiting for its own offer: fold the call rows into it (one row,
            # every evidence line, no card from here); that source files the one card.
            tgt = g.attach_to

            def merge(con, tgt=tgt):
                t = con.execute(f"SELECT person, what FROM obligations o WHERE id=? AND {_WAITING_ELSEWHERE}",
                                (tgt,)).fetchone()
                if t is None or _fp({"person": t[0], "what": t[1]}) != _fp(rows.get(tgt)):
                    raise _Stale(f"merge target {tgt} changed")
                for i in g.new:
                    acct.merge_in(con, i, tgt, int(time.time()), keep_owner=True)   # its source still files it
            if _apply_tx(acct, reg, rows, g.new, merge):
                for i in g.new:
                    state[i] = {"merged": tgt, "fp": fp(i), "v": offer_groups.PROMPT_VERSION}
        elif g.attach_to:
            tgt, cid_open = g.attach_to, x["card_id"] if x["status"] == "offered" else None

            def attach(con, tgt=tgt, cid_open=cid_open):
                ok_status = ("offered",) if cid_open else ("handed", "delivered", "reply_offered")
                marks = ",".join("?" * len(ok_status))
                t = con.execute(f"SELECT status, owning_agent, card_id, result_card_id, person, what FROM obligations"
                                f" WHERE id=? AND status IN ({marks})" + (" AND card_id=?" if cid_open else ""),
                                (tgt, *ok_status, *((cid_open,) if cid_open else ()))).fetchone()
                # Still the same work for the same person the pass tied it to (codex #1020 r4).
                if t is None or _fp({"person": t[4], "what": t[5]}) != _fp(rows.get(tgt)):
                    raise _Stale(f"attach target {tgt} changed")
                for i in g.new:
                    con.execute("UPDATE obligations SET status=?, owning_agent=?, card_id=?, result_card_id=?,"
                                " updated_at=? WHERE id=?", (t[0], t[1], t[2], t[3], int(time.time()), i))
            if _apply_tx(acct, reg, rows, g.new, attach):
                for i in g.new:
                    state[i] = {"attached": g.attach_to, "fp": fp(i), "v": offer_groups.PROMPT_VERSION}
        else:
            lead, members, owner = g.new[0], g.new[1:], _group_owner(g, rows)
            work = g.deliverable[:1].lower() + g.deliverable[1:]
            offer = f"want {owner} to {work}{_due_phrase(g.new, rows, now)}?"
            entry = {"lead": lead, "members": members, "deliverable": g.deliverable, "owner": owner,
                     "fps": {i: fp(i) for i in g.new}, "v": offer_groups.PROMPT_VERSION}
            claim = _prep_claim(ledger, acct, reg, rows, g.new, g.deliverable, owner) \
                if g.prep and prep_enabled() else None
            prep = claim is not None
            if prep:
                # Claim first (the state file), then hand every row in ONE transaction, then dispatch: a crash
                # anywhere is finished or undone by _recover_prep on the next sweep (codex prep r1).
                entry["claim"] = claim
                state[lead] = {**entry, "prep": "claimed"}
                for m in members:
                    state[m] = {"member_of": lead, "v": offer_groups.PROMPT_VERSION}
                _save_groups(state)

            def group(con, lead=lead, members=members, owner=owner, offer=offer, prep=prep):
                t = int(time.time())
                if prep:
                    for i in (lead, *members):
                        con.execute("UPDATE obligations SET status='handed', updated_at=? WHERE id=?", (t, i))
                con.execute("UPDATE obligations SET offer=?, owning_agent=?, updated_at=? WHERE id=?",
                            (offer, owner, t, lead))
                for m in members:
                    con.execute("UPDATE obligations SET owning_agent=?, updated_at=? WHERE id=?", (owner, t, m))
                if _has_col(con, "obligations", "job_id"):       # the person brief's job (PR #1024)
                    jid = job_id(rows[lead].get("person"), lead)
                    for i in (lead, *members):
                        con.execute("UPDATE obligations SET job_id=?, job_deliverable=? WHERE id=?",
                                    (jid, g.deliverable if i == lead else None, i))
            if _apply_tx(acct, reg, rows, g.new, group):
                for m in members:
                    state[m] = {"member_of": lead, "v": offer_groups.PROMPT_VERSION}
                state[lead] = {**entry, **({"prep": "claimed"} if prep else {})}
                if prep:
                    _save_groups(state)
                    _dispatch_prep(ledger, lead, state[lead])
            elif prep:                                   # a row changed: nothing was handed; decided again
                for i in (lead, *members):
                    state.pop(i, None)
                _save_groups(state)
    _save_groups(state)
    return state


GROUPING_FAIL_NOTICE_AT = 3


def _failed_batch(ledger, todo):
    """Log a failed grouping pass by batch (the waiting rows it was given) and say which batch it was. The same
    batch failing GROUPING_FAIL_NOTICE_AT sweeps running mails gm once (gm msg_c6582306). None clears it."""
    from .effects import state_dir
    path = os.path.join(state_dir(), "offer-groups-failures.json")
    if todo is None:
        if os.path.exists(path):
            os.remove(path)
        return None
    ids = sorted(r["id"] for r in todo)
    batch = hashlib.sha1("|".join(f"{r['id']}={_fp(r)}" for r in sorted(todo, key=lambda r: r["id"])).encode()
                         ).hexdigest()[:10]              # the same rows with the same person and work
    try:
        with open(path) as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = {}
    n = last.get("count", 0) + 1 if last.get("batch") == batch else 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump({"batch": batch, "count": n, "rows": ids}, f)
    os.replace(path + ".tmp", path)
    if n >= GROUPING_FAIL_NOTICE_AT:                     # plan() ignores an id already there: one mail
        ledger.plan(Effect(f"notice:grouping-failed:{batch}", "notice", {
            "to": "gm", "subject": f"postcall: offer grouping failed {n} sweeps running (batch {batch})",
            "body": f"The same {len(ids)} waiting rows failed the grouping pass {n} sweeps running; no offer is "
                    f"filed for them until it passes. Rows: {', '.join(ids)}"}), call_id=None)
    return f"batch {batch}, {n} in a row"


def _due_phrase(ids, rows, now):
    """ " by Fri Jan 1, 7:00 AM ET": the earliest stated deadline of the group, absolute and labelled from
    Shaw's location file, never a relative phrase (gm msg_92696688). Nothing when no deadline is known."""
    from zoneinfo import ZoneInfo

    from accountability import card_shape
    tz = _owner_tz()
    dues = []
    for i in ids:
        try:
            dues.append(dt.datetime.fromisoformat(rows[i].get("by_when") or "").replace(tzinfo=ZoneInfo(tz)).timestamp())
        except ValueError:
            pass
    if not dues:
        return ""
    back = card_shape.back_by(min(dues), now=now, tz=tz)
    if not back.startswith("by "):
        return ""                                # the deadline is too close or past: no promise of a time
    try:
        label = sources.shaw_location().get("label") or ""
    except (OSError, ValueError):
        label = ""
    return f" {back}" + (f" {label}" if label else "")


def job_id(person, lead):
    """The person brief's job id, agreed with intake-dev (msg_fbd8b609): job_ + sha1(person_key|lead row)[:12]."""
    return "job_" + hashlib.sha1(f"{acct_person_key(person)}|{lead}".encode()).hexdigest()[:12]


def _has_col(con, table, col):
    return any(r[1] == col for r in con.execute(f"PRAGMA table_info({table})"))


def _has_table(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


class _Stale(RuntimeError):
    """A row changed between the grouping pass and applying its decision."""


def _apply_tx(acct, reg, rows, ids, apply):
    """Run `apply(con)` in one IMMEDIATE transaction, only if every row in `ids` is still open, uncarded
    and has the person and work the pass saw (`rows`). False (nothing written) when any changed."""
    con = acct.connect(reg)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            for i in ids:
                cur = con.execute("SELECT person, what, status, card_id FROM obligations WHERE id=?", (i,)).fetchone()
                if cur is None or cur[2] != "open" or cur[3] is not None \
                        or _fp({"person": cur[0], "what": cur[1]}) != _fp(rows[i]):
                    raise _Stale(f"row {i} changed")
            apply(con)
        except _Stale:
            con.execute("ROLLBACK")
            return False
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
        return True
    finally:
        con.close()


def _list_promises(c, lead, members):
    """A group's card lists every promise it covers where a single card names its one promise."""
    from accountability import card_shape
    one = card_shape._obligation_line(lead)
    lines = ["You promised:"] + [f"- {r['what']}" + (f" (by {r['by_when']})" if r.get("by_when") else "")
                                 for r in [lead, *members] if r]
    return {**c, "summary": c["summary"].replace(one, "\n".join(lines), 1)}


_FINISHED = ("done", "delivered", "reply_offered")


def _finished_twin(acct, reg, row):
    """A done or delivered row for the same person and the same work (the register's own dedupe rule:
    exact person, same side, similar `what`, seen within the follow-up window of this row), or None.
    A row this closed as a twin is never one itself, or its window would roll on past the real work."""
    con = acct.connect(reg)
    try:
        pk, seen = acct.person_key(row["person"]), acct._last_seen(con, row["id"])
        marks = ",".join("?" * len(_FINISHED))
        for r in con.execute(f"SELECT * FROM obligations o WHERE status IN ({marks}) AND id<>? AND NOT EXISTS"
                             " (SELECT 1 FROM attach_log a WHERE a.obligation_id=o.id"
                             " AND a.method='finished_twin')", (*_FINISHED, row["id"])):
            if (acct._same_person(pk, r["person_key"]) and acct._same_side(row["direction"], r["direction"])
                    and acct.similarity(row["what"], r["what"]) >= acct.MATCH_RATIO
                    and abs(acct._last_seen(con, r["id"]) - seen) <= acct.FOLLOW_UP_WINDOW_S):
                return dict(r)
        return None
    finally:
        con.close()


def _close_finished_chase(ledger, adapter, acct, reg, row, now):
    """A reminder whose work is already finished on another row closes as done instead: an attach_log
    line names that row, and a pending card is retired. True when it closed the row."""
    twin = _finished_twin(acct, reg, row)
    if twin is None:
        return False
    con = acct.connect(reg)
    try:
        with con:
            con.execute("INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                        " VALUES (?,?,?,?,?,?)", (row["id"], "postcall", twin["id"], "finished_twin",
                                                  acct.similarity(row["what"], twin["what"]), int(now)))
    finally:
        con.close()
    acct.mark_done(row["id"], path=reg)
    cid = row.get("card_id")
    if cid and _riders(acct, reg, cid, row["id"], ("open", "offered", "declined")):
        return True             # other promises still ride on this card: it stays out for them
    if cid and adapter.request_answer(cid)[0] == "pending":
        _retire_once(ledger, f"retire-finished:{row['id']}", cid,
                     "Already done: the same work is finished on another item.")
    return True


def _repushes_by_card(ledger, adapter=None):
    """{card id: [{"payload", "state", "delivered"}, ...]} for this ledger's repush effects. `delivered`
    is when a confirmed one's push went out (epoch seconds). A deferred push (the backstop delivers it)
    or one found after a crash counts from the card's notified_at, read through the adapter; None while
    that is unknown, which holds the next repush."""
    from .ledger import _parse
    out = {}
    for e in ledger.effects():
        if e["kind"] == "repush":
            p = json.loads(e["payload_json"])
            at = None
            if e["state"] == "confirmed" and e["confirmed_at"]:
                at = _parse(e["confirmed_at"]).timestamp()
                if str(e["external_id"] or "").endswith("-deferred"):
                    sent = adapter.card_notified_at(p["request"]) if adapter is not None else None
                    at = max(at, sent) if sent is not None else None
            out.setdefault(p["request"], []).append({"payload": p, "state": e["state"], "delivered": at,
                                                     "created": _parse(e["created_at"]).timestamp()})
    return out


def _card_seq(repushed, rid):
    """The card's current generation: the highest repush seq that went out (0 = never re-pushed)."""
    return max((r["payload"]["seq"] for r in repushed.get(rid, []) if r["state"] == "confirmed"), default=0)


def _drop_answered_repushes(ledger):
    """A repush still held (planned) when its card got answered is dropped: sending it would clear that
    answer. The answer's ack was planned after the repush, in the same generation, so rowid order tells."""
    rows = ledger.effects()
    held = {}
    for n, e in enumerate(rows):
        if e["kind"] == "repush" and e["state"] == "planned":
            held[e["effect_id"]] = (n, json.loads(e["payload_json"])["request"])
    for eid, (n, rid) in held.items():
        if any(e["kind"] == "rack" and json.loads(e["payload_json"])["request"] == rid for e in rows[n + 1:]):
            ledger.obsolete(eid)


def _mark_repushes(ledger, adapter, acct, reg):
    """The register's last_reminded_at follows the last repush that went out. Re-made every pass, so a
    lost mark heals and never lets a second repush through early."""
    for rid, prior in _repushes_by_card(ledger, adapter).items():
        out = [r for r in prior if r["state"] == "confirmed" and r["delivered"]]
        if not out:
            continue
        last = max(out, key=lambda r: r["delivered"])
        row = acct.get(last["payload"]["obligation"], path=reg)
        if row and (row["last_reminded_at"] or 0) < int(last["delivered"]):
            acct.mark_reminded(row["id"], now=int(last["delivered"]), path=reg)


def apply_register_answers(ledger, adapter):
    """Shaw's answers on offer / reminder cards, each applied once: Yes hands the work to the seat
    (one dispatch carrying the obligation id), Not now declines; a reminder's Done / Drop it closes
    the row. A write-in changes nothing here (the card stays answered for a person to read). An
    answer that cannot be applied is returned as an error and never stops the others."""
    from accountability import ledger as acct
    reg = adapter.register_path
    # One ack per answer: a re-pushed card is a new generation whose answer is applied (and acked) anew.
    acked = {e["effect_id"] for e in ledger.effects() if e["kind"] == "rack"}
    repushed = _repushes_by_card(ledger)
    errors = []
    for e in ledger.effects():
        if e["kind"] not in ("offer", "remind") or e["state"] != "confirmed":
            continue
        rid = e["external_id"]
        seq = _card_seq(repushed, rid)
        if adapter.card_seq(rid) != seq:
            continue            # the card and this ledger disagree on its generation: settle first
        rack_id = f"rack:{rid}" + (f":s{seq}" if seq else "")
        if rack_id in acked:
            continue
        try:
            _apply_one(ledger, adapter, acct, reg, e, rack_id, seq)
        except Exception as err:
            errors.append(f"{e['effect_id']}: {err}")
    ledger.run_pending(adapter)
    return errors


def _apply_one(ledger, adapter, acct, reg, e, rack_id, seq):
    status, opt = adapter.request_answer(e["external_id"])
    oid, rid = json.loads(e["payload_json"])["obligation"], e["external_id"]
    if opt is None:
        # Shaw dismissed the card: the row is dropped. Only his explicit dismiss ("discarded"); an expired
        # or retired card never drops anything (gm msg_64eb5218).
        if status == "discarded":
            if (acct.get(oid, path=reg) or {}).get("status") in ("open", "offered"):
                acct.mark_dropped(oid, path=reg)
            for m in _riders(acct, reg, rid, oid):   # each rider on its own, whatever the lead became
                acct.mark_dropped(m, path=reg)
        return
    if e["kind"] == "offer":
        row = acct.get(oid, path=reg) or {}
        filed = json.loads(e["payload_json"]).get("filed") or {}
        key, action, item = _offer_dispatch(ledger, oid, row, rid, filed.get(oid))
        # A retry after a crash finds the decision this same card already made on this row, whatever the row says
        # now (it may have been rewritten again meanwhile): the rows are then handed or freed, never stuck (codex
        # #1030 r6). Card ids are unique per card; only prep sources repeat, and prep never comes here.
        prior = ledger.decided_by(rid, _recorded_keys(ledger, oid), f"rework:{oid}:")
        if prior is not None and prior != key:
            key, item = prior, None
            action = action or {"action": "assign", "seat": row.get("owning_agent") or "gm", "agent_work": "",
                                "route": False}
        if opt == 1:
            payload = json.loads(e["payload_json"])
            riders = _riders(acct, reg, rid, oid, ("offered", "declined"))
            members = [m for m in payload.get("members") or [] if acct.get(m, path=reg)]
            shown = {i: (filed.get(i) or {}).get("fp") for i in [oid, *members, *riders] if (filed.get(i) or {}).get("fp")}
            if not _uncovered(ledger, acct, reg, [oid], rid, shown):
                # An earlier dispatch already carries the work this card shows (a card filed before it was covered):
                # nothing is dispatched twice (issue #1027). Covered rows go back to handed; a rider no dispatch
                # carries, or a row edited since the card was filed, leaves the card, open with no card, and is
                # decided again on its own (never handed with nothing sent).
                edited = {i for i, f in shown.items() if f != _fp(acct.get(i, path=reg))}
                _hand_or_free(acct, reg, [oid, *riders], set(_uncovered(ledger, acct, reg, riders, rid, shown)) | edited)
                ledger.plan(Effect(rack_id, "rack", {"request": rid, **({"seq": seq} if seq else {})}), call_id=None)
                return
            if key is None:
                raise RuntimeError(f"offer {rid}: no undecided recorded item for {oid}; nothing dispatched")
            # A Yes on a re-pushed card that was "Not now" before, or on the row's new card after it was reopened by
            # hand: the earlier no gives way (a "Not now" is never a dispatch, codex #1030 r7).
            ledger._reopen_not_now(key, rid, any_card=True)
            if payload.get("deliverable"):
                # One job: the whole deliverable, with every promise it covers (and no other dispatch carries), as
                # the card showed them (a row edited since is freed below, #1030 r10), to the group's owner.
                def as_shown(i):
                    r = acct.get(i, path=reg) or {}
                    return {**r, "what": (filed.get(i) or {}).get("what") or r.get("what")}
                work = _job_work(as_shown(oid), [as_shown(m) for m in _uncovered(ledger, acct, reg, members, rid, shown)],
                                 payload["deliverable"])
                seat = row.get("owning_agent") or action["seat"]
                action = {**action, "seat": seat, "agent_work": work, "route": False}
            # Every row this dispatch carries, on the person and work it carries them (issue #1027): recorded in
            # the decision's own transaction, from the rows as they are now, before any of them is handed.
            carried = _uncovered(ledger, acct, reg, list(dict.fromkeys([oid, *members, *riders])), rid, shown)
            # On the work the card showed (a row edited since is then freed below and decided afresh, #1030 r9);
            # a card from before `filed` existed, or a rider attached later, on the row as it is now.
            cover = ({i: (filed.get(i) or {}).get("fp") or _fp(acct.get(i, path=reg)) for i in carried}, oid)
            if not (ledger._decide(key, {**action, "obligation": oid}, rid, item, cover=cover)
                    or (ledger._commitment(key) or {}).get("decision_src") == rid):
                raise RuntimeError(f"offer {rid}: {key} already decided elsewhere; nothing dispatched")
            # Handed: the lead (one already closed as done stays done) and the riders, declined ones too (a Yes on a
            # re-pushed card after an earlier Not now). A row whose work changed since this dispatch was decided (a
            # retry after a crash) is freed instead: the dispatch never carried its new work (codex #1030 r5).
            cov = ledger.coverage()
            moved = {i for i in (oid, *riders) if rid in (cov.get(i) or {}).get("fps", {}).values()
                     and _fp(acct.get(i, path=reg)) not in cov[i]["fps"]}
            _hand_or_free(acct, reg, [oid, *riders], moved)
        elif opt == 2:
            if key:
                ledger._decide(key, {"action": "not_now"}, rid)
            if (acct.get(oid, path=reg) or {}).get("status") in ("open", "offered"):
                acct.mark_declined(oid, path=reg)    # a lead already closed as done stays done
            for m in _riders(acct, reg, rid, oid):
                acct.mark_declined(m, path=reg)
        else:
            return
    else:
        if opt == 1:
            acct.mark_done(oid, path=reg)
        elif opt == 3:
            acct.mark_dropped(oid, path=reg)
        elif opt != 2:
            return
    ledger.plan(Effect(rack_id, "rack", {"request": rid, **({"seq": seq} if seq else {})}), call_id=None)


def _hand_or_free(acct, reg, ids, free):
    """Each still-undecided row of `ids` (open, offered or declined) is handed, or, when in `free`, leaves its card:
    open with no card, decided again on its own. A freed row's old grouping decision goes first, so a crash before
    the rows are written redoes both and never strands it under its old group (codex #1030 r4)."""
    state = _load_groups()
    if [i for i in free if state.pop(i, None) is not None]:
        _save_groups(state)
    for i in ids:
        if (acct.get(i, path=reg) or {}).get("status") not in ("open", "offered", "declined"):
            continue
        if i in free:
            acct._set(i, reg, status="open", card_id=None)
        else:
            acct.mark_handed(i, path=reg)


def _job_work(row, members, deliverable):
    """The whole job for its owner: the deliverable, then every promise it covers."""
    covers = [r["what"] for r in members if r]
    return deliverable + (f" (covers: {row.get('what')}; " + "; ".join(covers) + ")" if covers else "")


PREP_NOTE = (" Prep only, with no card to Shaw: keep it internal and reversible. Do not contact anyone or"
             " send anything as Shaw; report back when it is ready for him to look at.")


def prep_enabled() -> bool:
    return (os.environ.get("POSTCALL_PREP_DEFAULT") or "").strip() == "1"


def _prep_claim(ledger, acct, reg, rows, ids, deliverable, owner):
    """The frozen dispatch for a prep job, or None when the group must take the card path: there is no recorded
    item to dispatch on, or an offer card for any of its rows (as lead or rider) was ever planned or sent and not
    voided unsent (a card that may have reached Shaw is never doubled by a dispatch, codex prep r2). The key,
    seat, work and item are frozen here, so a retry decides exactly this commitment and nothing else."""
    lead = ids[0]
    rid = f"prep:{lead}"
    for e in ledger.effects():
        if e["kind"] != "offer" or e["state"] == "obsolete":
            continue
        p = json.loads(e["payload_json"])
        if p.get("obligation") in ids or set(p.get("members") or []) & set(ids):
            return None
    key, action, item = _offer_dispatch(ledger, lead, rows[lead], rid)
    if key is None:
        return None
    work = _job_work(rows[lead], [rows[m] for m in ids[1:]], deliverable) + PREP_NOTE
    return {"key": key, "seat": owner, "work": work, "item": item}


def _dispatch_prep(ledger, lead, d):
    """The one dispatch for a claimed prep job (its rows are already handed), on the frozen commitment: a
    retry finds its own decision ("prep:<lead>") and plans nothing new."""
    rid, c = f"prep:{lead}", d["claim"]
    fps = d.get("fps") or {}
    cover = ({i: fps.get(i) for i in [lead, *(d.get("members") or [])]}, lead)    # on the claimed work (#1027)
    if not (ledger._decide(c["key"], {"action": "assign", "seat": c["seat"], "agent_work": c["work"],
                                      "route": False, "obligation": lead}, rid, c["item"], cover=cover)
            or (ledger._commitment(c["key"]) or {}).get("decision_src") == rid):
        raise RuntimeError(f"prep {lead}: {c['key']} already decided elsewhere; nothing dispatched")
    d["prep"] = "dispatched"


def _claim_held(acct, reg, d):
    """Every row of the claim is handed to the claim's owner, uncarded, with the person and work it was
    claimed on: the hand-off transaction committed and nothing changed the job since."""
    for i in [d["lead"], *(d.get("members") or [])]:
        r = acct.get(i, path=reg)
        if r is None or r["status"] != "handed" or r.get("card_id") or r.get("owning_agent") != d["owner"] \
                or _fp(r) != (d.get("fps") or {}).get(i):
            return False
    return True


def _recover_prep(ledger, acct, reg):
    """Finish what a crash interrupted. A claim decided before the crash is marked dispatched; one whose rows are all
    still handed as claimed gets its dispatch; anything else gives its rows back and is decided again (never a
    dispatch for a job that changed, never rows left handed with nothing sent)."""
    state = _load_groups()
    changed = False
    for lead, d in list(state.items()):
        if d.get("lead") != lead or d.get("prep") != "claimed":
            continue
        ids = [lead, *(d.get("members") or [])]
        rows = [acct.get(i, path=reg) for i in ids]
        if (ledger._commitment(d["claim"]["key"]) or {}).get("decision_src") == f"prep:{lead}":
            d["prep"] = "dispatched"             # decided before the crash: its dispatch is in the effect log
        elif _claim_held(acct, reg, d):
            _dispatch_prep(ledger, lead, d)
        else:
            # Not dispatched, and the job is no longer exactly as claimed (the hand-off never committed, or a row
            # changed since): give every row still handed by this claim back (open, no card) in one transaction
            # and forget the claim, so the job is decided again from what the rows say now (codex prep r4).
            con = acct.connect(reg)
            try:
                with con:
                    for i in ids:
                        con.execute("UPDATE obligations SET status='open', updated_at=? WHERE id=? AND status='handed'"
                                    " AND card_id IS NULL AND owning_agent=?", (int(time.time()), i, d["owner"]))
                    # A row someone else re-handed meanwhile (another owner) is theirs now: never taken back,
                    # but gm hears it, since this claim's dispatch will never carry it (codex prep r5).
                    moved = [i for i in ids if con.execute(
                        "SELECT 1 FROM obligations WHERE id=? AND status='handed' AND card_id IS NULL"
                        " AND COALESCE(owning_agent,'')<>?", (i, d["owner"])).fetchone()]
            finally:
                con.close()
            if moved:
                ledger.plan(Effect(f"notice:prep-moved:{lead}", "notice", {
                    "to": "gm", "subject": f"postcall: prep job {lead} not sent; {len(moved)} row(s) handed elsewhere",
                    "body": f"The prep job '{d['deliverable']}' changed before its dispatch and was given back to be "
                            f"decided again. These rows were re-handed to another owner meanwhile and were left with "
                            f"them; nothing was sent for them from this job: {', '.join(moved)}"}), call_id=None)
            for m in d.get("members") or []:
                if (state.get(m) or {}).get("member_of") == lead:
                    state.pop(m)
            state.pop(lead)
        changed = True
    if changed:
        _save_groups(state)


def _remind_quietly(ledger, adapter, acct, reg, row, now, tz):
    """An overdue carded row never re-pushes, retitles or files a card (gm msg_cfa1b79f, as intake 3d40fed4).

    A card other live rows still ride on (rows not past their own date) gets one "Still open: <what>" note
    (no retitle, no notify). Otherwise the card retires quietly while it is still pending: an offer he never
    took is moot one reminder interval after its first overdue sighting (card retired first, the row dropped on a
    pass that sees it gone), so an offer filed after its date still gets time; an owed row's reminder card gives way to a tracking line ("they owe you" on the
    person's brief: open, no card, date kept; no reminder card is ever filed for it, a nudge is drafted next sweep); a declined row is his own
    move (only-you line). An answer on the card not applied here yet is left for apply_register_answers."""
    oid, cid = row["id"], row["card_id"]
    status, opt = adapter.request_answer(cid)
    if opt is not None and (cid not in _answered_cards(ledger) or adapter.card_has_new_answer(cid)):
        return                  # a Yes / Not now / write-in still to apply (or left for a person): never overwrite it
    today = acct._today(now, tz)
    # Only an offered rider keeps the card live; a declined or open one is no reason to keep it (#1043).
    riders = [r for r in (acct.get(x, path=reg) for x in _riders(acct, reg, cid, oid)) if r]
    if status == "pending" and any(not _past(r, today) for r in riders):
        ledger.plan(Effect(f"note-still-open:{oid}", "note", {
            "request": cid, "text": f"Still open: {' '.join(str(row['what']).split())}", "obligation": oid}),
            call_id=None)
        acct.mark_reminded(oid, now, path=reg)
        return
    for r in riders:
        if _past(r, today) and not r.get("last_reminded_at"):
            # First seen by another source, so no postcall reminder ever stamped it: its first overdue sighting
            # is now, and it holds the card one interval, never forever (#1043).
            acct.mark_reminded(r["id"], now, path=reg)
            r["last_reminded_at"] = int(now)
    if any(_past(r, today) and _in_grace(r, now) for r in riders):
        acct.mark_reminded(oid, now, path=reg)      # a rider past its date but still inside its interval holds it
        return
    if row["status"] == "offered" and row["direction"] == "owed":
        acct._set(oid, reg, status="open", card_id=None)     # no card ever again: the brief line, date kept
        reason = "Tracked on the person's brief."
    elif row["status"] == "offered" and not row["last_reminded_at"]:
        acct.mark_reminded(oid, now, path=reg)     # first overdue sighting: he still gets the interval to answer
        return
    elif row["status"] == "offered" and status == "pending":
        # Retire first; the row drops on a later pass that sees the card gone, so an answer that lands before
        # the retire (or while a failed retire waits) is still applied to a live row.
        _retire_overdue(ledger, acct, reg, row, cid, now)
        return
    elif row["status"] == "offered":
        if status in _CARD_GONE:
            acct.mark_dropped(oid, path=reg)
        return                  # "missing" (an unreadable store) or anything else unknown: hold, never drop
    else:
        _track_only_you(acct, reg, oid, now)
        acct.mark_reminded(oid, now, path=reg)
        reason = "Tracked on the person's brief."
    if status == "pending":
        _retire_once(ledger, f"retire-overdue:{cid}", cid, reason)


# Card states that can never be answered again: a moot row on one drops. Anything else (missing) holds.
_CARD_GONE = ("retired", "expired", "discarded", "resolved_elsewhere")


def _past(r, today):
    """Past its by-when on reminders_due's own cut-off (None is never past)."""
    return bool(r.get("by_when")) and r["by_when"] < today


def _in_grace(r, now):
    """An offered row past its date still inside its interval after its first overdue sighting."""
    from accountability import ledger as acct
    return r["status"] == "offered" and (not r.get("last_reminded_at")
                                         or r["last_reminded_at"] > now - acct.REMINDER_EVERY_S)


NUDGES_PER_SWEEP = 5


def _draft_nudge(acct, reg, row, now):
    """Draft the row's nudge (nudge.py) and stamp the reminder once there is a draft or no tries are left."""
    if nudge.ensure_draft(acct, reg, row, now) is not None \
            or (nudge.get(acct, reg, row["id"]) or {}).get("attempts", 0) >= nudge.MAX_ATTEMPTS:
        acct.mark_reminded(row["id"], now, path=reg)


RETIRE_TRIES = 3     # retires planned for one moot card; after that the failed ones wait on the daily alarm


def _retire_overdue(ledger, acct, reg, row, cid, now):
    """Plan the moot card's quiet retire. One that ended failed (or obsolete) is planned again one reminder interval
    after the last try, up to RETIRE_TRIES, so the row is never left offered on a live card for good (#1043)."""
    tries = [e for e in ledger.effects() if e["kind"] == "retire"
             and json.loads(e["payload_json"]).get("questionnaire") == cid]
    if not tries:
        _retire_once(ledger, f"retire-overdue:{cid}", cid, "Its date has passed.")
        return
    if len(tries) >= RETIRE_TRIES or any(e["state"] not in ("failed", "obsolete") for e in tries):
        return              # one still on its way, or out of tries: failed_effects puts them on the alarm
    # Timed from when each try was planned: its attempts run on the next few sweeps (minutes), the interval is days.
    if now - max(ledger_parse(e["created_at"]).timestamp() for e in tries) < acct.REMINDER_EVERY_S:
        return
    ledger.plan(Effect(f"retire-overdue:{cid}:r{len(tries) + 1}", "retire",
                       {"questionnaire": cid, "reason": "Its date has passed."}), call_id=None)


def _retire_once(ledger, eid, cid, reason):
    """Plan a quiet retire of card `cid` unless this ledger already has one for it (one per card)."""
    if any(e["kind"] == "retire" and json.loads(e["payload_json"]).get("questionnaire") == cid
           for e in ledger.effects()):
        return
    ledger.plan(Effect(eid, "retire", {"questionnaire": cid, "reason": reason}), call_id=None)


def _track_only_you(acct, reg, oid, now):
    """His own move past its date: the person's brief lists it with the only-you items (as intake 3d40fed4)."""
    con = acct.connect(reg)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS person_row_class (obligation_id TEXT PRIMARY KEY,"
                        " only_you INTEGER NOT NULL, source TEXT NOT NULL, at INTEGER NOT NULL)")
            con.execute("INSERT OR REPLACE INTO person_row_class (obligation_id, only_you, source, at)"
                        " VALUES (?,1,'reminder',?)", (oid, int(now)))
    finally:
        con.close()


def _riders(acct, reg, rid, oid, statuses=("offered",)):
    """Other rows riding on this offer card (a group's members, a restatement attached to it) in `statuses`."""
    con = acct.connect(reg)
    try:
        marks = ",".join("?" * len(statuses))
        return [r[0] for r in con.execute(f"SELECT id FROM obligations WHERE card_id=? AND id<>?"
                                          f" AND status IN ({marks})", (rid, oid, *statuses))]
    finally:
        con.close()


def _recorded_keys(ledger, oid):
    """The commitment keys recorded for one register row (its items' dispatch keys)."""
    return [k for k in ((json.loads(e["payload_json"]).get("dispatch") or {}).get("key") for e in ledger.effects()
                        if e["kind"] == "obligation" and e["state"] == "confirmed" and e["external_id"] == oid) if k]


def _offer_dispatch(ledger, oid, row, rid, filed=None):
    """(commitment key, assign action, item) for the offer Shaw answered: the recorded item whose
    offer IS the row's offer; else the row's own offer (one another source added) to its owning
    agent, on the row's first undecided item from this ledger. `filed` = the row's {fp, what} as the answered
    card showed it (None: the row as it is now)."""
    fp, what = ((filed or {}).get("fp") or _fp(row)), ((filed or {}).get("what") or row.get("what"))
    effs = [e for e in ledger.effects() if e["kind"] == "obligation" and e["state"] == "confirmed"
            and e["external_id"] == oid]
    payloads = [json.loads(e["payload_json"]) for e in effs]
    def undecided(key):
        c = ledger._commitment(key) or {}
        # A "Not now" from any card of this row leaves its commitment open to a later Yes (codex #1030 r7).
        return c.get("decision") in (None, "not_now") or c.get("decision_src") == rid

    # The work Shaw said yes to: the recorded item whose offer IS the row's offer.
    work = next(((p["dispatch"]["seat"], p["dispatch"]["agent_work"], p["dispatch"].get("route"))
                 for p in payloads if p.get("offer") and p["offer"] == row.get("offer")
                 and (p.get("dispatch") or {}).get("seat") and p["dispatch"].get("agent_work")), None)
    if work is None:            # another source added the offer: its own words, to its owning agent
        seat = row.get("owning_agent") or "gm"
        work = (seat, row.get("offer") or row.get("what"), seat == "gm")
    # The row's owner as it stands now (owners.route, or a hand re-route) wins over the seat frozen when
    # the call was recorded, when it is a live seat other than gm (gm msg_64eb5218).
    owner = row.get("owning_agent")
    if owner and owner not in ("gm", work[0]) and seats.is_live(owner):
        work = (owner, work[1], False)
    # ...decided on the first item of this row that is still undecided (a linked restatement is not).
    matched = [p for p in payloads if p.get("offer") and p["offer"] == row.get("offer")]
    ordered = matched + [p for p in payloads if p not in matched]
    # A row a dispatch covered and whose work was rewritten since (issue #1027): never one of its recorded
    # commitments (the old job used them, or they carry the old wording). The new work gets a fresh commitment,
    # one per (row, work), carrying the work as the row says it now; a retry finds it again, and a second answer on
    # the same work finds it decided.
    base = next(((p.get("dispatch") or {}) for p in ordered if (p.get("dispatch") or {}).get("key")), None)
    rework = f"rework:{oid}:" + hashlib.sha1((fp or "").encode()).hexdigest()[:12]
    # Dispatched before on other work than it says now: rewritten after its dispatch (even one with this same
    # source: prep:<lead> repeats), or while it sat on its own card.
    cov = ledger.coverage().get(oid)
    moved = bool(cov) and fp not in cov["fps"]
    if base and (ledger.known(rework) or moved):
        if ledger.rework_commitment(rework, base["key"]) and undecided(rework):
            return rework, {"action": "assign", "seat": work[0], "agent_work": what or work[1],
                            "route": work[2]}, base.get("item")
        return None, None, None
    assign = {"action": "assign", "seat": work[0], "agent_work": work[1], "route": work[2]}
    for p in ordered:
        d = p.get("dispatch") or {}
        if d.get("key") and undecided(d["key"]):
            return d["key"], assign, d.get("item")
    return None, None, None


def results_due(ledger, now):
    """Plan the one-per-card gm results notice where it is due (design §6). Returns the planned ids."""
    return ledger.results_due(now)


RETIRE_AFTER = dt.timedelta(days=14)


def retire_stale(ledger, adapter, now):
    """Retire every filed card still pending 14 days after its Decide-by, reason "no answer" (gm
    ruling §9.6). Its undecided items become `unreviewed`; nothing is created from them. Returns the
    newly planned retire ids."""
    now = ledger_parse(now)
    planned = []
    have = {e["effect_id"] for e in ledger.effects() if e["kind"] in ("retire", "qack")}
    for e in ledger.effects():
        if e["kind"] != "card" or e["state"] != "confirmed" or not e["external_id"]:
            continue
        eid = f"retire:{e['effect_id']}"
        decide_by = json.loads(e["payload_json"]).get("decide_by")
        if eid in have or f"qack:{e['effect_id']}" in have or not decide_by:
            continue
        if now < ledger_parse(decide_by) + RETIRE_AFTER:
            continue
        status, _ = adapter.card_answers(e["external_id"])
        if status != "pending":
            continue
        ledger.plan_retire(e["effect_id"], Effect(eid, "retire", {"questionnaire": e["external_id"],
                                                                   "reason": "no answer", "card": e["effect_id"]}),
                           call_id=e["call_id"])
        planned.append(eid)
    ledger.run_pending(adapter)
    return planned


def collect_replies(ledger, msg_db):
    """Record one result per dispatched commitment from the first reply addressed to postcall-dev whose
    subject carries `[postcall dispatch:<cmt>]` (design §6). Read-only on the message DB. Returns how
    many results were recorded."""
    import sqlite3
    pending = ledger.dispatched_without_result()
    if not pending or not msg_db or not os.path.exists(msg_db):
        return 0
    recorded = 0
    with sqlite3.connect(f"file:{msg_db}?mode=ro", uri=True) as c:
        for cmt in pending:
            try:
                row = c.execute("SELECT body FROM messages WHERE to_agent='postcall-dev' AND from_agent != "
                                "'postcall-dev' AND instr(subject, ?) > 0 ORDER BY created_at, rowid LIMIT 1",
                                (f"[postcall dispatch:{cmt}]",)).fetchone()
            except sqlite3.OperationalError:
                return recorded
            if row:
                ledger.record_result(cmt, row[0] or "")
                recorded += 1
    return recorded


def _for_prompt(existing):
    return [{"occ": o["key"], "owner": o["owner"], "action": o["text"], "quote": o["quote"]} for o in existing]


def _overlaps(a, b):
    return bool(a and b) and a[0] < b[1] and b[0] < a[1]


def _same_fields(item, old):
    f = item.fields
    return (item.owner == old["owner"]
            and (f.get("action_type") or "").strip().lower() == (old["action_type"] or "")
            and (f.get("operation") or "").strip().lower() == (old["operation"] or "")
            and dedupe.norm(f.get("deliverable")) == (old["deliverable"] or ""))


def _claim(item):
    occ = item.fields.get("same_as_occ")
    return occ if isinstance(occ, str) else None


def _likeliest(item, overlapping, restated):
    """The overlapping occurrence this item most likely restates: not one this extraction already
    restated exactly, then the most equal fields (deliverable first)."""
    f = item.fields
    mine = (dedupe.norm(f.get("deliverable")), (f.get("operation") or "").strip().lower(),
            (f.get("action_type") or "").strip().lower())

    def score(x):
        return (x["key"] not in restated, x["deliverable"] == mine[0], x["operation"] == mine[1],
                x["action_type"] == mine[2])
    return max(overlapping, key=score, default=None)


def _reconcile(ledger, call, pairs, existing):
    """The (item, card item) pairs still to ask, after re-extraction reconciliation (design §5 steps 1-3).

    1. Each earlier occurrence's quote text is relocated in the new transcript (no raw offsets).
    2. `same_as_occ` is accepted only with equal owner / action_type / operation / deliverable, an
       overlapping span (or equal quote) and a one-to-one claim; it is then recorded, never asked.
    3. A failed claim, or the same owner on an overlapping span, is asked with ⚠ and `Same as`.
    Nothing is merged on a guess."""
    old = {o["key"]: {**o, "span": extract.locate_quote(o["quote"], call.transcript) if o["quote"] else None}
           for o in existing}
    claimed = [_claim(it) for it, _ in pairs]
    claims = {}
    for n, (_, ci) in enumerate(pairs):
        for occ in {claimed[n], ci.key} & old.keys():
            claims.setdefault(occ, set()).add(n)
    restated = {ci.key for _, ci in pairs if ci.key in old}
    out = []
    for n, (it, ci) in enumerate(pairs):
        if ledger.known(ci.key):
            continue
        o = old.get(claimed[n])
        if (o and claims[o["key"]] == {n} and _same_fields(it, o)
                and (_overlaps(it.span, o["span"]) or dedupe.norm(it.quote) == dedupe.norm(o["quote"]))):
            ident = dedupe.identity(it, ci, call)
            ledger.link(ci.key, o["cmt"], call_id=call.call_id, meta=ident)
            if ident["due_ts"] and ident["due_ts"] != ledger.due_of(o["cmt"]):
                ledger.record_due_change(o["cmt"], ident["due_ts"], ident["due_source"], call.call_id,
                                         ident["task_due_ts"])
            continue
        target = o or _likeliest(it, [x for x in old.values() if x["owner"] == it.owner
                                      and _overlaps(it.span, x["span"])], restated)
        if target:
            ci = replace(ci, uncertain_match={"cmt": target["cmt"], "text": target["text"],
                                              "date": target["first_call_date"]})
        out.append((it, ci))
    return out


def _source_key(call, quote, fields=None):
    """Occurrence identity (design §5): the call, who committed, the normalized quote and what was
    committed to, so two commitments inside one quote (different deliverable / action_type /
    operation) stay two."""
    f = fields or {}
    parts = [call.call_id, (f.get("owner") or "").strip().lower(), extract._normalized_with_map(quote)[0],
             extract._normalized_with_map(f.get("deliverable") or "")[0],
             (f.get("action_type") or "").strip().lower(), (f.get("operation") or "").strip().lower()]
    return "src_" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _calendar_path():
    return os.environ.get("POSTCALL_CALENDAR_FILE") or os.path.expanduser("~/.orchestra/state/calendar/shaw.ics")


def _shaw_emails():
    return {e.strip().lower() for e in (os.environ.get("POSTCALL_SHAW_EMAILS") or "").split(",") if e.strip()}


def _card_context(call, card_items, roster):
    tz, label, _ = deadlines.zone_at_call(call.created_at, sources.shaw_location())
    with_ = participants.with_line(roster)
    if with_ == ["unidentified"]:
        # Nothing known from the calendar: name participants from the transcript only, unverified.
        named = sorted({it.counterpart for it in card_items
                        if it.owner == "participant" and it.counterpart != "unidentified"})
        with_ = [f"{n} (unverified)" for n in named] or ["unidentified"]
    return {"tz": tz, "tz_label": label, "call_start": call.created_at, "call_end": sources.call_end(call),
            "participants": with_}


def _card_items(call, items, location, *, roster, events):
    tz, label, assumed = deadlines.zone_at_call(call.created_at, location)
    out = []
    for it in items:
        f = it.fields
        due = deadlines.resolve(f.get("timeframe"), call.created_at, tz, zone_assumed=label if assumed else None)
        # "unknown", not "ambiguous": an ambiguous phrase is terminal and never re-guessed (design §3).
        if due.due_ts is None and due.due_source.startswith("unknown") and _NEXT_CALL.search(f.get("timeframe") or ""):
            due = participants.next_call_due(f.get("counterpart") or "", roster, events, (), sources.call_end(call), tz) or due
        counterpart = f.get("counterpart") or "unidentified"
        # Assign is offered only for agent work with a live, resolved seat (design §6 seat resolution).
        work = (f.get("agent_work") or "").strip() if f.get("agent_takeable") is True else ""
        seat = seats.resolve(counterpart) if work else None
        # No client-contact seat: still offer the draft, to gm to route; sending stays Shaw's (gm msg_feff515d).
        route = bool(work) and seat is None
        seat = seat or ("gm" if work else None)
        out.append(card.CardItem(
            key=_source_key(call, it.quote, f), owner=it.owner, text=f.get("commitment_text") or it.quote,
            counterpart=counterpart, due=due, quote=it.quote, citation=it.citation,
            trust=it.trust, seat=seat, agent_work=work if seat else None, route=route,
            chase_date=deadlines.chase_date(due.due_ts, call.created_at, tz) if it.owner == "participant" else None))
    return out


def apply_submitted(ledger, adapter):
    """Apply Shaw's answers for every filed card that is submitted and not yet acked, then qack it
    (design §4). The ledger's first-applied-wins decision makes a repeat harmless."""
    done = {e["effect_id"][len("qack:"):] for e in ledger.effects() if e["kind"] == "qack"}
    for e in ledger.effects():
        if e["kind"] != "card" or e["state"] != "confirmed" or e["effect_id"] in done:
            continue
        status, answers = adapter.card_answers(e["external_id"])
        if status not in ("submitted", "resumed"):
            continue
        ledger.apply_answers(e["effect_id"], status=status, answers=answers)
        ledger.plan(Effect(f"qack:{e['effect_id']}", "qack", {"questionnaire": e["external_id"]}),
                    call_id=e["call_id"])
    ledger.run_pending(adapter)


# --- which voice is Shaw (SPEC_which-voice-recovery.md) -----------------------------------------------

def plan_voice_questions(ledger, calls):
    """One questionnaire for every call (oldest first) whose first ingest failed on attribution and was
    never asked about at this transcript: one menu question per call. Returns the call ids asked about."""
    from accountability import card_shape

    from . import voices
    tz = _owner_tz()
    rows = []
    for call in calls:
        if not ledger.voice_eligible(call.call_id, call.content_hash) or ledger.voice_request(call.call_id, call.content_hash):
            continue
        row = ledger.call_row(call.call_id) or {}
        candidates = row.get("candidates") or 0
        when = card_shape.when_label(_epoch(call.created_at), tz) if call.created_at else "time unknown"
        q, options, all_labels = voices.question(call, candidates, when)
        rows.append({"call_id": call.call_id, "content_hash": call.content_hash, "title": call.title,
                     "question": q, "options": options, "all_labels": all_labels, "candidates": candidates})
    if not rows:
        return []
    key = hashlib.sha1(json.dumps(sorted((r["call_id"], r["content_hash"]) for r in rows)).encode()).hexdigest()[:8]
    effect = Effect(f"voiceq:{rows[0]['call_id']}:{key}", "voiceq", {"calls": [r["call_id"] for r in rows]})
    return [r["call_id"] for r in ledger.plan_voice_batch(effect, rows)]


def apply_voice_answers(ledger, adapter):
    """Shaw's answers on submitted voice questionnaires, each applied once, before calls are processed:
    an answered call goes back to pending with his labels as its voice set. A blank or unreadable answer,
    a changed transcript, or a call that went through meanwhile is recorded and never applied. Errors
    land on the request row (last_error) for the daily alarm, and the questionnaire is acked only when
    every question was dealt with."""
    from . import voices
    done = {e["effect_id"][len("qack:"):] for e in ledger.effects() if e["kind"] == "qack"}
    have = {e["effect_id"] for e in ledger.effects()}
    for e in ledger.effects():
        if e["kind"] != "voiceq" or e["state"] != "confirmed" or e["effect_id"] in done:
            continue
        ledger.voice_heal(e["effect_id"], e["external_id"])
        rows = ledger.voice_rows(e["effect_id"])
        try:
            status, answers = adapter.voice_answers(e["external_id"])
        except Exception as err:
            for r in rows:
                if r["state"] == "sent":
                    ledger.voice_error(r["call_id"], r["content_hash"], f"read: {err!r}")
            continue
        if status not in ("submitted", "resumed"):
            if status == "pending" and rows and all(r["state"] in ("obsolete", "stale") for r in rows):
                rid = f"retire:{e['effect_id']}"
                if rid not in have:
                    ledger.plan(Effect(rid, "retire", {"questionnaire": e["external_id"],
                                                       "reason": "no longer needed"}), call_id=None)
            continue
        qack = Effect(f"qack:{e['effect_id']}", "qack", {"questionnaire": e["external_id"]})
        clean = True
        for r in rows:
            if r["state"] != "sent":
                continue
            try:
                current = (ledger.call_row(r["call_id"]) or {}).get("content_hash")
                a = answers.get(r["q_n"]) or {}
                if current != r["content_hash"]:
                    ledger.set_voice_state(r["call_id"], r["content_hash"], "stale")
                elif not ledger.voice_eligible(r["call_id"], r["content_hash"]):
                    ledger.set_voice_state(r["call_id"], r["content_hash"], "obsolete")
                elif not a.get("option_n") and not (a.get("answer_text") or "").strip():
                    ledger.set_voice_state(r["call_id"], r["content_hash"], "unanswered")
                elif str(a.get("option_n") or "").strip() in ("", str(len(json.loads(r["options_json"])) + 1)) \
                        and voices.answer_intent(a.get("answer_text")):
                    # (no pick, or the write-in box: a menu pick always wins)
                    # "disregard" closes the question with no voice; "I labelled it in Pocket" waits for
                    # the re-pulled transcript, which the edit marker then lets through (#918).
                    state = {"dismiss": "dismissed", "pocket": "pocket_labeled"}[voices.answer_intent(a.get("answer_text"))]
                    ledger.set_voice_state(r["call_id"], r["content_hash"], state)
                else:
                    labels = voices.parse_answer(a.get("option_n"), a.get("answer_text"),
                                                 json.loads(r["options_json"]), json.loads(r["all_labels_json"]))
                    if labels is None:
                        ledger.set_voice_state(r["call_id"], r["content_hash"], "unresolved",
                                               error=f"answer not understood: {a!r}"[:500])
                    else:
                        ledger.apply_voice(r["call_id"], r["content_hash"], labels)
            except Exception as err:
                clean = False
                ledger.voice_error(r["call_id"], r["content_hash"], f"apply: {err!r}")
        if clean:
            ledger.plan(qack, call_id=None)
    ledger.run_pending(adapter)


ALARM_HOUR = 8


def alarm(ledger, now=None):
    """Once a day, at the first sweep after 08:00 on Shaw's clock: one mail to postcall-dev and one line to
    gm listing what needs a hand. It covers failed calls nobody is asking about, voice answers that could
    not be applied, recovered calls that failed again, and effects that failed since the last alarm.
    Silent when there is nothing. Returns the notice ids planned."""
    from zoneinfo import ZoneInfo
    now = time.time() if now is None else now
    local = dt.datetime.fromtimestamp(now, ZoneInfo(_owner_tz()))
    if local.hour < ALARM_HOUR:
        return []
    day = local.date().isoformat()
    ids = [f"notice:alarm:{day}:postcall-dev", f"notice:alarm:{day}:gm"]
    have = {e["effect_id"] for e in ledger.effects()}
    if all(i in have for i in ids):
        return []
    lines = []
    asked = {(r["call_id"], r["content_hash"]): r for r in ledger.voice_rows()}
    for cid in ledger.calls_with_status("failed_final"):
        row = ledger.call_row(cid) or {}
        req = asked.get((cid, row.get("content_hash")))
        if req and req["state"] == "applied":
            lines.append(f"{cid}: answered which voice, then failed again: {row.get('last_error')}")
        elif req and req["state"] == "dismissed":
            continue                    # Shaw said disregard: nothing to chase
        elif req and req["state"] == "pocket_labeled":
            if req["updated_at"] < (dt.datetime.fromtimestamp(now, dt.timezone.utc)
                                    - dt.timedelta(hours=24)).isoformat(timespec="seconds"):
                lines.append(f"{cid}: Shaw said it was labelled in Pocket, but no new transcript arrived in 24 h")
        elif not req or req["state"] not in ("planned", "sent"):
            lines.append(f"{cid}: failed_final ({row.get('error_kind') or 'unknown'}), nobody asked: "
                         f"{(row.get('last_error') or '')[:160]}")
    stuck_before = (dt.datetime.fromtimestamp(now, dt.timezone.utc) - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    for r in asked.values():
        if r["state"] == "planned" and r["created_at"] < stuck_before:
            lines.append(f"{r['call_id']}: voice question planned over 24 h ago and still not sent")
        elif r["state"] in ("unresolved", "unanswered", "applied_empty"):
            lines.append(f"{r['call_id']}: voice answer {r['state']}: {(r['last_error'] or '')[:160]}")
        elif r["state"] == "sent" and r["last_error"]:
            lines.append(f"{r['call_id']}: voice answer not applied: {r['last_error'][:160]}")
    seen_dropped = set(json.loads(_meta_get(ledger, "alarm_dropped_calls") or "[]"))
    dropped = [cid for cid in ledger.calls_with_status("no_card")
               if (ledger.call_row(cid) or {}).get("error_kind") == "dropped" and cid not in seen_dropped]
    lines += [f"{cid}: no card, every item dropped (a quote two voices said, or a speaker conflict): "
              f"{(ledger.call_row(cid) or {}).get('last_error')}" for cid in dropped]
    reported = set(json.loads(_meta_get(ledger, "alarm_failed_effects") or "[]"))
    fresh = [f for f in ledger.failed_effects() if f["effect_id"] not in reported]
    lines += [f"effect {f['effect_id']} failed ({f['kind']}): {(f['error'] or '')[:160]}" for f in fresh]
    if not lines:
        return []
    body = "Post-call items that need a hand (daily check):\n" + "\n".join(f"- {l}" for l in lines)
    notices = ((ids[0], "postcall-dev", f"postcall alarm {day}: {len(lines)} item(s)", body),
               (ids[1], "gm", f"postcall: {len(lines)} need a hand", "\n".join(lines[:10])))
    # Both intents and the reported-effects marker in one transaction (codex #911 r1): a crash can never
    # leave one notice planned and the other missing for the day. plan() ignores an id already there.
    import sqlite3
    with sqlite3.connect(ledger.path, timeout=30) as c:
        for eid, to, subject, text in notices:
            ledger.plan(Effect(eid, "notice", {"to": to, "subject": subject, "body": text}), call_id=None, conn=c)
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        c.execute("INSERT INTO meta(k, v) VALUES('alarm_failed_effects', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                  (json.dumps(sorted(reported | {f["effect_id"] for f in fresh})),))
        c.execute("INSERT INTO meta(k, v) VALUES('alarm_dropped_calls', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                  (json.dumps(sorted(seen_dropped | set(dropped))),))
    return ids


def _meta_get(ledger, k):
    import sqlite3
    with sqlite3.connect(ledger.path, timeout=30) as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else None

