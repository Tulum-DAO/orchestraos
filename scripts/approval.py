#!/usr/bin/env python3
"""Agent-facing approval CLI. Usage:
  approval.py request "<question>" --from <agent> --worker-kind pane|node [--op-key K] [--thread-key T] [--options approve,deny,hold]
  approval.py get <id>
  approval.py ack <id> --from <agent>
  approval.py pending [--json] [--grep WORD] [--mine AGENT]
  approval.py history --json [--limit N] [--before ISO [--before-id ID]] [--since ISO] [--agent ID]
  approval.py note --id <id> --from <agent> --text "<correction>"
  approval.py retire --id <id> --from <agent> --reason "<why>" [--superseded-by <id>]
  approval.py reopen --id <id> --from gm --reason "<why the retire was wrong>"
  approval.py close-menu --id <id> --from <agent> [--reason "<basis>"]
  approval.py repush --id <id> --from <author> --title "still open: <what>" [--seq N] [--if-answered-at none|<iso>]
On 'request' the agent should then PARK (end its turn) — it will be resumed when the operator answers."""
import argparse, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from approval_schema import ApprovalStore
from approval_notify import notify

def _human_task_title(task, delegated_by, feature):
    """The visible task line. Infra human_task keeps the '(delegated by X)'
    provenance prefix; a commitment card drops it (feature=='commitment') so
    the operator's card leads with the task — provenance stays in from_agent/delegated_by
    (contract DEC-1789349623024244). The delegated-mint AUTHORITY is unchanged."""
    if delegated_by and feature != "commitment":
        return f"(delegated by {delegated_by}) {task}"
    return task


def _menu_text_refs(menu, flag):
    """(holder, key, flag words) for every text of a menu a person reads: its question, each part's question, and
    each part's tab label, and each option's label / detail / description / preview (flat options and
    parts[].options; a preview shows folded on phone and watch). The card-link guard runs over
    these (card_link): no long URL stays in a menu's text."""
    refs = []

    def opts(lst, where):
        for i, o in enumerate(lst if isinstance(lst, list) else [], 1):
            if isinstance(o, dict):
                refs.extend((o, k, f"{where} option {i} {k}") for k in ("label", "detail", "description", "preview")
                            if isinstance(o.get(k), str))
    if not isinstance(menu, dict):
        return refs
    if isinstance(menu.get("question"), str):
        refs.append((menu, "question", f"{flag} question"))
    opts(menu.get("options"), flag)
    for j, part in enumerate(menu.get("parts") if isinstance(menu.get("parts"), list) else [], 1):
        if isinstance(part, dict):
            if isinstance(part.get("question"), str):
                refs.append((part, "question", f"{flag} part {j} question"))
            if isinstance(part.get("tab_label"), str):
                refs.append((part, "tab_label", f"{flag} part {j} tab_label"))
            opts(part.get("options"), f"{flag} part {j}")
    return refs


def _guard_refs(refs, guard, *a, **kw):
    """Run a card_link guard (guard_text / guard_fixed) over (holder, key, flag words) refs and write the guarded
    texts back in place. Returns what the guard returns (guard_text: (texts, link); guard_fixed: texts)."""
    texts = {str(i): h[k] for i, (h, k, _) in enumerate(refs)}
    names = {str(i): n for i, (_, _, n) in enumerate(refs)}
    got = guard(texts, *a, field_names=names, **kw)
    out = got[0] if isinstance(got, tuple) else got
    for i, (h, k, _) in enumerate(refs):
        h[k] = out[str(i)]
    return got


def _lint_commitment_feature(store):
    """Reviewer amendment D (DEC-1789349623024244): no PENDING row may carry
    feature='commitment' unless its op_key is a cmt_ commitment id. Returns the
    offending row ids (empty = clean)."""
    import sqlite3
    c = sqlite3.connect(store.db_path); c.row_factory = sqlite3.Row
    try:
        rows = c.execute("SELECT id, op_key FROM approval_requests "
                         "WHERE status='pending' AND feature='commitment'").fetchall()
        return [r["id"] for r in rows if not str(r["op_key"] or "").startswith("cmt_")]
    finally:
        c.close()


def read_pane_menu(session):
    """'menu' | 'none' | 'no-session' | 'error:<why>' for close-menu and a bridge menu retire.
    READ-ONLY: tmux has-session + capture-pane on the EXACT target (=NAME), then the bridge's own
    parser (agent-status.parse_status -> pending_menu). Never sends keys, never injects."""
    import importlib
    import subprocess
    try:
        hs = tmux_has_session(session)
        if hs is False:
            return "no-session"          # tmux's own "no such session" / "no server" answer only
        if hs is None:
            return "error:has-session could not tell"
        cap = subprocess.run(["tmux", "capture-pane", "-t", f"={session}:", "-p", "-e"],
                             capture_output=True, text=True, timeout=5)
        if cap.returncode != 0:
            return f"error:capture rc={cap.returncode}"
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        st = importlib.import_module("agent-status").parse_status(cap.stdout)
        return "menu" if st.get("pending_menu") else "none"
    except Exception as e:   # any failure to look = refuse (the caller treats non-none as refuse)
        return f"error:{type(e).__name__}"


def tmux_has_session(name):
    """True | False | None for retire's dead-seat rule on a menu card. READ-ONLY: tmux has-session
    on the EXACT name (=NAME). False only on tmux's own "no such session" / "no server" answers;
    anything else (timeout, other error) is None = could not tell, which the caller treats as live."""
    import subprocess
    try:
        r = subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True, text=True,
                           timeout=5)
    except Exception:  # noqa: BLE001 — no tmux binary etc. => could not tell
        return None
    if r.returncode == 0:
        return True
    err = (r.stderr or "").lower()
    if "can't find session" in err or "no server running" in err:
        return False
    return None


def _store():
    # APPROVAL_DB_PATH env override (mirrors ORCHESTRA_DIR / REGISTRY_PATH): lets a
    # provider ADAPTER or a hermetic test drive the canonical service against a
    # SCRATCH db without importing ApprovalStore (the operator's service-boundary ruling —
    # one service owns the store, N thin callers reach it only through this CLI).
    # Production sets no env and writes the live tasks.db exactly as before.
    return ApprovalStore(db_path=os.environ.get("APPROVAL_DB_PATH") or None)


# --- Direct-decision-routing interposer guard (DEC-1787724456, the operator's direct-
# edge ruling 2026-08-25 + routing-deviation audit D1/I1). A decision card is a
# two-party edge: the agent that NEEDS the decision authors it (--from itself)
# so the operator's answer resumes IT. This guard enforces authorship at the single
# card producer: a card may never be authored --from a mere interposer.
# `--delegated-by <agent>` is PROVENANCE ONLY (records that an authority
# carries a decision originally raised by another agent) — it is NEVER a
# bypass: the pass condition stays strictly canonical(caller)==canonical(--from).
# FAIL-OPEN on zero signal (no tmux, unknown/ambiguous session, cron/node
# callers, unreadable registry): a guard must never strand a legitimate
# decision — worst case is today's behavior plus a stderr warning.

def _canon(name):
    """Canonical seat name: strip a -genN rotation-alias suffix."""
    import re
    return re.sub(r"-gen\d+$", "", (name or "").strip())


#: At most this many notice jobs run at once (the gateway runs the same job on ONE worker); a busier burst is
#: skipped and logged, never queued without bound. Each job imports watch_gateway and scans a day of transcripts.
CARD_NOTICE_SLOTS = 2
_CARD_NOTICE_CODE = (
    "import contextlib, fcntl, json, logging, os, sys\n"
    "sys.path.insert(0, sys.argv[1]); k = json.loads(sys.argv[2]); slots = sys.argv[3]\n"
    "logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')\n"
    "os.makedirs(slots, exist_ok=True)\n"
    "held = None\n"
    "for n in range(int(sys.argv[4])):\n"
    "    fh = open(os.path.join(slots, f'slot-{n}.lock'), 'w')\n"
    "    try:\n"
    "        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB); held = fh; break\n"
    "    except OSError:\n"
    "        fh.close()\n"
    "if held is None:\n"
    "    logging.info(f\"[card-chat-notice] card={k['card_id']} skipped: every slot busy\"); sys.exit(0)\n"
    "with contextlib.redirect_stdout(sys.stderr):\n"
    "    import watch_gateway as G\n"
    "G._card_chat_notice_job(k.pop('card_id'), k.pop('chat'), **k)\n")


def _spawn_card_notice(card_id, chat, *, answer=None, option_n=None, text=False):
    """Start watch_gateway._card_chat_notice_job (#988) in a detached child: the 24 h transcript scan never holds
    the answer. At most CARD_NOTICE_SLOTS at once (a slot lock); the child logs to <data>/logs/card-chat-notice.log.
    Never raises. APPROVAL_CARD_NOTICE_LOG (tests) records the job's arguments instead of running it."""
    kw = {"card_id": card_id, "chat": chat, "answer": answer, "option_n": option_n, "text": bool(text)}
    try:
        if str(card_id).startswith("qnr_"):      # a questionnaire's author is in its own store (the gateway passes it)
            try:
                kw["author"] = (_qstore().get(card_id) or {}).get("from_agent") or None
            except Exception:  # noqa: BLE001 -- the job falls back to its own lookup
                pass
        log = os.environ.get("APPROVAL_CARD_NOTICE_LOG")
        if log:
            with open(log, "a") as fh:
                fh.write(json.dumps(kw) + "\n")
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):     # a test never starts the real job (it reads live transcripts)
            return
        import subprocess
        from approval_config import orchestra_dir
        data = str(orchestra_dir())
        os.makedirs(os.path.join(data, "logs"), exist_ok=True)
        with open(os.path.join(data, "logs", "card-chat-notice.log"), "a") as err:
            subprocess.Popen([sys.executable, "-c", _CARD_NOTICE_CODE, os.path.dirname(os.path.abspath(__file__)),
                              json.dumps(kw), os.path.join(data, "state", "card-notice"), str(CARD_NOTICE_SLOTS)],
                             stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True)
    except Exception as e:  # noqa: BLE001 -- the answer stands whatever happens here
        print(f"[approval] card notice not started: {type(e).__name__}", file=sys.stderr)


_RANK_STOP = frozenset("the a an and or of to for on in at is it its this that with from card cards about any "
                       "what which my your his".split())
RANK_LIMIT = 5


def _rank_by_words(rows, topic, limit=RANK_LIMIT):
    """Rows ranked by how many of the topic's words they carry: title 3, feature 2, summary / task / blocks 1.
    Rows with no word at all are dropped; ties keep the feed order. At most `limit` rows."""
    words = [w for w in re.findall(r"[a-z0-9]+", topic.lower()) if len(w) > 2 and w not in _RANK_STOP]
    if not words:
        return []
    scored = []
    for i, r in enumerate(rows):
        title = str(r.get("question") or "").lower()
        feature = str(r.get("feature") or "").lower()
        rest = " ".join(str(r.get(k) or "") for k in ("summary", "block_task", "blocks_what")).lower()
        has = lambda w, t: re.search(rf"\b{re.escape(w)}", t) is not None   # word start: "art" is not "part"
        score = sum(3 * has(w, title) + 2 * has(w, feature) + has(w, rest) for w in words)
        if score:
            scored.append((-score, i, r))
    return [r for _, _, r in sorted(scored, key=lambda t: (t[0], t[1]))[:limit]]


def _canon_author(name):
    """Seat name with a rotation-alias suffix stripped, in BOTH spellings (-genN and -gN), for the
    read-only `pending --mine` filter. Deliberately separate from _canon: widening _canon would
    widen the authorship guard; a search filter may be generous."""
    import re
    return re.sub(r"-(?:gen|g)\d+$", "", (name or "").strip())


def _caller_identities():
    """Resolve the CALLING process's seat identities from its tmux pane.

    Returns a set of acceptable identity strings (registry id/name/
    tmux_session/lineage_root of the ONE online registry row matching this
    pane's tmux session), or None on zero/ambiguous signal (=> fail-open).
    Only status=online rows count — retired/residue/service rows are
    zero-signal by ruling (reviewer note, DEC-1787724456)."""
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return None
    try:
        import subprocess
        out = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#S"],
                             capture_output=True, text=True, timeout=3)
        session = (out.stdout or "").strip()
        if out.returncode != 0 or not session:
            return None
    except Exception:  # noqa: BLE001 — no tmux server etc. => zero signal
        return None
    reg_path = os.environ.get("REGISTRY_PATH") or os.path.join(
        os.environ.get("ORCHESTRA_DIR")
        or os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "registry.json")
    try:
        with open(reg_path) as f:
            reg = json.load(f)
    except Exception:  # noqa: BLE001 — unreadable registry => zero signal
        return None
    # registry `agents` is a DICT keyed by agent id in the live file (list
    # accepted for scratch/test registries) — normalize to (key, row) pairs.
    # Dict-shape bug found live 2026-08-26 (guard was permanently fail-open).
    agents = reg.get("agents") or {}
    if isinstance(agents, dict):
        pairs = [(k, v) for k, v in agents.items() if isinstance(v, dict)]
    else:
        pairs = [(None, v) for v in agents if isinstance(v, dict)]
    live = [(k, a) for k, a in pairs
            if a.get("status") == "online"
            and a.get("tmux_session") == session]
    if len(live) != 1:
        return None  # zero or ambiguous — never guess
    key, row = live[0]
    idents = {_canon(str(v)) for v in (key, row.get("id"), row.get("name"),
                                       row.get("tmux_session"),
                                       row.get("lineage_root")) if v}
    return idents or None


OPERATOR_IDENTITIES = {"operator"}   # the identity append_note lets past the author check


def _ledger_has_card(rid):
    """True | False for an outward-action ledger row naming this card; None when the ledger cannot be read."""
    try:
        import outward_ledger
        c = outward_ledger._conn()
        try:
            return c.execute("SELECT 1 FROM outward_actions WHERE card_id=? LIMIT 1", [rid]).fetchone() is not None
        finally:
            c.close()
    except Exception:  # noqa: BLE001 — could not tell = the caller refuses
        return None


def _authorship_guard(from_agent, advice=True):
    """True = proceed. False = REFUSE (caller is provably authoring a card
    for a different agent — the interposer anti-pattern). advice=False prints only
    the refusal, for a verb whose remedy is not --delegated-by (patch)."""
    idents = _caller_identities()
    if idents is None:
        print("[approval] authorship-guard: no caller signal (non-tmux/cron/"
              f"unknown session) — fail-open, from={from_agent}", file=sys.stderr)
        return True
    if _canon(from_agent) in idents:
        return True
    caller = sorted(idents)[0]
    if not advice:
        print(f"[approval] REFUSED (interposer guard): you are '{caller}' but "
              f"acting --from '{from_agent}'.", file=sys.stderr)
        return False
    print(f"[approval] REFUSED (interposer guard): you are '{caller}' but "
          f"authoring --from '{from_agent}'. A decision card is a two-party "
          f"edge — the agent that NEEDS the decision authors it so the operator's "
          f"answer resumes IT. Either (a) have '{from_agent}' fire this card "
          f"itself, or (b) if you hold delegated authority over this decision, "
          f"author it as YOURSELF: --from {caller} --delegated-by {from_agent}. "
          f"Wording review stays upstream (draft via msg_store); never fire "
          f"another agent's card.", file=sys.stderr)
    return False


def _stamp_delegation(summary, delegated_by):
    """Prepend delegation provenance to the card's plain-English summary."""
    if not delegated_by:
        return summary
    line = f"**Delegated by:** {delegated_by} — this authority carries the decision; the answer resumes the card author."
    return f"{line}\n\n{summary}" if summary else line


def _qstore():
    # SAME scratch override as _store(): the questionnaire container must honor
    # APPROVAL_DB_PATH or a hermetic test's questionnaire WRITES THE LIVE
    # SURFACE (leak found by gm 2026-08-26: test qnr rows reached the operator's feed).
    from questionnaire_schema import QuestionnaireStore
    return QuestionnaireStore(db_path=os.environ.get("APPROVAL_DB_PATH") or None)

def _feed_row(r):
    """One approval_requests row as the web feed carries it (`pending --json`; `history --json` adds the answer).
    Options decoded, `menu` through the SAME parser the gateway's /pending-approvals uses (menu_parse, never
    `import watch_gateway`: see the `pending` branch)."""
    from menu_parse import parse_menu
    import card_link
    return {"id": r["id"], "from_agent": r["from_agent"], "question": r["question"],
            "op_key": r.get("op_key"),
            "options": json.loads(r["options"]) if isinstance(r.get("options"), str) else r.get("options"),
            "status": r.get("status"), "created_at": r.get("created_at"),
            "kind": r.get("kind"), "summary": r.get("summary"),
            "menu": card_link.clean_menu(parse_menu(r)),
            "risk_level": r.get("risk_level"), "reversibility": r.get("reversibility"),
            "feature": r.get("feature"), "provider": r.get("provider"),
            # §6.1 human_task feed export (additive; None on legacy/unarmed rows).
            "block_task": r.get("block_task"), "blocks_what": r.get("blocks_what"),
            "snoozed_until": r.get("snoozed_until"),
            # A waiting card whose last tap was not sent, in plain words (additive; None otherwise).
            "not_sent": r.get("resume_error") if r.get("status") == "pending" else None,
            # The evidence JSON as stored (additive): the web reads evidence.action (the outward-action
            # state) from the same column the phone and watch already decode; never its raw `link`.
            "evidence": card_link.strip_evidence(r.get("evidence")),
            # The card's one button {url, label} (card_link; additive, None when it has none). A secure form's
            # link is menu.secret.link instead.
            "link": card_link.row_link(r)}


HISTORY_LIMIT_MAX = 200   # the gateway's /history cap


def _history_limit(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"--limit must be a whole number 1..{HISTORY_LIMIT_MAX}")
    if not 1 <= n <= HISTORY_LIMIT_MAX:
        raise argparse.ArgumentTypeError(f"--limit must be a whole number 1..{HISTORY_LIMIT_MAX}")
    return n


def _history_stamp(v):
    """An ISO instant as the ledger writes its stamps (UTC isoformat, approval_schema._now), so the SQL string
    compare in history() orders it against them. Z and any offset are accepted; a naive stamp is UTC."""
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {v!r}")
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).isoformat()


def _history_cursor_stamp(v):
    """A keyset cursor's stamp (--before with --before-id): a page's last ended stamp exactly as the ledger wrote
    it, so the equality arm of the cursor matches it. Checked as ISO, never reformatted."""
    from datetime import datetime
    try:
        datetime.fromisoformat(str(v).strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {v!r}")
    return str(v).strip()


def _history_rows(store, limit, before=None, since=None, agent=None, before_id=None):
    """The answered-card history, newest-ended first (ties by id, descending): the ledger's ended cards
    (ApprovalStore.history) plus the ended questionnaires as kind 'questionnaire' pseudo-rows, merged the way
    watch_gateway.handle_history merges them, then cut to `limit`. Both stores are bounded by before/since/agent
    in SQL before their limit, so a page is never short; paging by the last row's (ended, id) as
    --before/--before-id walks every row once, rows that end on one stamp included. Read-only."""
    import attention_items
    from approval_schema import export_retired
    agents = [agent] if agent else None
    out = []
    for r in store.history(limit, agents=agents, before=before, since=since, before_id=before_id):
        e = _feed_row(r)
        e.update({"answered_at": r.get("answered_at"), "discarded_at": r.get("discarded_at"),
                  "answer": r.get("answer"), "answer_text": r.get("answer_text"), "option_n": r.get("option_n"),
                  "answer_surface": r.get("answer_surface"), "answered_by": r.get("answered_by"),
                  # The device's label only, never its paired-device id (the gateway's /history does the same).
                  "answer_device": attention_items._device_label(r.get("answer_device"))})
        if "retired_at" in r:
            e["retired_at"] = r.get("retired_at")
        if r.get("status") == "retired":            # the gateway's _safe_retired: real status + who/why/when
            x = export_retired(dict(r))
            e["retired"], e["answered_at"] = x["retired"], x["answered_at"]
        e["_ended"] = r.get("answered_at") or r.get("discarded_at") or r.get("retired_at") or r.get("created_at")
        out.append(e)
    # R8 everything-to-history: submitted/discarded/retired questionnaires, as the gateway's /history shows them.
    try:
        for q in _qstore().history(limit, agents=agents, before=before, since=since, before_id=before_id):
            e = dict.fromkeys(_feed_row({"id": None, "from_agent": None, "question": None}))
            e.update({"id": q["id"], "kind": "questionnaire", "from_agent": q["from_agent"], "question": q["title"],
                      "op_key": q.get("op_key"), "options": [], "status": q["status"],
                      "created_at": q["created_at"], "summary": q.get("summary"), "feature": q.get("feature"),
                      "answered_at": q.get("submitted_at") or q.get("discarded_at"),
                      "discarded_at": q.get("discarded_at"), "retired_at": q.get("retired_at"),
                      "answer": None, "answer_text": None, "option_n": None, "answer_surface": None,
                      "answered_by": None, "answer_device": None,
                      "questionnaire": {"question_count": q["question_count"],
                                        "answered_count": q.get("answered_count", 0),
                                        "draft_rev": q["draft_rev"]},
                      "questions": q.get("questions") or []})
            if q.get("status") == "retired":
                x = export_retired(dict(q))
                e["retired"], e["answered_at"] = x["retired"], e["answered_at"] or x["retired"]["at"]
            e["_ended"] = q.get("submitted_at") or q.get("discarded_at") or q.get("retired_at")
            out.append(e)
    except Exception as ex:  # noqa: BLE001 — never let questionnaires break the history feed (as the gateway)
        print(f"[approval] questionnaire history merge failed: {ex}", file=sys.stderr)
    out.sort(key=lambda e: (e["_ended"] or "", e["id"] or ""), reverse=True)   # the stores' (ended, id) DESC
    for e in out:
        e.pop("_ended", None)
    return out[:limit]


def _expiry_notice(row):
    """One durable msg_store row to the card's AUTHOR when its pending decision expired
    (gm msg_86bcc168 item 4: apr_79e73ed4 sat 5 days with nobody told). Raises on failure;
    expire_due records notified=False and continues."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from msg_store import MessageStore
    summary = (row.get("summary") or row.get("question") or "")[:160]
    MessageStore().send(
        from_agent="approval-loop", to_agent=row["from_agent"], type="approval_expired",
        priority="medium", source="approval-ttl",
        subject=f"your pending decision {row['id']} EXPIRED unanswered (TTL sweep)",
        body=(f"Your approval/decision card {row['id']} (created {row.get('created_at')}, "
              f"expires_at {row.get('expires_at')}) was still pending past its TTL and has been "
              f"set to status=expired by the approvals TTL sweep. Summary: {summary!r}. If the "
              f"decision is still needed, re-issue a FRESH card (surface-decision skill) — do not "
              f"assume the operator saw this one."),
        allow_unaddressable=True)
    return True


def _parse_categories(values):
    """['outside_world:deploy', 'install'] -> [['outside_world', 'deploy'], ['install', None]], or None (printed)."""
    from gate_classify import ACTIONS
    out = []
    for v in values:
        cat, _, act = str(v).strip().partition(":")
        if cat not in ACTIONS or (act and act not in ACTIONS[cat]):
            known = ", ".join(f"{c}[:{'|'.join(a)}]" for c, a in ACTIONS.items())
            print(f"[approval] unknown --category {v!r}; known: {known}", file=sys.stderr)
            return None
        if [cat, act or None] not in out:
            out.append([cat, act or None])
    return out


def _import_gateway():
    """watch_gateway prints import-time banners to stdout: keep stdout JSON-only for the caller."""
    saved = sys.stdout
    try:
        sys.stdout = sys.stderr
        import watch_gateway as wg
    finally:
        sys.stdout = saved
    return wg


def _refuse(msg, code=4, **extra):
    print(json.dumps({"ok": False, "error": extra.pop("error", "refused"), "detail": msg, **extra}))
    print(f"[approval] REFUSED: {msg}", file=sys.stderr)
    return code


def _answer_on_behalf(args, store):
    """`answer --on-behalf-of <rule>`: a handed-to agent decides a card for its person (plan §8.1, Task 7a).
    Exit 0 applied; 1 the answer itself failed (the claim is given back); 2 usage; 3 unarmed; 4 refused."""
    import answer_caller
    import attention_items
    import attention_rules as AR
    from attention_store import AttentionStore
    if args.surface != "rule":
        print("[approval] --on-behalf-of needs --surface rule", file=sys.stderr)
        return 2
    agent = (args.answered_by or "").strip()
    reasoning = " ".join((args.reasoning or "").split())[:500]
    if not reasoning:
        print("[approval] --on-behalf-of needs --reasoning \"<one line: why>\"", file=sys.stderr)
        return 2
    if not agent or agent == "operator" or agent.startswith("rule:") or \
            AR._reg_row(AR._registry_agents(), agent) is None:
        return _refuse("--answered-by must be your own agent id (a registered agent)")
    me = answer_caller.of_process()
    if not me.agents:
        return _refuse("on-behalf answers come from the assigned agent's own session, and this is not an "
                       "agent's session")
    if me.nearest != answer_caller.base(agent):
        return _refuse(f"you are {me.nearest}, not {agent}")
    if me.unknown:
        return _refuse("OrchestraOS could not see your whole process chain, so it cannot tell who is answering")
    row = store.get(args.rid)
    if row is None or row.get("status") != "pending":
        return _refuse("this card is not waiting any more", error="not_pending")
    wg = _import_gateway()
    person, _tz = wg._attention_person()
    item = attention_items.from_pending_row(row, attention_items.Ctx(person=person)) or {"id": row["id"]}
    ok, why = AR.may_act_for_person(item, row, wg._session_is_protected, wg._rules_gate_view(person))
    if not ok:
        return _refuse(f"this card needs your person: {why}", error="safety", why=why)
    astore = AttentionStore(db_path=store.db_path)
    astore.migrate()
    if not astore.armed:
        print("[approval] timeout rules are not armed on this install", file=sys.stderr)
        return 3
    rs = AR.RuleStore(astore)
    chosen = args.answer
    if args.answer == "option":
        menu = attention_items._menu(row) or {}
        chosen = next((o.get("label") for o in menu.get("options") or []
                       if isinstance(o, dict) and str(o.get("n")) == str(args.option_n)), args.option_n)
    rule_id, _, want = args.on_behalf_of.partition(":")
    if want and want not in AR.ON_BEHALF_ACTIONS:
        print(f"[approval] --on-behalf-of {args.on_behalf_of!r}: expected <rule_id>[:hand_off|choose_for_me]",
              file=sys.stderr)
        return 2
    ob = {"by": agent, "rule_id": rule_id, "chosen": chosen, "reasoning": reasoning}
    try:
        action, fire_res = rs.consume(rule_id, row["id"], agent, pending_on_behalf=ob, action=want or None)
    except AR.RuleInvalid as e:
        msg = {"no_handoff": "no rule handed this card to you",
               "handed_to_other": f"this card was handed to {e.detail}",
               "already_answered": "already answered on your person's behalf"}.get(e.code, e.code)
        return _refuse(msg, error=e.code)
    try:
        result = wg.apply_answer(store, row["id"], args.answer, text=args.text, option_n=args.option_n,
                                 answer_text=args.answer_text, fire=True, surface="rule", answered_by=agent,
                                 handed_to=fire_res.get("assignee"))
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "error": f"answer failed: {e}", "id": row["id"]}
    result.pop("resume_row", None)
    if not result.get("ok") or not result.get("applied"):
        rs.unconsume(rule_id, row["id"], action, claim=fire_res.get("claim"))
        print(json.dumps(result, default=str))
        if result.get("error") == "agent_cannot_answer_gate_card":
            print(f"[approval] REFUSED: only a person can answer this permission card ({result.get('why')})",
                  file=sys.stderr)
            return 4
        print(f"[approval] the answer did not land: {result.get('error') or 'not applied'}", file=sys.stderr)
        return 1
    ob["action"] = action
    try:
        if rs.record_on_behalf(rule_id, row["id"], action, ob, claim=fire_res.get("claim")):
            astore.record_on_behalf(row["id"], row.get("from_agent") or "", AR.on_behalf_title(row, ob),
                                    body=reasoning, on_behalf=ob, rule_id=rule_id)
    except Exception as e:  # noqa: BLE001 — the answer is durable; the next tick's reconcile() writes the record
        print(f"[approval] the on-behalf record failed (the answer stands; the next tick records it): {e}",
              file=sys.stderr)
    print(json.dumps({**result, "on_behalf": ob}, default=str))
    return 0


def _peer_caller(args):
    """The caller the API bridge describes (its HTTP peer), or None when no --peer was given (a direct CLI call:
    apply_answer still checks this process's own chain)."""
    if not args.peer:
        return None
    import answer_caller
    return answer_caller.of_peer_spec(args.peer, forwarded_peer=args.forwarded_peer,
                                      forwarded_for=args.forwarded_for)


def _patch_refusal(store, rid, fields, caller=None):
    """One line saying why `patch` changed nothing (update_fields refuses a missing id, a card that is not
    pending, a card that is not a human_task, a caller outside the author/gm circle, or no patchable field)."""
    if not any(k in store._PATCHABLE for k in fields):
        return "nothing to change: pass --summary (or --summary-file), --feature, --evidence, --block-task or --blocks-what"
    row = store.get(rid)
    if row is None:
        return f"card {rid} not found"
    if row.get("status") != "pending":
        return (f"card {rid} is {row.get('status')}, not pending: a card that is no longer pending is never changed; "
                f"file a new card if the operator must see something new")
    if row.get("kind") != "human_task":
        return f"card {rid} is a {row.get('kind') or 'approval'} card: patch changes only human_task cards"
    if caller is not None:
        import seat_identity
        ok, why = seat_identity.may_patch(seat_identity.registry_beside(store.db_path), caller,
                                          row.get("from_agent"))
        if not ok:
            return why
    return f"card {rid} could not be changed"


def _void_superseded(store, rid, from_agent, winner):
    """The request race: this card was created, then the outward ledger refused its row because
    `winner` already holds the action. A pending approval card with no ledger row is a card that
    could run outside the ledger, so it is taken out of pending here, in the same call. Retire it
    as superseded by the winner when the retire columns are armed; else discard it (terminal,
    kept in history). Either way it can never be answered or resumed."""
    if not rid or rid == winner:
        return
    reason = (f"superseded by {winner}: the same outward action is already carded" if winner
              else "voided: the outward ledger refused this card's action")
    ok, _why = store.retire(rid, from_agent, reason, superseded_by=winner)
    if not ok:
        store.mark_discarded(rid)
    if winner:
        print(f"[approval] {rid} superseded by {winner} (not pending; answer the winner)", file=sys.stderr)
    else:
        print(f"[approval] {rid} voided (not pending): the ledger refused its action", file=sys.stderr)



def _add_summary(parser, help=None):
    """--summary, or --summary-file to keep the card's text out of argv (ps and process snapshots show argv)."""
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--summary", default=None, help=help)
    g.add_argument("--summary-file", dest="summary_file", default=None, metavar="PATH",
                   help="read the summary from PATH ('-' = stdin) instead of --summary, so private card text "
                        "never appears in argv")


def _read_summary_file(path):
    """The summary a --summary-file names: UTF-8, trailing newlines dropped. A missing, unreadable or empty
    file is a ValueError, so a card is never filed with its summary silently missing."""
    try:
        if path == "-":
            if sys.stdin is None or sys.stdin.isatty():
                raise ValueError("--summary-file -: stdin is a terminal or closed; pipe the summary in")
            raw = sys.stdin.buffer.read()       # bytes: the locale's decoder could pass non-UTF-8 through
        else:
            with open(path, "rb") as f:
                raw = f.read()
        text = raw.decode("utf-8-sig")         # a leading BOM is not part of the summary
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"--summary-file {path}: {type(e).__name__}: {getattr(e, 'strerror', None) or e}")
    text = text.rstrip("\r\n")
    if not text.strip():
        raise ValueError(f"--summary-file {path} is empty")
    return text


def _add_link(p, where="the question or summary"):
    """--link-url / --link-label (card_link): one button on the card, stored at evidence.link, served as `link`."""
    p.add_argument("--link-url", dest="link_url", default=None, metavar="URL",
                   help="one button on the card that opens URL (https; http only for localhost), e.g. a sign-in "
                        f"page. A URL longer than 60 characters in {where} moves here by itself")
    p.add_argument("--link-label", dest="link_label", default=None, metavar="WORDS",
                   help="the button's words, at most 60 characters (default 'Open link'), e.g. 'Open Google sign-in'")


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("request")
    pr.add_argument("question")
    pr.add_argument("--from", dest="from_agent", required=True)
    pr.add_argument("--worker-kind", choices=["pane", "node"], required=True)
    pr.add_argument("--op-key", default=None)
    pr.add_argument("--thread-key", default=None)
    pr.add_argument("--options", default=None, help="comma-separated; default approve,deny,hold")
    _add_summary(pr, "markdown 'simple explanation' (expandable detail)")
    pr.add_argument("--risk", dest="risk_level", default=None, choices=["low", "medium", "high"])
    pr.add_argument("--reversibility", default=None, choices=["easy", "hard", "irreversible"])
    pr.add_argument("--feature", default=None, help="product area/feature, e.g. 'Proposals', 'Billing'")
    pr.add_argument("--urgency", type=int, choices=[0, 1, 2, 3], default=None,
                    help="0-3 priority input; stored once m20261104_attention is armed")
    pr.add_argument("--default", dest="default_option", default=None,
                    help="your suggested default, taken if the operator's timeout rule says so: an option "
                         "number for a card with options, approve|deny for a plain approval")
    pr.add_argument("--send-payload", default=None,
                    help="JSON (or @file) {obligation_id, channel, thread_id, reply_msg_id, text}: a reply card whose "
                         "'Send this reply' answer is signed for the sending device (send_approval.py)")
    pr.add_argument("--menu-json", default=None,
                    help="JSON pane-menu capture {question, options[{n,label,detail?,input_kind}], "
                         "selected_n, source_session, captured_at} -> kind='menu' row "
                         "(menu-bridge + decision-surface fixtures)")
    # --- Provider-neutral IDENTITY pass-through (spec §1.1/§4, R4) ---
    # The ONE canonical service accepts the identity fields a provider adapter
    # CAPTURES from its runtime (seat_id/run_id/generation/seat_epoch from the
    # registry row + cv4, NEVER self-declared by the model; provider +
    # provider_session_id + process_instance_id native to the runtime). `provider`
    # is stored as PROVENANCE only — no code path below branches on it. All
    # nullable: an omitted flag reproduces today's legacy-row behavior exactly.
    pr.add_argument("--seat-id", dest="seat_id", default=None)
    pr.add_argument("--run-id", dest="run_id", default=None)
    pr.add_argument("--generation", type=int, default=None)
    pr.add_argument("--seat-epoch", dest="seat_epoch", type=int, default=None)
    pr.add_argument("--provider", default=None,
                    choices=["claude", "gemini", "codex"],
                    help="PROVENANCE only — never a state-machine branch")
    pr.add_argument("--provider-session-id", dest="provider_session_id", default=None)
    pr.add_argument("--process-instance-id", dest="process_instance_id", default=None)
    pr.add_argument("--process-lease-id", dest="process_lease_id", default=None)
    pr.add_argument("--origin", default=None,
                    choices=["canonical", "backfill_fs", "shadow_proposal"])
    pr.add_argument("--category", action="append", default=[], metavar="CATEGORY[:ACTION]",
                    help="what answering this card lets you do, in the safety gate's terms (repeatable), e.g. "
                         "outside_world:deploy or install. A timeout rule never answers, hands off or chooses "
                         "for a card whose categories your supervision level would hold. Needs a menu card "
                         "(--options or --menu-json).")
    pr.add_argument("--delegated-by", dest="delegated_by", default=None,
                    help="PROVENANCE only (DEC-1787724456): the agent that "
                         "originally needed this decision, when YOU (the card "
                         "author) carry it as its delegated authority. Never "
                         "a bypass — --from must still be YOU.")
    # Outward-action ledger (docs/OUTWARD_ACTIONS.md): the card approves ONE outward action with
    # EXACTLY these material arguments. The executor later claims the same action+args; a changed
    # argument, a second run, or a run after an interrupted one is refused by the ledger.
    pr.add_argument("--action", default=None, metavar="NAME",
                    help="the outward action this card approves (e.g. deploy, pay, send_email); "
                         "needs --material-args")
    pr.add_argument("--material-args", dest="material_args", default=None, metavar="JSON",
                    help="JSON object of the arguments that make the action what it is: str/int/bool/"
                         "null/list/object, no floats (pass amounts as strings); list order is material")
    _add_link(pr, "the question, summary or a menu's text")
    pr.add_argument("--run-on", dest="run_on", default="approve",
                    help="comma-separated answers that mean RUN (default approve; an option n for a menu card)")
    # Evidence-attached completion brief (spec §3.4 — the anti-"claiming done").
    # Agent reports DONE with proof; the operator accepts (archive) or responds (follow-up).
    pc = sub.add_parser("complete")
    pc.add_argument("question", help="short completion title, e.g. 'Voice panel live E2E'")
    pc.add_argument("--from", dest="from_agent", required=True)
    _add_summary(pc, "markdown brief of what shipped")
    pc.add_argument("--feature", default=None)
    pc.add_argument("--thread-key", default=None)
    pc.add_argument("--evidence-test", default=None,
                    help="test/verification output (verbatim text)")
    pc.add_argument("--evidence-url", action="append", default=[],
                    help="repeatable; 'Label=https://…' or bare URL (deploy, screenshot)")
    pc.add_argument("--verified", action="store_true",
                    help="evidence was RUN and confirmed (else badge shows REPORTED)")
    pc.add_argument("--delegated-by", dest="delegated_by", default=None,
                    help="PROVENANCE only (DEC-1787724456); --from must be YOU")
    _add_link(pc)
    # "Waiting on you" human-blocker (SERVER spec 2026-08-25 §6). A human_task
    # exists ONLY for an OFFLINE action the operator must take that is NOT already a card.
    # --op-key is REQUIRED (Q4 idempotency + no-spam). --blocks is optional: a
    # free-text label, OR an existing apr_/qnr_ id (deep-link + dedup key). A
    # PENDING referenced apr_/qnr_, or any perm:, REFUSES the post (no double-card).
    ph = sub.add_parser("human-task")
    ph.add_argument("--from", dest="from_agent", required=True)
    ph.add_argument("--task", required=True, help="what the operator must do (markdown)")
    ph.add_argument("--op-key", dest="op_key", required=True,
                    help="REQUIRED idempotency key (Q4)")
    ph.add_argument("--blocks", default=None,
                    help="what/who it unblocks: a label OR an apr_/qnr_ id (deep-link + dedup)")
    ph.add_argument("--feature", default=None)
    ph.add_argument("--urgency", type=int, choices=[0, 1, 2, 3], default=None,
                    help="0-3 priority input; stored once m20261104_attention is armed")
    _add_summary(ph, "markdown subtitle/context (e.g. commitment 3-line **Task:**/**You said:**/**From:**)")
    ph.add_argument("--evidence", default=None,
                    help="JSON evidence col; on commitment rows {\"due_ts\":ISO8601,\"due_source\":str} for the countdown chip (DEC-1789352893701528)")
    ph.add_argument("--worker-kind", dest="worker_kind", choices=["pane", "node"],
                    default="pane")
    ph.add_argument("--delegated-by", dest="delegated_by", default=None,
                    help="PROVENANCE only (DEC-1787724456); --from must be YOU")
    _add_link(ph, "the task, summary or --blocks label")
    pt = sub.add_parser("patch")  # additive in-place update (contract DEC-1789349623024244)
    pt.add_argument("--id", required=True)
    pt.add_argument("--from", dest="from_agent", required=True)
    pt.add_argument("--feature", default=None)
    pt.add_argument("--block-task", dest="block_task", default=None)
    pt.add_argument("--blocks-what", dest="blocks_what", default=None)
    _add_summary(pt)
    pt.add_argument("--evidence", default=None,
                    help="JSON evidence col; commitment due_ts backfill {\"due_ts\":ISO8601,\"due_source\":str} (DEC-1789352893701528)")
    pg = sub.add_parser("get"); pg.add_argument("id")
    pa = sub.add_parser("ack"); pa.add_argument("id"); pa.add_argument("--from", dest="from_agent", required=True)
    # Questionnaire = CONTAINER of N grouped questions (spec §5). The agent PARKS
    # after emitting, exactly like `request`; delivered as ONE batch on submit.
    pq = sub.add_parser("questionnaire")
    pq.add_argument("--from", dest="from_agent", required=True)
    pq.add_argument("--title", required=True)
    _add_summary(pq)
    pq.add_argument("--feature", default=None)
    pq.add_argument("--thread-key", default=None)
    pq.add_argument("--op-key", default=None)
    pq.add_argument("--worker-kind", choices=["pane", "node"], default="pane")
    pq.add_argument("--urgency", type=int, default=0, help="0-3 priority input (spec §3.1)")
    pq.add_argument("--questions-json", required=True,
                    help="JSON list [{prompt, kind:'menu'|'free_text', menu?:{options:[...]}}] or @file")
    pq.add_argument("--delegated-by", dest="delegated_by", default=None,
                    help="PROVENANCE only (DEC-1787724456); --from must be YOU")
    pk = sub.add_parser("qack"); pk.add_argument("id")
    pk.add_argument("--from", dest="from_agent", required=True)
    # --- Web-convergence transports (SPEC all-model-parity R5) ---
    # The rewritten web API (unified-approvals.ts / approvals.ts) is a THIN
    # caller of THIS one canonical service (§4 service boundary — N callers,
    # one ApprovalStore writer). It never imports the store or mutates the DB
    # directly; it shells to these two subcommands so the answer transition and
    # the pending feed come from the SAME state machine iOS/watch use.
    #   pending --json : the canonical pending feed the web dashboard reads
    #   answer         : land a web answer through watch_gateway.apply_answer
    pes = sub.add_parser("expire-sweep",
                         help="list (default, dry-run) or --apply expire PENDING rows past expires_at, "
                              "telling each author via msg_store; inert unless EXPIRE_PENDING=1 "
                              "(the operator 2026-08-13 apr_10c0c829: nothing expires)")
    pes.add_argument("--apply", action="store_true",
                     help="actually set status=expired + notify authors (default is dry-run)")
    pp = sub.add_parser("pending")
    pp.add_argument("--json", action="store_true",
                    help="emit the canonical pending rows as a JSON list (the default; "
                         "explicit so a --grep/--mine caller can force JSON back on)")
    pp.add_argument("--grep", metavar="WORD",
                    help="HAS THE OPERATOR ALREADY BEEN ASKED? case-insensitive substring over id, "
                         "author, question/title, summary, feature, task and blocks, printing ONE line "
                         "per hit: id | from_agent | feature | question. Use this BEFORE asking the "
                         "operator anything. No verbatim hit: the 5 closest cards by the topic's words, each "
                         "line prefixed '~ ' after a '~ ... NOT an exact match' header (never with --json).")
    pp.add_argument("--mine", metavar="AGENT",
                    help="only cards authored by AGENT (rotation-alias tolerant: -gN/-genN "
                         "collapse, so --mine gm matches gm-gen27). One line per hit.")
    #   history --json : the answered-card history (newest-ended first) the web dashboard reads
    ph2 = sub.add_parser("history",
                         help="the ended cards (answered, discarded, retired) and ended questionnaires, newest "
                              "first, as a JSON list in the pending --json shape plus the answer. Read-only.")
    ph2.add_argument("--json", action="store_true", help="JSON list (the only output; explicit for symmetry)")
    ph2.add_argument("--limit", type=_history_limit, default=50, help="1..200, default 50")
    ph2.add_argument("--before", help="only cards that ended before this ISO instant")
    ph2.add_argument("--before-id", dest="before_id",
                     help="with --before: the keyset cursor (ended, id) of a page's last row; also the cards that "
                          "ended ON that stamp with a smaller id")
    ph2.add_argument("--since", type=_history_stamp, help="only cards that ended at or after this ISO instant")
    ph2.add_argument("--agent", help="only cards asked by this agent id (exact)")
    pan = sub.add_parser("answer")
    pan.add_argument("--id", dest="rid", required=True)
    pan.add_argument("--answer", required=True,
                     help="approve|deny|hold|accept|respond|option (validated by the ONE core)")
    pan.add_argument("--text", default=None, help="free-text note (e.g. a deny reason)")
    pan.add_argument("--option-n", dest="option_n", type=str, default=None,
                     help="menu rows only: the chosen option index as a "
                          "stringified 1-based digit, e.g. '2' (the ONE core "
                          "rejects a non-string option_n by contract)")
    pan.add_argument("--answer-text", dest="answer_text", default=None,
                     help="menu free-text answer")
    # R7d attribution tags (provenance-only). The web bridge (_canonical-approvals)
    # shells this same verb with `--surface web --answered-by operator`; a bare agent
    # self-ack defaults to the self-authored 'agent_cli' edge.
    pan.add_argument("--surface", default="agent_cli",
                     help="answering surface: web|phone|watch|gateway|agent_cli|friday_voice")
    pan.add_argument("--chat-seat", dest="chat_seat", default=None,
                     help="the seat whose chat the answer came from (the web chat's chip). After the answer, that "
                          "seat and any seat that named the card in the last day get the #988 notice "
                          "(card_chat_notice.py), started detached so the answer never waits on it")
    pan.add_argument("--quote", default=None,
                     help="friday_voice only, required there: the person's own words, kept exactly as given (over 2000 "
                          "characters cut with a visible '…'); `get` reads them back as answer_quote")
    pan.add_argument("--answered-by", dest="answered_by", default=None,
                     help="principal: 'operator' (authenticated edges) | '<agent_id>' "
                          "(self-authored gates)")
    pan.add_argument("--on-behalf-of", dest="on_behalf_of", default=None, metavar="RULE_ID",
                     help="answer a card a timeout rule handed to you (hand off / choose for me); needs "
                          "--surface rule, --answered-by <your agent id> and --reasoning")
    pan.add_argument("--reasoning", default=None, help="one line: why this option (with --on-behalf-of)")
    # Task 7a: who is on the other end of the API's HTTP request ('<ip>|<port>|<server port>'). Set only by
    # the API bridge; each can only ADD an agent to the caller (this process's own chain is always checked).
    pan.add_argument("--peer", default=None, help=argparse.SUPPRESS)
    pan.add_argument("--forwarded-peer", dest="forwarded_peer", default=None, help=argparse.SUPPRESS)
    pan.add_argument("--forwarded-for", dest="forwarded_for", default=None, help=argparse.SUPPRESS)
    rt = sub.add_parser("retire")  # card no longer needed: author/current gen/gm (operator ruling 2026-10-10)
    rt.add_argument("--id", required=True)
    rt.add_argument("--from", dest="from_agent", required=True)
    rt.add_argument("--reason", required=True, help="plain words: why the card is no longer needed")
    rt.add_argument("--superseded-by", dest="superseded_by", default=None,
                    help="apr_/qnr_ id of the card that replaced it")
    ro = sub.add_parser("reopen")  # undo a retire done in error: gm only
    ro.add_argument("--id", required=True)
    ro.add_argument("--from", dest="from_agent", required=True)
    ro.add_argument("--reason", required=True, help="plain words: why the retire was wrong")
    rv = sub.add_parser("reopen-voice")  # reopen a card friday answered by voice: the person's own act only
    rv.add_argument("--id", required=True)
    rv.add_argument("--why", default=None, help="plain words: why the voice answer was wrong (one line)")
    rv.add_argument("--peer", default=None, help=argparse.SUPPRESS)
    rv.add_argument("--forwarded-peer", dest="forwarded_peer", default=None, help=argparse.SUPPRESS)
    rv.add_argument("--forwarded-for", dest="forwarded_for", default=None, help=argparse.SUPPRESS)
    rp = sub.add_parser("repush")  # the SAME card again, in place, new title: overdue reminders (gm msg_ac992165)
    rp.add_argument("--id", required=True)
    rp.add_argument("--from", dest="from_agent", required=True)
    rp.add_argument("--title", required=True, help="what the reminder shows, e.g. 'still open: <what>'")
    rp.add_argument("--seq", type=int, default=None,
                    help="your reminder number; the same --seq again never pushes twice (default: last + 1)")
    rp.add_argument("--if-answered-at", dest="if_answered_at", default=None,
                    help="repush only if the card's answered_at is still what you read: 'none' (no answer since it "
                         "was filed or last repushed) or the exact stamp; otherwise exit 4 'REFUSED: answered-since "
                         "...' and nothing changes. Pass --seq with it.")
    cm = sub.add_parser("close-menu")  # a menu card answered another way
    cm.add_argument("--id", required=True)
    cm.add_argument("--from", dest="from_agent", required=True)
    cm.add_argument("--reason", default="", help="required for CLI-minted menu cards: the actual basis")
    nt = sub.add_parser("note")   # author-only annotation, appended; never re-notifies
    nt.add_argument("--id", required=True)
    nt.add_argument("--from", dest="from_agent", required=True)
    nt.add_argument("--text", required=True)
    args = p.parse_args(argv)
    if getattr(args, "summary_file", None) is not None:
        try:
            args.summary = _read_summary_file(args.summary_file)
        except ValueError as e:
            p.error(str(e))
    if args.cmd == "history":
        if args.before_id and not args.before:
            p.error("--before-id names a place only together with --before")
        try:
            if args.before is not None:     # a cursor keeps the stamp as written; a bare bound is normalized to UTC
                args.before = (_history_cursor_stamp if args.before_id else _history_stamp)(args.before)
        except argparse.ArgumentTypeError as e:
            p.error(f"--before: {e}")
    try:
        # Outward-action ledger backstop: a lost claim becomes uncertain and an unreconciled asked row
        # meets its card's answer on ANY later invocation. Never a reason to block the verb.
        import outward_ledger
        outward_ledger.sweep()
    except Exception as e:  # noqa: BLE001
        print(f"[approval] outward ledger sweep skipped: {type(e).__name__}: {e}", file=sys.stderr)
    store = _store(); store.migrate()

    if args.cmd == "request":
        if not _authorship_guard(args.from_agent):
            return 4
        # A link is one button on the card; a long URL in the prose is moved into it (card_link.guard_text), so the
        # card's text never shows a URL the phone can neither tap nor copy (operator report 2026-12-31). A reply
        # card's summary opens with the exact text the person signs (--send-payload), so it is left as written.
        import card_link
        try:
            link = card_link.from_args(args.link_url, args.link_label)
            texts = {"question": args.question} if args.send_payload else {"question": args.question,
                                                                            "summary": args.summary}
            texts, link = card_link.guard_text(texts, link, {"question": "the question", "summary": "--summary"})
        except card_link.LinkError as e:
            print(f"[approval] bad link: {e}", file=sys.stderr)
            return 2
        args.question = texts["question"]
        if "summary" in texts:
            args.summary = texts["summary"]
        opts = None
        if args.options:
            raw_opts = args.options.strip()
            if raw_opts.startswith("["):
                try:
                    parsed = json.loads(raw_opts)
                    if isinstance(parsed, list):
                        opts = [str(o).strip() for o in parsed if str(o).strip()]
                except Exception:
                    opts = None
            if opts is None:
                opts = [o.strip() for o in raw_opts.split(",") if o.strip()]
            if not opts:
                opts = None
        if opts:                      # the option labels the card shows: no long URL in them either
            try:
                guarded, link = card_link.guard_text({str(i): o for i, o in enumerate(opts)}, link,
                                                     {str(i): f"--options label {i + 1}" for i in range(len(opts))})
            except card_link.LinkError as e:
                print(f"[approval] bad link: {e}", file=sys.stderr)
                return 2
            opts = [guarded[str(i)] for i in range(len(opts))]

        menu, kind = None, None
        if args.menu_json:
            try:
                menu = json.loads(args.menu_json)
                if not isinstance(menu, dict) or not isinstance(menu.get("options"), list):
                    raise ValueError("menu must be an object with an options list")
            except ValueError as e:
                print(f"[approval] bad --menu-json: {e}", file=sys.stderr)
                return 2
            b = menu.get("bridge")
            if isinstance(b, dict) and b.get("kind") in ("gate", "gate_grant"):
                # Task 7a: only the safety gate files permission cards and grant proposals. A forged one could
                # dress up an agent's own pending grant as something else and have it confirmed.
                print("[approval] bad --menu-json: bridge kind 'gate'/'gate_grant' is reserved for the "
                      "safety gate (use `orchestra grant propose`)", file=sys.stderr)
                return 2
            # Its question, part questions and option labels / details / descriptions (_menu_text_refs).
            try:
                _, link = _guard_refs(_menu_text_refs(menu, "--menu-json"), card_link.guard_text, link)
            except card_link.LinkError as e:
                print(f"[approval] bad link: {e}", file=sys.stderr)
                return 2
            kind = "menu"
            if opts is None:   # legacy renderers see the labels
                opts = [str(o.get("label", "")) for o in menu["options"] if isinstance(o, dict)]
        elif opts and opts not in (["approve", "deny", "hold"], ["approve", "deny"]):
            # Auto-synthesize menu object for custom options so Watch / iOS client render option buttons
            kind = "menu"
            free_text_classes = ("type something", "write-in", "write in", "custom answer", "other")
            menu_opts = []
            has_free_text = False
            for i, opt in enumerate(opts):
                lbl = str(opt).strip().rstrip(".").lower()
                is_ft = any(lbl.startswith(c) for c in free_text_classes) or lbl in free_text_classes
                if is_ft:
                    has_free_text = True
                menu_opts.append({"n": str(i + 1), "label": opt, "input_kind": "free_text" if is_ft else "direct"})

            if not has_free_text:
                menu_opts.append({"n": str(len(menu_opts) + 1), "label": "Other / Write-in...", "input_kind": "free_text"})
                opts.append("Other / Write-in...")

            menu = {
                "question": args.question,
                "options": menu_opts,
            }
        if args.category:
            hits = _parse_categories(args.category)
            if hits is None:
                return 2
            if menu is None:
                print("[approval] --category needs a menu card: pass --options or --menu-json "
                      "(a plain approve/deny card has nowhere to keep it)", file=sys.stderr)
                return 2
            menu["gate_hits"] = hits
        if args.default_option is not None:
            d = str(args.default_option).strip()
            if menu is not None:
                valid = [str(o.get("n")) for o in menu.get("options") or []
                         if isinstance(o, dict) and o.get("input_kind") not in ("free_text", "chat")]
            else:
                valid = ["approve", "deny"]
            if d not in valid:
                print(f"[approval] bad --default {d!r}: pick one of {', '.join(valid) or '(none)'}",
                      file=sys.stderr)
                return 2
            args.default_option = d
        action = None
        if args.action or args.material_args:
            if not (args.action and args.material_args):
                print("[approval] --action and --material-args go together", file=sys.stderr)
                return 2
            import outward_ledger
            try:
                material = json.loads(args.material_args)
                if not isinstance(material, dict):
                    raise ValueError("--material-args must be a JSON object")
                action_hash = outward_ledger.canonical_hash(args.action, material)
            except ValueError as e:
                print(f"[approval] bad --material-args: {e}", file=sys.stderr)
                return 2
            run_on = [o.strip() for o in str(args.run_on or "approve").split(",") if o.strip()] or ["approve"]
            # V7c: the hash already has a row. asked/approved -> that card is the answer (idempotent
            # re-requesters keep working, like the op_key dedupe). executing / unreleased uncertain ->
            # refused: nothing files a second run of an action that is running or may have run.
            live = outward_ledger.live_row(action_hash=action_hash)
            if live is not None:
                if live["state"] in ("asked", "approved") and live.get("card_id"):
                    print(f"[approval] {args.action} {action_hash[:12]} is already {live['state']} on card "
                          f"{live['card_id']}: no second card", file=sys.stderr)
                    print(live["card_id"])
                    return 0
                print(f"REFUSED: {action_hash[:12]} is {live['state']}: release it or wait", file=sys.stderr)
                return 3
            action = (args.action, material, run_on, action_hash)
        # create() says whether it inserted a card or handed an existing one back (op_key dedupe, re-card
        # guard): only a card THIS call made may ever be voided below. A pre-read cannot tell: two
        # requesters can both pre-read nothing, and the loser would then void the winner's live card.
        evidence = None
        if args.send_payload:
            if action is not None:
                print("[approval] --send-payload and --action do not go together", file=sys.stderr)
                return 2
            import send_approval
            raw = args.send_payload
            try:
                if raw.startswith("@"):
                    with open(raw[1:], encoding="utf-8") as f:
                        raw = f.read()
                payload = send_approval.validate_payload(json.loads(raw))
            except (OSError, ValueError) as e:
                print(f"[approval] bad --send-payload: {e}", file=sys.stderr)
                return 2
            labels = [str(o.get("label")) for o in (menu or {}).get("options") or []] if isinstance(menu, dict) else []
            if send_approval.SEND_LABEL not in labels:
                print(f"[approval] --send-payload needs an option labelled {send_approval.SEND_LABEL!r}", file=sys.stderr)
                return 2
            if args.delegated_by:
                print("[approval] --send-payload and --delegated-by do not go together: the summary must open with "
                      "the reply the person signs", file=sys.stderr)
                return 2
            if not send_approval.text_is_shown(payload, args.summary):
                print(f"[approval] --summary must open with {send_approval.REPLY_PREFIX!r} + the whole --send-payload "
                      "text (then the end or a blank line): the person signs what the card shows", file=sys.stderr)
                return 2
            send_n = [str(o.get("n")) for o in menu.get("options") or [] if str(o.get("label")) == send_approval.SEND_LABEL]
            if args.default_option is not None and str(args.default_option) in send_n:
                print(f"[approval] --default cannot be {send_approval.SEND_LABEL!r}: only a person sends",
                      file=sys.stderr)
                return 2
            evidence = {"send": payload}
        if link is not None:                    # served as the row's top-level `link` (card_link)
            evidence = {**(evidence or {}), "link": link}
        report = {}
        rid = store.create(from_agent=args.from_agent, question=args.question,
                           worker_kind=args.worker_kind, op_key=args.op_key,
                           thread_key=args.thread_key, options=opts,
                           summary=_stamp_delegation(args.summary, args.delegated_by),
                           risk_level=args.risk_level,
                           reversibility=args.reversibility, feature=args.feature,
                           kind=kind, menu=menu,
                           seat_id=args.seat_id, run_id=args.run_id,
                           generation=args.generation, seat_epoch=args.seat_epoch,
                           provider=args.provider,
                           provider_session_id=args.provider_session_id,
                           process_instance_id=args.process_instance_id,
                           process_lease_id=args.process_lease_id,
                           origin=args.origin, urgency=args.urgency, evidence=evidence,
                           default_option=args.default_option, report=report)
        if action is not None:
            # The ledger row, pointed at the id create() returned, and evidence.action mirrored onto that
            # card (D4) by ask() itself. create() may hand back an EXISTING card (op_key dedupe, or the
            # re-card guard): a card approves exactly ONE outward action, so an existing card that already
            # carries a different action, or one that is no longer pending, gets no ledger row and is
            # never voided (it is legitimately there for its own action). A card this call created is
            # voided whenever the ledger refuses its row: a pending card with no row could run unledgered.
            name, material, run_on, action_hash = action
            created_new = bool(report.get("inserted"))
            card = store.get(rid) or {}
            if card.get("status") != "pending":
                # create()'s re-card guard (RECARD_GUARD_S) returns a RECENT same-op_key card whatever its
                # status: an already-answered card must never carry a new action (its one answer is spent).
                from approval_schema import RECARD_GUARD_S
                from datetime import datetime, timezone
                try:
                    age = (datetime.now(timezone.utc) - datetime.fromisoformat(card["created_at"])).total_seconds()
                except (KeyError, TypeError, ValueError):
                    age = 0
                wait = max(0, int(RECARD_GUARD_S - age))
                print(f"REFUSED: op-key {args.op_key} re-card guard returned {card.get('status') or 'missing'} card "
                      f"{rid}; wait {wait}s or use a new --op-key", file=sys.stderr)
                return 3
            held = outward_ledger.card_live_row(rid)
            if held is not None and held["action_hash"] != action_hash:
                print(f"REFUSED: card {rid} already carries action {held['action_hash'][:8]} ({held['state']}); "
                      f"file a new card with a different --op-key", file=sys.stderr)
                return 3
            try:
                outward_ledger.ask(name, material, card_id=rid, actor=args.from_agent, run_on=run_on)
            except outward_ledger.CardBusy as e:
                # The card demonstrably carries a live row for another requester's action: it is THEIR
                # live card (a concurrent requester can reach here on a card it did not make, whatever
                # it believes). Touch nothing.
                print(f"REFUSED: card {rid} already carries action {e.existing_hash[:8]} ({e.state}); file a new "
                      f"card with a different --op-key", file=sys.stderr)
                return 3
            except outward_ledger.DuplicateAction as e:
                live = e.row                      # the row that holds the hash, as the ledger saw it
                if created_new:
                    _void_superseded(store, rid, args.from_agent, live.get("card_id"))
                if live.get("state") in ("asked", "approved") and live.get("card_id"):
                    print(f"[approval] {name} {action_hash[:12]} is already {live['state']} on card "
                          f"{live['card_id']}: no second card", file=sys.stderr)
                    print(live["card_id"])
                    return 0
                print(f"REFUSED: {action_hash[:12]} is {e.state}: release it or wait", file=sys.stderr)
                return 3
            except outward_ledger.LedgerRefused as e:
                if created_new:
                    _void_superseded(store, rid, args.from_agent, None)
                print(f"REFUSED: {e.reason} (state: {e.state})", file=sys.stderr)
                return 3
        try:
            notify(rid, store=store)            # primary trigger: instant push
        except Exception as e:  # noqa: BLE001 — cron backstop will re-notify
            print(f"[approval] notify deferred to backstop: {e}", file=sys.stderr)
        print(rid)
        return 0
    if args.cmd == "complete":
        if not _authorship_guard(args.from_agent):
            return 4
        # The same link guard as request (card_link): a long URL in the title or brief moves into the card's one
        # button. --evidence-url entries are links already and --evidence-test is verbatim proof: both as given.
        import card_link
        try:
            link = card_link.from_args(args.link_url, args.link_label)
            texts, link = card_link.guard_text({"question": args.question, "summary": args.summary}, link,
                                               {"question": "the title", "summary": "--summary"})
        except card_link.LinkError as e:
            print(f"[approval] bad link: {e}", file=sys.stderr)
            return 2
        args.question, args.summary = texts["question"], texts["summary"]
        urls = []
        for u in args.evidence_url:
            label, _, url = u.partition("=")
            if url:
                urls.append({"label": label.strip(), "url": url.strip()})
            else:
                urls.append({"label": "Link", "url": u.strip()})
        evidence = {"tests": args.evidence_test, "urls": urls, "verified": bool(args.verified)}
        if link is not None:                    # served as the row's top-level `link` (card_link)
            evidence["link"] = link
        rid = store.create(from_agent=args.from_agent, question=args.question,
                           worker_kind="pane", thread_key=args.thread_key,
                           options=["accept", "respond"],
                           summary=_stamp_delegation(args.summary, args.delegated_by),
                           feature=args.feature,
                           kind="completion", evidence=evidence)
        try:
            notify(rid, store=store)
        except Exception as e:  # noqa: BLE001 — cron backstop will re-notify
            print(f"[approval] notify deferred to backstop: {e}", file=sys.stderr)
        print(rid)
        return 0
    if args.cmd == "human-task":
        if not _authorship_guard(args.from_agent):
            return 4
        # §4 dedup: resolve --blocks. A PENDING apr_/qnr_ means "you're already
        # carded" -> REFUSE (no double-card); a perm: means "already carded by a
        # live permission prompt" -> REFUSE; a resolved/unknown id or any other
        # value is a context-only label -> allow.
        blocks = args.blocks
        if blocks:
            if blocks.startswith("perm:"):
                print(f"[approval] refused: {blocks} — you're already carded by a live "
                      f"permission prompt; answer it in your pane (/agent-key).",
                      file=sys.stderr)
                return 3
            if blocks.startswith("apr_"):
                ref = store.get(blocks)
                if ref is not None and ref.get("status") == "pending":
                    print(f"[approval] refused: {blocks} is still pending — you are "
                          f"already the surface; park on it (no double-card).",
                          file=sys.stderr)
                    return 3
            elif blocks.startswith("qnr_"):
                qref = _qstore().get(blocks)
                if qref is not None and qref.get("status") == "pending":
                    print(f"[approval] refused: {blocks} is still pending — you are "
                          f"already the surface; park on it (no double-card).",
                          file=sys.stderr)
                    return 3
        # The same link guard as request (card_link). This is where a "sign in at <URL>" blocker goes: a long URL in
        # the task, summary or --blocks label moves into the card's one button (evidence.link).
        import card_link
        try:
            link = card_link.from_args(args.link_url, args.link_label)
            texts, link = card_link.guard_text({"task": args.task, "summary": args.summary, "blocks": blocks}, link,
                                               {"task": "--task", "summary": "--summary", "blocks": "--blocks"})
        except card_link.LinkError as e:
            print(f"[approval] bad link: {e}", file=sys.stderr)
            return 2
        args.task, args.summary, blocks = texts["task"], texts["summary"], texts["blocks"]
        evidence = args.evidence
        if link is not None:                    # merged into --evidence (a JSON object), served as `link`
            try:
                ev = json.loads(evidence) if evidence else {}
            except ValueError:
                ev = None
            if not isinstance(ev, dict):
                print("[approval] bad link: --evidence must be a JSON object to carry the card's link "
                      "(--link-url or a long URL in the text)", file=sys.stderr)
                return 2
            evidence = {**ev, "link": link}
        task_md = _human_task_title(args.task, args.delegated_by, args.feature)
        rid = store.create(from_agent=args.from_agent, question=task_md,
                           worker_kind=args.worker_kind, op_key=args.op_key,
                           options=["done", "cant", "snooze"], feature=args.feature,
                           kind="human_task", block_task=task_md, blocks_what=blocks,
                           summary=args.summary, evidence=evidence,
                           urgency=args.urgency)
        try:
            notify(rid, store=store)            # primary trigger: instant push
        except Exception as e:  # noqa: BLE001 — cron backstop will re-notify
            print(f"[approval] notify deferred to backstop: {e}", file=sys.stderr)
        print(rid)
        return 0
    if args.cmd == "patch":
        # Additive in-place update of a pending human_task row (commitment reshape /
        # backfill). SILENT: no approval_notify (gm guardrail — never re-notify an
        # already-delivered card). question mirrors block_task in the store.
        fields = {}
        for k in ("feature", "block_task", "blocks_what", "summary", "evidence"):
            v = getattr(args, k, None)
            if v is not None:
                fields[k] = v
        # The caller must be who --from says (interposer guard, as request/human-task/questionnaire);
        # then the store checks that seat is the author, its current generation, or gm.
        if not _authorship_guard(args.from_agent, advice=False):
            # the guard's generic advice (--delegated-by) does not exist for patch: say what does
            print(f"REFUSED: only the author of {args.id} or gm may patch it; patch with --from set to your "
                  f"own seat (if you are the author or gm), otherwise ask that seat", file=sys.stderr)
            return 4
        ok = store.update_fields(args.id, caller=args.from_agent, **fields)
        if not ok:
            # Say why: a silent exit 4 had a client agent retry the same patch for several turns.
            print(f"REFUSED: {_patch_refusal(store, args.id, fields, caller=args.from_agent)}", file=sys.stderr)
        print(args.id if ok else "")
        return 0 if ok else 4
    if args.cmd == "retire":
        # A PENDING card that is no longer needed (superseded, done another way, obsolete):
        # status 'retired' with who/why/what replaced it, out of the pending feed, kept in
        # history. Only the author, its current generation, or gm. A kind='menu' row only once its
        # menu is gone (approval_schema.menu_gone); never a safety-gate card.
        # Sends NO notification and resumes nothing: it is not an answer (operator ruling
        # 2026-10-10, gm msg_c16b5264 / msg_3f3a4d05).
        if args.id.startswith("qnr_"):
            qs = _qstore(); qs.migrate()     # applies the armed retire columns to questionnaires
            ok, why = qs.retire(args.id, args.from_agent, args.reason, args.superseded_by)
        else:
            ok, why = store.retire(args.id, args.from_agent, args.reason, args.superseded_by,
                                   read_pane=read_pane_menu, has_session=tmux_has_session)
        if ok:
            print(args.id)
            return 0
        print(f"REFUSED: {why}", file=sys.stderr)
        return 4
    if args.cmd == "reopen":
        # retired -> pending, retire columns cleared, a RE-OPENED history line; gm only. Sends NO
        # notification (notified_at untouched) and resumes nothing.
        if args.id.startswith("qnr_"):
            print("REFUSED: re-open covers approval cards (apr_) only; a questionnaire is not re-opened",
                  file=sys.stderr)
            return 4
        if not _authorship_guard(args.from_agent):
            return 4
        ok, why = store.reopen(args.id, args.from_agent, args.reason, ledger_has_card=_ledger_has_card)
        if ok:
            print(args.id)
            return 0
        print(f"REFUSED: {why}", file=sys.stderr)
        return 4
    if args.cmd == "reopen-voice":
        # A card the register peer (friday) answered by voice goes back to pending and its author is told to undo
        # what it started. The person's act: the API bridge passes his session's --peer, and any agent caller (an id
        # or a runtime in the chain) is refused in watch_gateway.voice_reopen.
        _wg = _import_gateway()            # its import banners must not reach stdout: the API bridge parses it whole
        out = _wg.voice_reopen(store, args.id, args.why, caller=lambda: _peer_caller(args))
        print(json.dumps({k: v for k, v in out.items()}, default=str))
        return 0 if out.get("ok") else 4
    if args.cmd == "repush":
        # Same row, new title, pending again (an answered + resumed card keeps its answer in the history), then
        # one push per (card, seq). Exit 0 = pushed now or before, or the card was answered since (nothing to
        # push); 6 = the card is updated but nothing went out yet (quiet hours, no device, ntfy down, or another
        # try of this --seq is running): the backstop delivers the card's push, and a retry with the same --seq
        # never pushes twice; 7 = an earlier try of this --seq died mid-send and may have gone: this seq is never
        # resent and nothing is needed (the backstop owns the card's one allowed resend); 4 = refused.
        if args.id.startswith("qnr_"):
            print("REFUSED: repush covers approval cards (apr_) only", file=sys.stderr)
            return 4
        if not _authorship_guard(args.from_agent):
            return 4
        # A repush changes only the title and stores no link: a long URL in it is refused (card_link.guard_fixed),
        # unless it is the link the card was filed with, which its button already opens.
        import card_link
        try:
            args.title = card_link.guard_fixed({"title": args.title}, card_link.row_link(store.get(args.id)),
                                               {"title": "--title"}, what="a repush")["title"]
        except card_link.LinkError as e:
            print(f"[approval] bad link: {e}", file=sys.stderr)
            return 2
        ok, why, seq, changed = store.repush(args.id, args.from_agent, args.title, seq=args.seq,
                                             ledger_has_card=_ledger_has_card, if_answered_at=args.if_answered_at)
        if not ok:
            print(f"REFUSED: {why}", file=sys.stderr)
            return 4
        import approval_notify
        pushed = approval_notify.repush_notify(args.id, seq, store=store)
        print(json.dumps({"id": args.id, "seq": seq, "card": "updated" if changed else "unchanged (retry)",
                          "push": pushed}))
        return 0 if pushed in ("sent", "already", "not_pending") else 7 if pushed == "uncertain" else 6
    if args.cmd == "close-menu":
        # A PENDING kind='menu' card whose question was answered another way. Bridge rows: the
        # owner pane is READ (capture only, never keys) and a menu still on screen refuses.
        # CLI-minted rows: no pane read, --reason states the basis. -> 'resolved_elsewhere'.
        if not _authorship_guard(args.from_agent):
            return 4
        ok, why, note = store.close_menu(args.id, args.from_agent, args.reason, read_pane_menu)
        if ok:
            print(f"{args.id} closed: {note}")
            return 0
        print(f"REFUSED: {why}", file=sys.stderr)
        return 4
    if args.cmd == "note":
        # AUTHOR-ONLY timestamped annotation, appended. Works on apr_ (every kind) and qnr_.
        # When a card's facts turn out wrong, the honest correction is a note that leaves the
        # original visible beside it. (A card that is no longer NEEDED is retired instead.)
        # Never re-notifies and never touches status or any answer.
        if _canon(args.from_agent) in OPERATOR_IDENTITIES:
            # the operator annotates from the dashboard; a seat typing --from operator would put
            # words in the operator's name on any card
            print(f"REFUSED: --from {args.from_agent}: the operator's identity is never taken from the CLI",
                  file=sys.stderr)
            return 4
        if not _authorship_guard(args.from_agent):
            return 4
        if args.id.startswith("qnr_"):
            ok, why = _qstore().append_note(args.id, args.from_agent, args.text)
        else:
            ok, why = store.append_note(args.id, args.from_agent, args.text)
        if ok:
            print(args.id)
            return 0
        print(f"REFUSED: {why}", file=sys.stderr)
        return 4
    if args.cmd == "get":
        row = store.get(args.id)
        if row is None and args.id.startswith("qnr_"):
            # gm-gen13's first-hour catch (msg_564caceb): this verb CREATES
            # questionnaires but could not READ them back — a verify path blind
            # to its own writes is the check-that-cannot-fail-independently
            # class in miniature. qnr ids live in the questionnaire store.
            row = _qstore().get(args.id)
        if row is None:
            print(json.dumps({"error": "not found", "id": args.id}))
            return 1
        from approval_schema import voice_quote
        q = voice_quote(row)
        if q is not None:
            row = {**row, "answer_quote": q}     # this answer's own voice words, exactly as kept (friday re-reads them)
        from approval_schema import reopened_from_surface
        rf = reopened_from_surface(row)
        if rf is not None:
            row = {**row, "reopened_from_surface": rf}   # reopened after a voice answer: friday never decides it again
        print(json.dumps(row, indent=2, default=str))
        return 0
    if args.cmd == "ack":
        ok = store.ack(args.id)
        if not ok:
            # Idempotent: the pipeline may have self-acked the row
            # already (a live menu replay, approval_resume path A). The approval_resolved text tells
            # the agent to ack, so already-acked is success, not an error. Never-answered still fails.
            cur = store.get(args.id) or {}
            if cur.get("status") == "resumed" and cur.get("resume_acked_at"):
                print(json.dumps({"acked": True, "already": True, "id": args.id}))
                return 0
        print(json.dumps({"acked": ok, "id": args.id}))
        return 0 if ok else 1
    if args.cmd == "questionnaire":
        if not _authorship_guard(args.from_agent):
            return 4
        # watch_gateway prints import-time banners to STDOUT (and drags the whole gateway +
        # Arturo stack in); keep stdout JSON-only for CLI consumers (same fix as the "answer"
        # and "pending" branches).
        _saved_stdout = sys.stdout
        try:
            sys.stdout = sys.stderr
            import watch_gateway as _wg
        finally:
            sys.stdout = _saved_stdout
        raw = args.questions_json
        if raw.startswith("@"):
            with open(os.path.expanduser(raw[1:])) as f:
                raw = f.read()
        try:
            questions = json.loads(raw)
            if not isinstance(questions, list) or not questions:
                raise ValueError("questions must be a non-empty list")
        except ValueError as e:
            print(f"[approval] bad --questions-json: {e}", file=sys.stderr)
            return 2
        if len(questions) > 20:
            print("[approval] max 20 questions (v1)", file=sys.stderr)
            return 2
        for i, q in enumerate(questions, 1):
            if not isinstance(q, dict) or not q.get("prompt"):
                print(f"[approval] question {i} needs a prompt", file=sys.stderr); return 2
            kind = q.get("kind", "free_text")
            if kind not in ("menu", "free_text"):
                print(f"[approval] question {i} kind must be menu|free_text", file=sys.stderr); return 2
            if kind == "menu":
                menu = q.get("menu") or {}
                opts = menu.get("options") or []
                if not opts or len(opts) > 10:
                    print(f"[approval] question {i} menu needs 1-10 options", file=sys.stderr); return 2
                for idx, o in enumerate(opts):
                    if "n" not in o:
                        o["n"] = str(idx + 1)
                _wg.stamp_input_kinds(menu)             # THE one classifier
                for o in opts:
                    if len(str(o.get("label", ""))) > 600:
                        print(f"[approval] question {i} label >600ch", file=sys.stderr); return 2
                    if (o.get("input_kind") or "direct") == "chat":
                        print(f"[approval] question {i}: chat options are excluded "
                              f"from questionnaires (F1)", file=sys.stderr); return 2
        # No raw long URL in the card's text (card_link). A questionnaire has no link button (its table keeps no
        # evidence), so a long URL in its title, summary, question prompts or option texts is refused, never kept.
        import card_link
        refs = [(vars(args), "title", "--title"), (vars(args), "summary", "--summary")]
        for i, q in enumerate(questions, 1):
            refs.append((q, "prompt", f"--questions-json question {i} prompt"))
            if isinstance(q.get("menu"), dict):
                refs.extend(_menu_text_refs({"options": q["menu"].get("options")}, f"--questions-json question {i}"))
        try:
            _guard_refs([r for r in refs if isinstance(r[0].get(r[1]), str)], card_link.guard_fixed,
                        what="a questionnaire")
        except card_link.LinkError as e:
            print(f"[approval] bad link: {e}", file=sys.stderr)
            return 2
        qstore = _qstore(); qstore.migrate()
        qid = qstore.create(from_agent=args.from_agent, title=args.title, questions=questions,
                            summary=_stamp_delegation(args.summary, args.delegated_by),
                            thread_key=args.thread_key, op_key=args.op_key,
                            feature=args.feature, worker_kind=args.worker_kind, urgency=args.urgency)
        # Instant push (spec §5: title + "N questions", no per-question actions);
        # the card also arrives via the pending feed (pseudo-row) + SSE. PARK now.
        try:
            from approval_notify import notify_questionnaire
            notify_questionnaire(qid, store=qstore)
        except Exception as e:  # noqa: BLE001 — cron backstop will re-notify
            print(f"[approval] notify deferred to backstop: {e}", file=sys.stderr)
        print(qid)
        return 0
    if args.cmd == "qack":
        qs = _qstore()
        ok = qs.ack(args.id)
        if not ok:
            # Idempotent, like `ack` above: a verified live delivery acks the questionnaire itself
            # (questionnaire_resume.deliver), so the agent's own ack after reading the answers finds
            # it already done. That is success, not an error. Never-answered still fails.
            cur = qs.get(args.id) or {}
            if cur.get("status") == "resumed" and cur.get("resume_acked_at"):
                print(json.dumps({"acked": True, "already": True, "delivered": True, "id": args.id}))
                return 0
        print(json.dumps({"acked": ok, "id": args.id}))
        return 0 if ok else 1
    if args.cmd == "expire-sweep":
        # gm msg_86bcc168 item 4: past-expiry PENDING rows kept status 'pending' forever and
        # the author was never told (expire_due had no caller). Dry-run by default; --apply
        # writes + notifies. The `pending` feed is deliberately NOT filtered by expiry: the
        # API does not filter either (28/28 returned live), and the operator ruled nothing expires.
        dry = not args.apply
        rows = store.expire_due(dry_run=dry, notify_fn=None if dry else _expiry_notice)
        from approval_config import EXPIRE_PENDING as _ep
        print(json.dumps({"dry_run": dry, "gate_expire_pending": bool(_ep),
                          "due" if dry else "expired_rows": rows,
                          "expired": 0 if dry else len(rows),
                          "notified": 0 if dry else sum(1 for r in rows if r.get("notified"))},
                         default=str))
        return 0
    if args.cmd == "pending":
        # The canonical pending feed the web dashboard reads (SPEC R5 §2.3
        # dual-read: the web GET unions THIS with the frozen filesystem store).
        # Same rows, same options-decoding the gateway's /pending-approvals uses
        # — one feed, N transports. Read-only; never mutates.
        #
        # gm-mine-menu-card seam 1: additively carry the structured `menu` blob
        # (question/options[{n,label,input_kind}]) alongside the pre-existing
        # flat `options` (label strings) column, using the SAME parser the
        # gateway's /pending-approvals uses (menu_parse, which watch_gateway
        # re-exports as _menu), so a kind='menu' row round-trips identically
        # through both transports. No existing field changes shape; `menu` is
        # None for non-menu rows. Not via `import watch_gateway`: this branch
        # runs on every dashboard notifications poll, and that import loaded the
        # whole gateway, the voice bridge and Arturo each time (and printed
        # Arturo's start-up lines into the API's log).
        rows = store.pending_to_notify()
        out = [_feed_row(r) for r in rows]
        # --grep / --mine: the "has the operator already been asked" check. The default feed is a
        # large JSON blob; a seat that free-text-greps it can miss the card it wants among many
        # hits, conclude there is none, and ask the operator AGAIN. One line per hit is the point:
        # the answer has to be readable without scrolling. The default JSON output is unchanged.
        if args.grep or args.mine:
            # EVERY pending kind: the approvals feed already carries approval / menu / human_task
            # rows; pending questionnaires live in their own store and join here as search-only rows.
            hits = list(out)
            try:
                for q in _qstore().list_pending():
                    hits.append({"id": q.get("id"), "from_agent": q.get("from_agent"),
                                 "question": q.get("title"), "summary": q.get("summary"),
                                 "feature": q.get("feature"), "kind": "questionnaire"})
            except Exception as e:  # noqa: BLE001 — say so rather than silently searching fewer kinds
                print(f"[approval] questionnaires NOT searched ({e}); a qnr_ card would not show",
                      file=sys.stderr)
            if args.mine:
                want = _canon_author(args.mine)
                hits = [r for r in hits if _canon_author(r.get("from_agent") or "") == want]
            ranked = False
            if args.grep:
                needle = args.grep.lower()
                exact = [r for r in hits
                         if needle in " ".join(str(r.get(k) or "")
                                               for k in ("id", "from_agent", "question", "summary", "feature",
                                                         "block_task", "blocks_what")).lower()]
                # A topic the operator names in their own words ("the cloud bill") rarely appears verbatim in
                # a card. No exact hit: rank the cards by the topic's words instead (title 3, feature 2,
                # summary/blocks 1), best 5, so a seat can still name the card's id (card chip, 2026-12-31).
                # Never under --json: a caller parsing hits must not read a loose match as "already asked".
                if not exact and not args.json:
                    exact, ranked = _rank_by_words(hits, args.grep), True
                hits = exact
            if args.json:                    # the filtered hits, as JSON (never the whole feed)
                print(json.dumps(hits, default=str))
                return 0
            if ranked and hits:
                # On stdout, ahead of the lines, so no reader takes a loose match for an exact one.
                print(f"~ no card contains {args.grep!r}; NOT an exact match, the {len(hits)} closest by its words:")
            for r in hits:
                # collapse whitespace so a multi-line question stays ONE line; NOT truncated:
                # truncating can hide the very phrase the caller searched for.
                q = " ".join(str(r.get("question") or "").split())
                print(f"{'~ ' if ranked else ''}{r['id']} | {r.get('from_agent') or '-'} | "
                      f"{r.get('feature') or '-'} | {q}")
            if not hits or ranked:
                print(f"[approval] no pending card matches "
                      f"{'--mine ' + args.mine if args.mine else ''}"
                      f"{' ' if args.mine and args.grep else ''}"
                      f"{'--grep ' + args.grep if args.grep else ''}"
                      f" -- the operator has NOT been asked this, as far as the pending feed shows"
                      f" (searched pending approval, menu, human_task and questionnaire cards by id, author,"
                      f" question/title, summary, feature, task and blocks)",
                      file=sys.stderr)
            return 0
        print(json.dumps(out, default=str))
        return 0
    if args.cmd == "history":
        # The answered-card history the web dashboard reads (api/src/routes/_canonical-approvals.ts
        # readCanonicalHistory): the same ended rows the gateway's GET /history serves the phone. Read-only.
        print(json.dumps(_history_rows(store, args.limit, before=args.before, since=args.since,
                                       agent=args.agent, before_id=args.before_id), default=str))
        return 0
    if args.cmd == "answer" and args.on_behalf_of:
        return _answer_on_behalf(args, store)
    if args.cmd == "answer":
        # Land a web answer through the ONE shared state machine (§5). The web
        # route provides no validation of its own — everything (menu/option/
        # free-text/qnr_/perm: rules + record_answer -> fire_resume) happens in
        # watch_gateway.apply_answer, the SAME core the gateway uses. fire=True:
        # the resume fires synchronously here (no event loop to defer to).
        # watch_gateway prints import-time banners to STDOUT (intent router,
        # etc.); redirect stdout->stderr across the import so stdout stays
        # JSON-only for the shell-caller (the Node route parses stdout).
        _saved_stdout = sys.stdout
        try:
            sys.stdout = sys.stderr
            import watch_gateway as _wg
        finally:
            sys.stdout = _saved_stdout
        # R7d: forward the provenance tags into the ONE core. The web bridge
        # passes `--surface web --answered-by operator` (it holds the authenticated
        # web session, so asserting 'operator' is trusted). On the DEFAULT agent_cli
        # edge `--answered-by` is self-asserted — the same content-vs-authorship
        # plane as `from_agent` (spec §4.1): an agent may pass any principal, so
        # this value MUST NEVER be read as authenticated. It binds to a verified
        # seat identity only at R8; until then it is audit provenance, never authz.
        # friday_voice (the register peer relays the person's spoken answer): his own words ride with it, or nothing
        # is answered; a quote on any other surface is refused rather than silently dropped.
        from approval_schema import VOICE_SURFACE
        quote = args.quote          # kept byte-for-byte: friday compares its read-back exactly
        if args.surface == VOICE_SURFACE:
            if not (quote or "").strip():
                print(json.dumps({"ok": False, "error": "friday_voice needs --quote (the person's own words)"}))
                return 2
            if args.answered_by != "operator":
                print(json.dumps({"ok": False, "error": "friday_voice relays the operator's answer: "
                                                        "--answered-by operator"}))
                return 2
        elif args.quote is not None:
            print(json.dumps({"ok": False, "error": "--quote is for --surface friday_voice only"}))
            return 2
        result = _wg.apply_answer(store, args.rid, args.answer, text=args.text,
                                  option_n=args.option_n, answer_text=args.answer_text,
                                  fire=True, surface=args.surface,
                                  answered_by=args.answered_by,
                                  caller=lambda: _peer_caller(args),
                                  **({"quote": quote} if args.surface == VOICE_SURFACE else {}))
        result.pop("resume_row", None)   # not JSON-relevant to the caller
        print(json.dumps(result, default=str))
        # Tell the chats it was answered from (#988, scripts/card_chat_notice.py): the gateway does this for the app;
        # this is the web dashboard's lane. Only an applied answer from a person's surface.
        if (result.get("ok") and result.get("applied") and not result.get("snoozed")
                and args.surface in ("web", "chat")):
            _spawn_card_notice(result.get("id") or args.rid, args.chat_seat, answer=args.answer,
                               option_n=args.option_n,
                               text=bool(args.answer_text if args.answer == "option" else args.text))
        if result.get("error") == "agent_cannot_answer_gate_card":
            import answer_caller
            print(f"[approval] REFUSED: only a person can answer this permission card "
                  f"({answer_caller.REFUSAL_TEXT.get(result.get('why'), result.get('why'))}). "
                  f"It stays waiting for them.", file=sys.stderr)
            return 4
        if result.get("error") == "agent_cannot_send":
            import answer_caller
            print(f"[approval] REFUSED: only a person can send this reply "
                  f"({answer_caller.REFUSAL_TEXT.get(result.get('why'), result.get('why'))}). "
                  f"It stays waiting for them.", file=sys.stderr)
            return 4
        return 0 if result.get("ok") else 1

if __name__ == "__main__":
    sys.exit(main())
