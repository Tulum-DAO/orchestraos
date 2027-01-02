"""gm_answers.py — gm's answer to a question a voice call asked lands in that call's chat thread, once.

gm_command (arturo-proxy.py _ask_brain) sends gm ONE msg_store message per question, tagged in its metadata with the
call (voice_call) and the page thread it was asked from (thread_id). A reply within the bounded wait is spoken in the
call; a later one used to sit in msg_store addressed to `arturo` with nothing reading it, while the call had told the
operator "the answer comes to your chat" (Shaw's call native-35592a853127, 2026-11-26: gm answered after the hang-up
and the chat never showed it). This is the reader of those replies.

Each pending reply from gm to `arturo` whose question carried a voice call becomes ONE assistant line in that
question's thread, whether it was already spoken in the call or came after it. A call still live is left for the next
sweep, so the answer lands after the call's own lines. A reply is claimed before it is posted (msg_store claim: two
sweeping processes never both post it), deduped on its id (a crash between post and ack, a hand backfill with the same
meta), then acked and stamped with what happened. A reply that is not for a voice question is not ours and is left
alone; so is one whose question does not say who asked (sent before the question carried it: a hand backfill's job).
A thread the caller did not start, or a tag that is not a thread at all ("gm chat"), is acked with no line.

While the call is still up, a reply to a question gm_command gave up on (it said the promise and stamped the question
`promised`) is SPOKEN in the call once (speak_live: the native call's late-note path), then still lands in the thread
after the call as the record (2026-12-15: gm answered 40 s after the question, 15 s past the wait, and the call kept
saying "still checking" for 8 minutes). gm_command either returns gm's reply or stamps `promised`, never both, so each
reply has exactly one speaker; the sweep stamps spoken_in_call so it never speaks one twice. A call with no thread at all gets the answer by the after-call notice (notify_no_thread:
the operator's own calls only, at most once: marked sending, then sent; a stop mid-send is reported notice_unknown,
never resent or called delivered), even if it was queued in the call: queued is not heard.

Never raises into its caller: a sweep that cannot read or write leaves the reply pending for the next one.
"""
import json
import logging
import re

log = logging.getLogger("arturo.gm_answers")

ANSWER_MAX = 4000
REPLIES_MAX = 500
TENANT = "operator"   # fallback only: a store without tenancy (tests' fakes). Never another tenant's mail.


def _read_tenants(store) -> list:
    """The install's read tenants (its message tenant + [messages] also_read), from the store that wrote the
    question, so a question sent under the configured tenant gets its reply swept. Strict: never any other."""
    try:
        reads = store.read_tenants()
        if reads:
            return list(reads)
    except AttributeError:
        pass
    return [TENANT]
KIND = "gm_answer"


def _meta(raw):
    try:
        out = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _question_of(store, reply, gm, asker):
    """The message gm answered: the reply's parent, else the first message in its conversation, else (a reply sent as a
    fresh message, as the delivery banner's "send --type reply" line does: no parent, its own conversation) the voice
    question its "re: [voice ...]" subject names. Only a question arturo sent to gm (its metadata is what lets the
    answer into a thread)."""
    q = store.get(reply["parent_id"]) if reply.get("parent_id") else None
    if q is None and reply.get("conversation_id"):
        q = next(iter(store.thread(reply["conversation_id"], limit=1)), None)
    if q and q.get("from_agent") == asker and q.get("to_agent") == gm:
        return q
    return _question_by_subject(store, reply, gm, asker)


QUESTIONS_MAX = 200
SUBJECT_MATCH_MIN = 12     # characters of the question past its "[voice ... call <id>]" tag that must agree
_VOICE_TAG = re.compile(r"\[voice [^\]]*?\bcall [^\]\s]+(?: ask ([a-z0-9]{6,}))?\]")   # gm_command's tag


def _bare_subject(subject):
    s = " ".join(str(subject or "").split())
    while s[:3].lower() == "re:":
        s = s[3:].lstrip()
    return s


def _token_of(subject):
    """The ask token in a subject's voice tag ("[voice call <id> ask <token>]"), or None."""
    m = _VOICE_TAG.match(_bare_subject(subject))
    return m.group(1) if m else None


def _subjects_match(reply_subject, question_subject):
    """A reply's subject names a question when both carry the same voice tag (so the same call). A tag with an ask
    token is the whole match (the words may be cut or gone). A tag without one (asked before tokens): one subject is a
    prefix of the other past it, since gm_command cuts its question at 70 characters."""
    r, q = _bare_subject(reply_subject), _bare_subject(question_subject)
    m = _VOICE_TAG.match(q)
    if not m or not r.startswith(m.group(0)):
        return False
    if m.group(1):
        return True                                        # same call AND same ask token
    start = len(q) - len(q[m.end():].lstrip())              # the question's words start here (the space is not one)
    n = min(len(r), len(q))
    return n > start and n - start >= min(SUBJECT_MATCH_MIN, len(q) - start) and r[:n] == q[:n]


def _question_by_subject(store, reply, gm, asker):
    """The one voice question arturo sent gm before this reply whose subject the reply's names. None if none, or if
    the subject fits more than one and names none of them exactly ("re: ... Please check" after "Please check the
    backend" and "Please check the frontend"): an answer is never handed to a question it may not be about."""
    if not _VOICE_TAG.match(_bare_subject(reply.get("subject"))):
        return None                                        # no voice tag: not a call's question, no query
    fits = []
    for q in store.query(from_agent=asker, to_agent=gm, type="task", limit=QUESTIONS_MAX,
                         tenant_id=reply.get("tenant_id")):
        if str(q.get("created_at") or "") > str(reply.get("created_at") or ""):
            continue
        # a tokened answer names exactly one ask: its tag (call + token) must be the question's own, never by words
        if _meta(q.get("metadata")).get("voice_call") and _subjects_match(reply.get("subject"), q.get("subject")):
            fits.append(q)
    if len(fits) > 1:
        fits = [q for q in fits if _bare_subject(q.get("subject")) == _bare_subject(reply.get("subject"))]
    return fits[0] if len(fits) == 1 else None


def _mark_spoken(store, reply_id, take):
    """take=True: set spoken_in_call if unset, True only for the one caller that set it. take=False: clear it. Under
    BEGIN IMMEDIATE (one writer at a time across processes), parsed in Python so any stored shape (NULL, '', 'null',
    a list, bad JSON) is handled; any failure means "not yours" (fail closed: an answer is never said twice as news)."""
    import sqlite3
    conn_of = getattr(store, "_conn", None)
    if conn_of is None:                                    # tests' fakes: no connection, no concurrency
        had = bool(_meta((store.get(reply_id) or {}).get("metadata")).get("spoken_in_call"))
        if take and had:
            return False
        store.stamp_metadata(reply_id, spoken_in_call=bool(take))
        return True
    conn = conn_of()
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT metadata FROM messages WHERE id = ?", [reply_id]).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return False
        md = _meta(row[0])
        if take and md.get("spoken_in_call"):
            conn.execute("ROLLBACK")
            return False
        if take:
            md["spoken_in_call"] = True
        else:
            md.pop("spoken_in_call", None)
        conn.execute("UPDATE messages SET metadata = ? WHERE id = ?", [json.dumps(md), reply_id])
        conn.execute("COMMIT")
        return True
    except sqlite3.Error as e:
        log.warning(f"gm answers: spoken mark on {reply_id} failed: {e!r}")
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return False
    finally:
        conn.close()


def take_spoken(store, reply_id):
    """Mark a reply said in its call: True for exactly one of gm_command and the native sweep."""
    return _mark_spoken(store, reply_id, True)


def release_spoken(store, reply_id):
    """Undo take_spoken when the answer could not be queued after all."""
    _mark_spoken(store, reply_id, False)


def reply_for(store, question, gm="gm", asker="arturo"):
    """gm's answer to one question (an id or its row): a reply in its conversation, else the oldest reply from gm after
    it whose subject names this question and no newer one. None when there is none yet."""
    q = store.get(question) if isinstance(question, str) else question
    if not q:
        return None
    if q.get("conversation_id"):
        for m in store.thread(q["conversation_id"]):
            if m.get("id") != q.get("id") and m.get("from_agent") == gm and (m.get("body") or "").strip():
                return m
    if not hasattr(store, "query"):
        return None                                        # a store that can only read links (older fakes)
    replies = store.query(to_agent=asker, from_agent=gm, type="reply", since=q.get("created_at"), limit=REPLIES_MAX,
                          tenant_id=q.get("tenant_id"))
    for r in reversed(replies):                            # oldest first
        if (r.get("body") or "").strip() and _subjects_match(r.get("subject"), q.get("subject")):
            named = _question_of(store, r, gm, asker)     # a reply's own link outranks its subject
            if named is not None and named.get("id") == q.get("id"):
                return r
    return None


def _question_words(subject):
    """`[voice thread <t> call <c>] <question>` -> the question."""
    s = str(subject or "")
    return s.split("] ", 1)[1].strip() if s.startswith("[voice") and "] " in s else s.strip()


def answer_line(question, body):
    from services.arturo.thread_context import _redact
    text = _redact(str(body or "").strip())
    if len(text) > ANSWER_MAX:
        text = text[:ANSWER_MAX].rstrip() + " ... (truncated)"
    q = " ".join(_redact(question).split())
    return ("gm answered a question from the call" + (f" (\"{q}\")" if q else "") + f":\n\n{text}")


def _may_write(threads, thread_id, principal):
    """The proxy's thread rule: the fleet writes any thread; any other caller only a thread it started. A thread with
    no row yet (the call archived no lines) is started by this line, as the caller's."""
    started = threads.started_by(thread_id)
    if started is None or principal == "fleet" or started == principal:
        return None
    return "not_owner"


def _speak(store, r, q, call, principal, speak_live):
    """A reply for a call still up: spoken once if gm_command gave up on its question, else left for after the call."""
    body = (r.get("body") or "").strip()
    if speak_live is None or not body or _meta(r.get("metadata")).get("spoken_in_call"):
        return "call_live"
    if not _meta((q or {}).get("metadata")).get("promised"):
        return "proxy_waiting"                            # gm_command is still waiting, or spoke this reply itself
    if not take_spoken(store, r.get("id")):
        return "call_live"                                # gm_command said it (or another sweep is saying it)
    if not speak_live(call, principal, r.get("id"), body[:ANSWER_MAX]):
        release_spoken(store, r.get("id"))                # not queued: free for the next sweep
        return "call_live"
    log.info(f"gm answers: {r.get('id')} (call {call}) -> spoken_live")
    return "spoken_live"


def _notify(store, r, q, thread, principal, body, notify_no_thread):
    """A call with NO thread (not a tag that is not one): the after-call notice, for the operator's own call. Sent even
    if the answer was queued in the call (queued is not heard: a repeat beats a loss), and at most once: marked
    before it is sent, so a failed ack never sends it again."""
    if thread or notify_no_thread is None or principal != "fleet":
        return "no_thread"
    mark = _meta(r.get("metadata")).get("notified")
    if mark == "sent":
        return "already"
    if mark == "failed":
        return "no_thread_notify_failed"
    if mark:                                              # "sending" left by a stop mid-send: nobody can confirm it
        log.warning(f"gm answers: {r.get('id')} notice outcome unknown (stopped mid-send); not sent again")
        return "notice_unknown"
    store.stamp_metadata(r.get("id"), notified="sending")
    try:
        sent = notify_no_thread(answer_line(_question_words(q.get("subject")), body))
    except Exception as e:  # noqa: BLE001 — the reply is still acked with what happened
        log.warning(f"gm answers: {r.get('id')} notice failed: {e!r}")
        sent = False
    store.stamp_metadata(r.get("id"), notified="sent" if sent else "failed")
    return "no_thread_notified" if sent else "no_thread_notify_failed"


def post_gm_answers(store, threads, live_calls=frozenset, gm="gm", to_agent="arturo", speak_live=None,
                    notify_no_thread=None):
    """One sweep. `store` = msg_store.MessageStore, `threads` = thread_store.ThreadStore, `live_calls()` = the
    conversation ids of calls still up, `speak_live(call, principal, reply id, text)` puts an answer into that live
    call if the same caller asked (True if queued), `notify_no_thread(line)` sends the after-call notice (True if sent). Returns [(reply id, state)]."""
    from services.arturo.call_threads import valid_thread_id
    from services.arturo.relay_live_bridge import journal_call_id
    done = []
    try:
        replies = []
        for tenant in _read_tenants(store):                # one strict query per tenant: works on any store
            replies += store.query(to_agent=to_agent, from_agent=gm, type="reply", status="pending",
                                   limit=REPLIES_MAX, tenant_id=tenant)
        replies = sorted(replies, key=lambda r: str(r.get("created_at") or ""), reverse=True)[:REPLIES_MAX]
    except Exception as e:  # noqa: BLE001 — the next sweep tries again
        log.warning(f"gm answers: inbox unreadable: {e!r}")
        return done
    live = None
    for r in reversed(replies):                            # the newest REPLIES_MAX, posted oldest first
        mid, claimed = r.get("id"), False
        try:
            q = _question_of(store, r, gm, to_agent)
            qmeta = _meta((q or {}).get("metadata"))
            call = str(qmeta.get("voice_call") or "")
            if not call:
                continue                                   # not a voice question: not ours
            thread, principal = str(qmeta.get("thread_id") or ""), qmeta.get("principal")
            if not principal:
                done.append((mid, "no_principal"))         # left pending: who asked is unknown, so no thread is theirs
                continue
            if live is None:
                live = set(live_calls())
            if call in live:
                done.append((mid, _speak(store, r, q, call, principal, speak_live)))
                continue
            if not store.claim(mid):
                done.append((mid, "claimed"))              # another sweep has it
                continue
            claimed = True
            body = (r.get("body") or "").strip()
            if not body:
                state, seq = "empty", None
            elif not valid_thread_id(thread):
                state, seq = _notify(store, r, q, thread, principal, body, notify_no_thread), None
            else:
                state, seq = _may_write(threads, thread, principal), None
                if state is None:
                    if threads.has_meta(thread, kind=KIND, msg_id=mid):
                        state = "already"
                    else:
                        seq = threads.append_message(
                            thread, "assistant", answer_line(_question_words(q.get("subject")), body),
                            meta={"kind": KIND, "call_id": journal_call_id(call), "msg_id": mid,
                                  "conversation_id": call}, principal=principal)
                        if seq is None:
                            store.defer(mid, error="gm answer not posted")   # pending again: the next sweep retries
                            done.append((mid, "post_failed"))
                            log.warning(f"gm answers: {mid} not posted to {thread[:24]}")
                            continue
                        state = "posted"
            store.acknowledge(mid)
            store.stamp_metadata(mid, chat_log=state, chat_thread=thread or None, chat_seq=seq)
            done.append((mid, state))
            log.info(f"gm answers: {mid} (call {call}) -> {state}" + (f" {thread[:24]}#{seq}" if seq is not None else ""))
        except Exception as e:  # noqa: BLE001 — one bad row never stops the sweep
            log.warning(f"gm answers: {mid} failed: {e!r}")
            if claimed:
                try:
                    store.defer(mid, error="gm answer sweep failed")
                except Exception:  # noqa: BLE001 — the router returns a stale claim to pending
                    pass
            done.append((mid, "error"))
    return done
