/**
 * audience + exchange on transcript items (transcript.v2, additive): the chat fold the operator
 * chose (ios-watch-dev msg_1491bb2c, 2026-10-22). Every surface draws the same conversation: the
 * operator's message, ONE folded strip for everything that happened in between, the reply to him.
 *
 * - `audience: "user"` = drawn in the conversation: the operator's own messages, EVERY reply of a
 *   turn he opened (Shaw 2026-11-21: his words and the agent's words drawn, only the work between
 *   them folded; was the first and the closing reply, Shaw 2026-10-22), and only the closing reply
 *   of a job he set off (a <task-notification>). In a log with no turn he opened at all, the newest
 *   reply is drawn too.
 * - `audience: "agent"` = folded into the strip: tools, thinking, the replies of a job's turn before
 *   its closing one, and every turn something else opened (mail, a hook, lineage, the spawn brief),
 *   replies included.
 * - `exchange` = the uuid of the operator message the item belongs to (the latest one at or before
 *   it), so a client folds everything between his bubble and the reply. Absent before his first.
 *
 * A turn = from one opener (a user-role text that is not a tool result) to the next. Measured on
 * ios-watch-dev 2026-10-21: 12 operator turns vs 8 machine turns, each answered on screen.
 */

import { humanFacingSender, PERSON_SENDERS } from './mailSenders.js';

/** User-role texts the harness or another agent wrote, never the operator typing. */
const MACHINE_OPENERS: RegExp[] = [
  /^\[MSG from /,                 // agent mail delivered into the pane
  /^\[APPROVAL RESOLVED /,        // a card answer relayed by the approval loop
  /^\[DECISION ANSWERED /,        // a menu-card answer relayed by the approval loop
  /^\[MULTI-PART DECISION ANSWERED /,
  /^\[HUMAN-TASK /,               // a human task the operator closed
  /^\[questionnaire-answers /,    // a submitted questionnaire relayed to its author
  /^\[questionnaire-discarded /,
  /^Stop hook feedback:/,
  /^\[QUEUE-DIGEST\]/,
  /^\[LINEAGE/,
  /^\[WAL DELTA\]/,
  /^<command-name>/,              // a slash command and its output: dev-mode command rows
  /^<local-command-stdout>/,
  /^<local-command-stderr>/,
  /^Caveat: The messages below were generated/,
];
const NOTIFICATION = /^<task-notification>/;

export type OpenerKind = 'person' | 'notification' | 'machine';

/**
 * WHAT a machine-written user-role line is, stamped by the server as `machine` on the item so the
 * web, iOS and the Mac all draw it the same way instead of each guessing from the text. These lines
 * reach the pane as ordinary typed input (the approval loop, the message router and the harness type
 * them in), so the log alone records them exactly like the operator's own words; the grammars below
 * are the emitters' own (approval_resume.py, questionnaire_resume.py, message-router.py), not
 * guesses. Absent = the operator's own message.
 *   decision       [DECISION ANSWERED <id>]       a decision card's answer
 *   questionnaire  [MULTI-PART DECISION ANSWERED] / [questionnaire-answers|-discarded <id>]
 *   approval       [APPROVAL RESOLVED <id>]       an approve/deny card's answer
 *   human_task     [HUMAN-TASK <id>]              a human task closed
 *   relay          [MSG from <agent> | <prio>]    another agent's message
 *   task           <task-notification>            a background job finished
 *   system         every other harness line (hooks, lineage, slash-command output, ...)
 */
export type MachineKind = 'decision' | 'questionnaire' | 'approval' | 'human_task' | 'relay' | 'task' | 'system';

export function machineKind(text: unknown): MachineKind | null {
  const t = String(text ?? '').trimStart();
  if (t.startsWith('[DECISION ANSWERED ')) return 'decision';
  if (t.startsWith('[MULTI-PART DECISION ANSWERED ') || t.startsWith('[questionnaire-answers ')
      || t.startsWith('[questionnaire-discarded ')) return 'questionnaire';
  if (t.startsWith('[APPROVAL RESOLVED ')) return 'approval';
  if (t.startsWith('[HUMAN-TASK ')) return 'human_task';
  if (t.startsWith('[MSG from ')) return 'relay';
  if (NOTIFICATION.test(t)) return 'task';
  if (MACHINE_OPENERS.some((re) => re.test(t))) return 'system';
  return null;
}

/**
 * The machine WAKES a seat's chat never shows (2026-11-20: "as if the user never knows it's
 * there"). The TS side of agent-orchestra lineage_daemon/wal/real_seams.py MACHINE_TEXT_PREFIXES, plus the senders and
 * banners that file does not list. Two kinds:
 *   rotation  blue-green plumbing: a hydrate digest ([WAL DELTA], "ingest your hydrate digest"), a promote notice
 *             ([PROMOTE], identity-store), the retire notice ([ROTATION]), lineage mail ([LINEAGE, lineage-daemon).
 *             The whole turn it opens is left out, the agent's answer included (the hydrate replies).
 *   beat      a wake that starts real work: a background fire or page (BG FIRE, bg-beat, [BG-PAGE]), the stop
 *             hook's queue digest. The wake line itself is hidden; what the agent then does stays (folded).
 * Every pattern is anchored to its emitter's FULL format (review), so an operator pasting "[WAL DELTA]"
 * or "BG FIRE" while debugging keeps his turn:
 *   router mail   message-router.py format_injection: "[MSG from X | prio]( [FINAL])?( [LOOP-SUSPECT depth=N])?
 *                 ((sent Nm ago)|[SENT Nm AGO — ...]) subject — Read /tmp/agent-msg-ID.md and act on it.", optionally
 *                 forwarded ("[fwd from X] " before it). Matched on its sender, then on its subject.
 *   mail subjects hydrate_green.py "[WAL DELTA] hydrate from R blue" (bg-hydrate "[WAL DELTA] seed"), promote_notice.py
 *                 "[PROMOTE] you are canonical", the retired blue's own handoff ("From the retired blue: ..."),
 *                 b_fire_watcher.py "BG FIRE — S -> STATE" / "BG FIRE: S -> STATE", "[BG-PAGE] R: KIND".
 *   typed lines   retire_notice.py "[ROTATION] You were RETIRED at TS (swap ID): R generation G is now canonical ..."
 *                 (TS is "%Y-%m-%d %H:%M:%SZ", with a space; an ISO "T" time is matched too), green_wake.py / bg_beat.py
 *                 "ingest your hydrate digest", lineage_daemon "[LINEAGE INIT|RESUME|SOFT-HANDOFF|ASSIST] ...",
 *                 wall_wait.py "bg-beat -> R: ...", the stop hook's "[QUEUE-DIGEST] N pending ..." / "You have N
 *                 pending ...", and every Stop-hook line ("Stop hook feedback:" at the start, whatever follows).
 */
export type WakeKind = 'rotation' | 'beat';
const ROTATION_SENDERS = new Set(['lineage-daemon', 'identity-store']);
const BEAT_SENDERS = new Set(['b-fire-watcher', 'fleet-beat-bg', 'bg-beat']);
const MAIL = /^(?:\[fwd from [^\]\s]+\] )?\[MSG from ([^\s|\]]+) \| [a-z]+\](?: \[FINAL\])?(?: \[LOOP-SUSPECT depth=\d+\])?(?: \(sent \d+m ago\)| \[SENT \d+m AGO\b[^\]]*\])? ([\s\S]*?) — Read \/tmp\/agent-msg-[\w.-]+\.md and act on it\./;
const ROTATION_SUBJECT = /^(?:\[WAL DELTA\] (?:hydrate from [\w.-]+ blue|seed)\b|\[PROMOTE\] you are canonical\b|From the retired blue\b)/;
const BEAT_SUBJECT = /^(?:BG FIRE(?: —|:) [\w.-]+ -> |\[BG-PAGE\] [\w.-]+: )/;
const QUEUE_DIGEST = /\[QUEUE-DIGEST\] (?:\d+ pending\b|You have \d+ pending message)/;
const ROTATION_TYPED = /^(?:\[ROTATION\] You were RETIRED at [^()\n]{1,40}? \(swap [^)]+\): [\w.-]+ generation \S+ is now canonical\b|ingest your hydrate digest\b|\[LINEAGE (?:INIT|RESUME|SOFT-HANDOFF|ASSIST)\] )/;
// Every Stop-hook line ("Stop hook feedback:" at the START: a [QUEUE-DIGEST], a Self-audit, anything a hook emits) is
// the harness talking; the same words later in a person's message are his.
const BEAT_TYPED = new RegExp(`^(?:bg-beat -> [\\w.-]+: |${QUEUE_DIGEST.source}|Stop hook feedback:)`);

/** A queue entry or a parsed mail line: what its sender and subject (or body) make it. Mail from a sender that is not a
 *  seat or a person (lib/mailSenders.ts: a daemon, a cron, a loop) is a `beat`: its line is never drawn, whatever
 *  it says, and the agent's work after it stays folded (Shaw 2026-12-10: never a "Message from bg-arm-fleet"). */
export function mailWake(sender: unknown, subject: unknown): WakeKind | null {
  const from = String(sender ?? '');
  const t = String(subject ?? '').trimStart();
  if (ROTATION_SENDERS.has(from) || ROTATION_SUBJECT.test(t)) return 'rotation';
  if (BEAT_SENDERS.has(from) || BEAT_SUBJECT.test(t)) return 'beat';
  if (!humanFacingSender(from)) return 'beat';
  return null;
}

export function wakeKind(text: unknown): WakeKind | null {
  const t = String(text ?? '').trimStart();
  const mail = MAIL.exec(t);
  if (mail) return mailWake(mail[1], mail[2]);
  if (ROTATION_TYPED.test(t)) return 'rotation';
  if (BEAT_TYPED.test(t)) return 'beat';
  return null;
}

/**
 * THE PROMOTE WAKE, ALONE (rulings 2026-11-21). The one line identity_store/promote_notice.py's notice
 * puts in front of a newly promoted seat, in either of the two shapes it arrives in, and NOTHING else:
 *   (a) router-injected (message-router.py format_injection, the common shape since the drain hook yields to it):
 *       "[MSG from identity-store | prio]( [FINAL])?( [LOOP-SUSPECT depth=N])? ((sent Nm ago)|[SENT Nm AGO — ...])
 *       [PROMOTE] you are canonical ... — Read /tmp/agent-msg-ID.md and act on it." plus the router's own
 *       " To reply: python3 <path>/msg_store.py reply --message-id ID --body-file YOUR_REPLY_FILE" tail (before 2027-01-02:
 *       " ... send --from YOUR_AGENT_ID --to identity-store --type reply --subject 're: ...' --body 'your reply'");
 *   (b) the Stop hook's digest of exactly ONE pending row, that row the notice:
 *       "Stop hook feedback:\n[QUEUE-DIGEST] 1 pending message(s) for R older than Ns — batch-process now (...):\n
 *         msg_ID | identity-store | [PROMOTE] you are canonical ..." (either hook copy's per-row tail).
 * Anchored at both ends: a digest that also lists other mail, or a prompt that carries anything after the envelope,
 * is not the wake alone.
 */
const PROMOTE_MAIL = /^\[MSG from identity-store \| [a-z]+\](?: \[FINAL\])?(?: \[LOOP-SUSPECT depth=\d+\])?(?: \(sent \d+m ago\)| \[SENT \d+m AGO\b[^\]]*\])? \[PROMOTE\] you are canonical\b[^\n]*? — Read \/tmp\/agent-msg-[\w.-]+\.md and act on it\.(?: To reply: python3 \S+ (?:reply --message-id [\w.-]+ --body-file YOUR_REPLY_FILE|send --from YOUR_AGENT_ID --to identity-store --type reply --subject '[^'\n]*' --body 'your reply'))?/;
const PROMOTE_DIGEST = /^Stop hook feedback:\n\[QUEUE-DIGEST\] 1 pending message\(s\) for [\w.-]+ older than \d+s — batch-process now \([^\n]*\):\n {2}msg_\w+ \| identity-store \| \[PROMOTE\] you are canonical\b[^\n]*$/;

/** The promote wake and nothing else, in either shape. */
export function promoteWake(text: unknown): boolean {
  const t = String(text ?? '').trim();
  if (PROMOTE_DIGEST.test(t)) return true;
  const m = PROMOTE_MAIL.exec(t);
  return !!m && m[0].length === t.length;
}

/** A router-injected promote wake with more after its envelope (an operator's words typed into the same prompt): those
 *  words, or null when the text is not that. */
export function promoteEnvelopeRest(text: unknown): string | null {
  const t = String(text ?? '').trim();
  const m = PROMOTE_MAIL.exec(t);
  if (!m || m[0].length === t.length) return null;
  const rest = t.slice(m[0].length).trim();
  return rest || null;
}

/** Router mail (forwarded or not), in its full format: never a person's own words. */
export const isRouterMail = (text: unknown): boolean => MAIL.test(String(text ?? '').trimStart());
/** The sender of a mail line the router typed in (`[MSG from <sender> | ...`, forwarded or not), else null. Loose on the
 *  tail, so a shape MAIL does not know still names its sender. */
export function mailSender(text: unknown): string | null {
  const m = /^(?:\[fwd from [^\]\s]+\] )?\[MSG from ([^\s|\]]+)/.exec(String(text ?? '').trimStart());
  return m ? m[1] : null;
}

/** Relays that carry the operator's own words (gm msg_9333d2c2, 12-11): Arturo's voice questions and voice tasks, and
 *  his asks through ChatGPT, the inspiration app and the Grok bot. Arturo's own telemetry is not his words. */
const RELAY_SENDERS: ReadonlySet<string> = new Set(['arturo', 'chatgpt', 'inspiration-app', 'grok-bot']);
const RELAY_TELEMETRY = /^ARTURO (?:MISS|TEXT CANARY)\b/;
/** His answer on a card, relayed as mail when typing it into the pane failed (approval_resume.py: "Approval <id>
 *  resolved", "... resolved (fallback)"). An expired or discarded card is not his answer. */
const CARD_ANSWER_MAIL = /^Approval \S+ resolved\b/;
/** The message behind a router mail line, read by the id in the line (services/queued-merge.ts readRelayMessage); null
 *  when the store or the row cannot be read. */
export interface RelayRow {
  from_agent: string; subject: string; body: string; type: string; parent_id: string | null; metadata: Record<string, unknown>;
}
export type RelayLookup = (id: string) => RelayRow | null;
/** The message id in a router mail line ("— Read /tmp/agent-msg-<id>.md and act on it."). */
const MAIL_ID = / — Read \/tmp\/agent-msg-([A-Za-z0-9_]{1,80})\.md and act on it\./;
const mailId = (t: string): string | null => MAIL_ID.exec(t)?.[1] ?? null;
/** Relays whose mail is his ask only when it is not a reply to a seat's own mail (gm ruling C, #902): msg_store reply keeps
 *  the seat's subject, so the line alone cannot tell; the stored row's type and parent can. */
const ASK_OR_REPLY_RELAYS: ReadonlySet<string> = new Set(['chatgpt', 'grok-bot']);
/** The stored message types that are an ask (gm 12-11, #902): a notification, status, info or plain message from the bot
 *  is its own news, seat mail. */
const ASK_TYPES: ReadonlySet<string> = new Set(['task', 'task_request', 'request']);

/** A router mail line that carries a person's words: a person surface (PERSON_SENDERS), a relay of his words, or his
 *  card answer delivered as mail. A turn it opens never folds (routes/chat-transcript.ts opensFoldableTurn). ChatGPT or
 *  Grok bot mail counts only when its stored row is an unsolicited ask (an ask type, no parent); a reply to a seat's
 *  mail, the bot's notification / status / info, or a row that cannot be read, is seat mail and folds on the marker. */
export function mailCarriesPersonWords(text: unknown, lookup?: RelayLookup): boolean {
  const t = String(text ?? '').trimStart();
  const m = MAIL.exec(t);
  const from = m ? m[1] : mailSender(t);
  if (from === null) return false;
  const subject = m ? m[2].trimStart() : '';
  if (PERSON_SENDERS.has(from)) return true;
  if (RELAY_SENDERS.has(from)) {
    if (RELAY_TELEMETRY.test(subject)) return false;
    if (!ASK_OR_REPLY_RELAYS.has(from)) return true;
    const id = mailId(t);
    const row = id && lookup ? lookup(id) : null;
    return !!row && row.from_agent === from && ASK_TYPES.has(row.type) && !row.parent_id;
  }
  if (from === 'approval-loop') return CARD_ANSWER_MAIL.test(subject);
  return false;
}

/** His spoken question, relayed by Arturo to a seat (arturo-proxy.py _ask_brain): the only relay mail that can be his
 *  ask (gm msg_d334479b, msg_c137d622). Its subject starts with Arturo's tag, "[voice]" or "[voice <words>]" (never
 *  "[voice-..."). Other relay mail stays hidden (#893, #901 review). */
const VOICE_ASK = /^\[voice(?: [^\]]*)?\]\s*/;
/** A reply sent with --close ([FINAL]) or one the loop guard flagged is never a fresh ask. */
const NOT_AN_ASK = /^(?:\[fwd from [^\]\s]+\] )?\[MSG from \S+ \| [a-z]+\] \[(?:FINAL|LOOP-SUSPECT)\b/;
/** _ask_brain's body: Arturo's provenance tag, ARTURO'S OWN written request, then the reply instructions. */
const VOICE_BODY = /^\[via [^\]\n]{1,40} voice — relay of the operator's spoken request\]\s*([\s\S]*?)\s*\n\nAnswer with a msg_store reply to this message\./;
/** The relay's written request in an _ask_brain body, or null. */
export function voiceAskRequest(body: unknown): string | null {
  const b = VOICE_BODY.exec(String(body ?? ''));
  return b && b[1].trim() ? b[1].trim() : null;
}
/** A queued-batch entry that is Arturo's voice ask: the chat draws the ask from its router line (or nothing), never its
 *  body (#901 review: with no registry the entry was kept and the ask drawn twice). */
export const isVoiceAskEntry = (agent: unknown, body: unknown): boolean => agent === 'arturo' && voiceAskRequest(body) !== null;
/** Arturo's router line for a voice ask (not [FINAL] or [LOOP-SUSPECT], the voice tag on its subject): what relayAsk
 *  resolves, whether or not it can. */
export function isVoiceAskLine(text: unknown): boolean {
  const t = String(text ?? '').trimStart();
  const m = MAIL.exec(t);
  return !!m && m[1] === 'arturo' && !NOT_AN_ASK.test(t) && VOICE_ASK.test(m[2].trim());
}
/** His words behind a relay's request, from the call record (lib/spokenAsk.ts resolveSpokenAsk); null = not resolved. */
export type SpokenResolver = (convId: unknown, request: string) => string | null;

/** His ask in Arturo's router mail line: HIS VERBATIM spoken words, full length, or null (gm ruling A, #902). The router
 *  line and the stored subject are clipped, and the body is Arturo's own summary ("Shaw asked whether ..."), so neither is
 *  shown. The stored row (by the id in the line) must be Arturo's and match the line's subject; his words are then read
 *  from the record of the call it is stamped with (metadata.voice_call: only _ask_brain sets it, so a model-written
 *  "[voice" subject on another path has no call and is not his ask). Anything unresolved is null: the line stays hidden, as before #901. */
export function relayAsk(text: unknown, lookup?: RelayLookup, spoken?: SpokenResolver): { via: string; ask: string } | null {
  const t = String(text ?? '').trimStart();
  if (!isVoiceAskLine(t) || !lookup || !spoken) return null;
  const subject = MAIL.exec(t)![2].trim();
  const id = mailId(t);
  const row = id ? lookup(id) : null;
  if (!row || row.from_agent !== 'arturo' || !row.subject.trim().startsWith(subject)) return null;
  const request = voiceAskRequest(row.body);
  const words = request ? spoken(row.metadata.voice_call, request) : null;
  return words ? { via: 'arturo', ask: words } : null;
}

/** Stamp `machine` on a user-role text item (and on queued-batch entries), in place. */
function stampMachine(it: any): void {
  if (it?.kind === 'text' && it.role === 'user' && !it.is_system) {
    const k = machineKind(it.text);
    if (k) it.machine = k;
  } else if (it?.kind === 'queued_batch' && Array.isArray(it.entries)) {
    for (const e of it.entries) {
      const k = machineKind(e?.body);
      if (k && e) e.machine = k;
    }
  }
}

/** What opened a turn, from its opening user-role text item. */
export function openerKind(it: any): OpenerKind {
  if (it?.is_system) return 'machine';           // the spawn brief, codex developer plumbing
  const t = String(it?.text ?? '').trimStart();
  if (NOTIFICATION.test(t)) return 'notification';
  if (MACHINE_OPENERS.some((re) => re.test(t))) return 'machine';
  return 'person';
}

// A background job's notice that arrived mid-turn (chat-transcript.ts queuedCommandItems) sits inside
// the turn it landed in; it does not open one.
const isTurnOpenerLine = (it: any) => it?.kind === 'text' && it.role === 'user' && !it.mid_turn;

/** On the reply drawn because no turn in the list was a person's: the audience its own turn gave it. Not enumerable,
 *  so no copy or comparison of the item carries it. */
export const NEWEST_DRAWN = Symbol('newestDrawn');

/**
 * Stamp `audience` (and `exchange` when known) on every item, in place, and return the list.
 * Run on the WHOLE log before windowing, so a turn whose opener falls outside the window keeps
 * its tags.
 *
 * `continuesTurn`: a user-role line that would open a turn but continues the one it landed in instead. The route
 * passes its rule for a seat's mail or a wake typed in mid-turn (chat-transcript.ts queuedContinuesTurn, the same rule
 * foldMachineTurns folds by): gm's reply to the operator was tagged agent because a relay mail queued into his turn
 * opened a machine turn of its own (gm msg_9ef8c753, 12-31). Such a line joins the strip; the turn's opener, exchange
 * and closing reply stay his. It is stamped `continues_turn: true` (transcript.v2, additive), so every reader that
 * counts turns after `queued` is settled away (the away card's chatRepliesSince, the web's buildRenderList and
 * markResults, the reaction-echo strip) splits the log where this does; a client that splits turns must honour it.
 */
export function tagAudience(items: any[], continuesTurn?: (opener: any) => boolean): any[] {
  const isOpener = (it: any) => isTurnOpenerLine(it) && it.continues_turn !== true;
  // Stamped first: the strip below and every turn boundary read it (review r2 on #1004).
  for (const it of items) {
    stampMachine(it);
    if (continuesTurn && isTurnOpenerLine(it) && continuesTurn(it)) it.continues_turn = true;
  }
  let i = 0;
  let exchange: string | undefined;
  let personTurn = false;
  // Items before the first opener belong to no turn: the strip.
  while (i < items.length && !isOpener(items[i])) {
    items[i].audience = 'agent';
    i++;
  }
  while (i < items.length) {
    const opener = items[i];
    const kind = openerKind(opener);
    if (kind === 'person') personTurn = true;
    if (kind === 'person' && opener.uuid) exchange = String(opener.uuid);
    let end = i + 1;
    while (end < items.length && !isOpener(items[end])) end++;
    // The turn's closing reply: its last assistant text (drawn even in a turn a job opened).
    let closing = -1;
    for (let k = i + 1; k < end; k++) {
      if (items[k]?.kind === 'text' && items[k].role === 'assistant') closing = k;
    }
    for (let k = i; k < end; k++) {
      const it = items[k];
      // EVERY reply in a turn the person opened is drawn (Shaw 2026-11-21: his words, the agent's words, and only the
      // work between them folded). The strip keeps the work: tool calls, results, thinking.
      const said = it?.kind === 'text' && it.role === 'assistant';
      const shown = (k === i && kind === 'person') || (said && kind === 'person')
        || (k === closing && kind !== 'machine');
      it.audience = shown ? 'user' : 'agent';
      if (exchange) it.exchange = exchange;
    }
    i = end;
  }
  // No turn the operator opened anywhere in this log (only mail, hooks, the spawn brief): the
  // newest reply is still drawn, never folded (iOS 334: "if there are no recorded turns,
  // display the most recent message"). One rule, server-side, so every client draws the same.
  // The reply keeps the audience its turn gave it (NEWEST_DRAWN): a chunk of a log can lack the
  // person's turn the whole log has, and then takes this back.
  if (!personTurn) {
    for (let k = items.length - 1; k >= 0; k--) {
      if (items[k]?.kind === 'text' && items[k].role === 'assistant') {
        Object.defineProperty(items[k], NEWEST_DRAWN, { value: items[k].audience, enumerable: false, configurable: true });
        items[k].audience = 'user';
        break;
      }
    }
  }
  return items;
}

/**
 * Tag the synthetic rows the queued merge adds after windowing (they carry no tags yet): a
 * still-pending operator message is his (user, its own exchange); a batch or live card of agent
 * mail is the strip, in the exchange of whatever precedes it.
 */
export function tagSynthetics(items: any[]): any[] {
  let exchange: string | undefined;
  for (const it of items) {
    stampMachine(it);
    if (it.kind === 'rotation') { exchange = undefined; continue; }   // a new generation: no strip spans it
    if (it.audience === undefined) {
      if (it.kind === 'text' && it.role === 'user' && it.queued) {
        it.audience = 'user';
        if (it.uuid) it.exchange = String(it.uuid);
      } else {
        it.audience = 'agent';
        if (exchange) it.exchange = exchange;
      }
    }
    if (it.exchange) exchange = it.exchange;
  }
  return items;
}
