"""Fill the stakes flags a rule cannot see: money at stake (+ amount), who is blocked, FYI, nudge,
and the relationship of an untagged counterpart. One Jev call per row (typed questions, ~0.1 s);
Jev reads the row's evidence in-process and only its answers are stored. Never Claude.

Rows: the owner's live rows (open / offered / delivered / reply_offered) not yet extracted, newest
first. Idempotent: `stakes.extracted_at` marks a done row; new evidence later does not re-ask
(a nudge on a NEW sighting is the intake cycle's job when it records the sighting).
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

try:
    from . import ledger, stakes
except ImportError:  # run as a script
    import ledger, stakes  # type: ignore

YES = 0.7            # noul threshold
EXCERPT_CAP = 1500   # chars of evidence Jev sees per row (latest last)

QUESTIONS: Dict[str, Any] = {
    "fyi": {"type": "noul",
            "instructions": ("`task` is something the owner supposedly has to do; `evidence` is where it came "
                             "from. Is it really only FYI: a receipt, newsletter, automated notice or "
                             "announcement with nothing for the owner to do or answer?"),
            "criteria": {"true": "only FYI, nothing to do", "false": "the owner has something to do or answer"}},
    "nudge": {"type": "noul",
              "instructions": ("Is the latest message in `evidence` a follow-up or reminder chasing the owner "
                               "about something already asked earlier (\"any update?\", \"just checking\", "
                               "\"did you see my message\")?"),
              "criteria": {"true": "yes, they are following up", "false": "no, a first ask or no chasing"}},
    "money": {"type": "noul",
              "instructions": ("Is money at stake in `task`: a payment, invoice, price, quote, fee, deposit, "
                               "loan or deal value?"),
              "criteria": {"true": "money is involved", "false": "no money involved"}},
    "money_kind": {"type": "choice",
                   "instructions": ("If money is at stake in `task`, whose money is it? Revenue = money coming to the "
                                    "owner (his invoice, fee, retainer, commission, a payment owed to him, a deal he "
                                    "earns on). Cost = money the owner pays. A price, budget, rent, threshold or "
                                    "figure only mentioned, with no money changing hands with the owner, is a mention."),
                   "criteria": {"revenue": "money comes to the owner", "cost": "the owner pays",
                                "price_mention": "a figure mentioned, not the owner's money"}},
    "blocked": {"type": "choice",
                "instructions": ("Is someone waiting on the owner and unable to move until he acts on `task`?"),
                "criteria": {"person": "a person is waiting on him to proceed",
                             "agent": "an AI agent or automated job is waiting on him",
                             "none": "nobody is blocked"}},
}
REL_QUESTION = {"relationship": {
    "type": "choice",
    "instructions": ("From `evidence`, what is `person` to the owner (a founder who runs a data/marketing "
                     "agency)?"),
    "criteria": {"client": "a paying client or a client's staff", "prospect": "a possible client being pitched",
                 "partner": "a business partner, collaborator or referrer", "team": "works for the owner",
                 "vendor": "sells the owner a service or product", "personal": "family or friend",
                 "other": "cannot tell"}}}

_CUR = [("USD", r"(?:US\$|USD|\$) ?(\d[\d,]*(?:\.\d+)?)(?: ?(k|K|mil)\b)?"),
        ("MXN", r"(\d[\d,]*(?:\.\d+)?)(?: ?(k|K|mil)\b)? ?(?:MXN|pesos|mxn)"),
        ("EUR", r"(?:€|EUR) ?(\d[\d,]*(?:\.\d+)?)(?: ?(k|K)\b)?")]


def money_amount(text: str) -> Optional[Dict[str, Any]]:
    """The largest explicit amount in the text, with its currency; None when no amount is written."""
    best = None
    for cur, pat in _CUR:
        for m in re.finditer(pat, text or ""):
            try:
                v = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if (m.group(2) or "").lower() in ("k", "mil"):
                v *= 1000
            if v > 0 and (best is None or v > best["amount"]):
                best = {"amount": v, "currency": cur}
    return best


def _state(row: Dict[str, Any], ev: List[Dict[str, Any]]) -> Dict[str, Any]:
    lines, total = [], 0
    for e in reversed(ev):                      # newest first until the cap, then back in order
        line = f"{e.get('sender') or ''}: {(e.get('excerpt') or '').strip()}"
        if total + len(line) > EXCERPT_CAP and lines:
            break
        lines.append(line[:EXCERPT_CAP])
        total += len(line)
    return {"task": row["what"], "person": row["person"], "evidence": "\n".join(reversed(lines))}


def _money_kind(a: Dict[str, Any]) -> Optional[str]:
    """Jev's money_kind when it is one of MONEY_KINDS at YES confidence; any other shape is undecided,
    never an error that throws away the row's other flags."""
    k = a.get("money_kind") if isinstance(a, dict) else None
    if not isinstance(k, dict) or k.get("choice") not in stakes.MONEY_KINDS:
        return None
    try:
        return k["choice"] if float(k.get("confidence") or 0) >= YES else None
    except (TypeError, ValueError):
        return None


def extract_row(row: Dict[str, Any], ev: List[Dict[str, Any]], decide: Callable,
                *, ask_relationship: bool) -> Dict[str, Any]:
    qs = dict(QUESTIONS)
    if ask_relationship:
        qs.update(REL_QUESTION)
    a = decide(_state(row, ev), qs)["answers"]
    out: Dict[str, Any] = {
        "fyi": 1 if a["fyi"]["noul"] >= YES else 0,
        "nudge": 1 if a["nudge"]["noul"] >= YES else 0,
        "blocked": a["blocked"]["choice"] if a["blocked"].get("confidence", 0) >= YES else "none",
    }
    if out["blocked"] not in ("person", "agent"):
        out["blocked"] = "none"
    if a["money"]["noul"] >= YES:
        amt = money_amount(row["what"] + "\n" + "\n".join(e.get("excerpt") or "" for e in ev))
        out["money_note"] = "money involved"
        kind = _money_kind(a)
        if kind:
            out["money_kind"] = kind
        if amt:
            out["money_amount"], out["money_currency"] = amt["amount"], amt["currency"]
    if ask_relationship:
        r = a["relationship"]
        if r.get("choice") in stakes.RELATIONSHIPS and r.get("confidence", 0) >= YES:
            out["_relationship"] = r["choice"]
    return out


def run(decide: Callable, *, now: Optional[int] = None, path: Optional[str] = None,
        limit: Optional[int] = None, people: Optional[List[Dict[str, Any]]] = None) -> Dict[str, int]:
    now = int(now if now is not None else time.time())
    people = stakes._people_live() if people is None else people
    con = stakes.connect(path)
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT o.* FROM obligations o LEFT JOIN stakes s ON s.obligation_id=o.id"
            f" WHERE o.status IN ({','.join('?' * len(stakes.YOURS_STATUSES))})"
            " AND (s.extracted_at IS NULL) ORDER BY o.updated_at DESC", stakes.YOURS_STATUSES)]
        cached = {k for (k,) in con.execute("SELECT person_key FROM relationship_cache")}
    finally:
        con.close()
    counts = {"rows": 0, "fyi": 0, "nudge": 0, "money": 0, "blocked": 0, "relationship_guessed": 0, "errors": 0}
    for row in rows[:limit] if limit else rows:
        key = ledger.person_key(row["person"])
        tagged = stakes.relationship_for(row["person"], row["kind"], people)["source"] in ("people_db", "kind")
        ask_rel = (not tagged and key not in cached and row["person"] != ledger.UNKNOWN_PERSON)
        try:
            got = extract_row(row, ledger.evidence(row["id"], path), decide, ask_relationship=ask_rel)
        except Exception:
            counts["errors"] += 1
            continue
        rel = got.pop("_relationship", None)
        if ask_rel:
            con = stakes.connect(path)
            try:
                with con:
                    con.execute("INSERT OR REPLACE INTO relationship_cache VALUES (?,?,?,?)",
                                (key, rel or "other", "model", now))
            finally:
                con.close()
            cached.add(key)
            counts["relationship_guessed"] += 1 if rel else 0
        stakes.put(row["id"], path, now, extracted_at=now, **got)
        counts["rows"] += 1
        counts["fyi"] += got["fyi"]
        counts["nudge"] += got["nudge"]
        counts["money"] += 1 if got.get("money_note") else 0
        counts["blocked"] += 1 if got["blocked"] != "none" else 0
    return counts


def run_money_kind(decide: Callable, *, now: Optional[int] = None,
                   path: Optional[str] = None) -> Dict[str, int]:
    """Ask only money_kind on rows that already carry money (extracted before the question existed).
    A row Jev cannot call keeps money_kind NULL, so the note/title stand-in still applies to it."""
    now = int(now if now is not None else time.time())
    con = stakes.connect(path)
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT o.* FROM obligations o JOIN stakes s ON s.obligation_id=o.id"
            " WHERE (s.money_note IS NOT NULL OR s.money_amount IS NOT NULL) AND s.money_kind IS NULL"
            f" AND o.status IN ({','.join('?' * len(stakes.FEED_STATUSES))})", stakes.FEED_STATUSES)]
    finally:
        con.close()
    counts = {"rows": 0, "revenue": 0, "cost": 0, "price_mention": 0, "undecided": 0, "errors": 0}
    qs = {"money_kind": QUESTIONS["money_kind"]}
    for row in rows:
        try:
            kind = _money_kind(decide(_state(row, ledger.evidence(row["id"], path)), qs)["answers"])
        except Exception:
            counts["errors"] += 1
            continue
        counts["rows"] += 1
        if kind:
            stakes.put(row["id"], path, now, money_kind=kind)
            counts[kind] += 1
        else:
            counts["undecided"] += 1
    return counts


def live_decide(state, questions):
    import sys
    sys.path.insert(0, os.path.expanduser("~/orchestra-overlay/scripts"))
    from jev.client import default_decide
    return default_decide(state, questions)


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Fill stakes flags (money/blocked/fyi/nudge) via Jev.")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--money-kind", action="store_true", help="only ask money_kind on rows that carry money")
    a = ap.parse_args()
    print(json.dumps(run_money_kind(live_decide) if a.money_kind else run(live_decide, limit=a.limit)))
