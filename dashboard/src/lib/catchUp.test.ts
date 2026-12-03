// Catching up on open (gm msg_b387d7bd, Shaw 2026-12-02 10:32 Tulum: "I haven't seen ANYTHING since" his 23:49 message):
// gm's first page was 40 items of tool work with no operator row, and older pages were read only on a scroll he never
// made. The chat now reads older pages until his last message is in, and opens on the first reply he has not seen.
// MAIN PORT NOTE: main's chat draws a turn's narration (words before a tool call) as its own row (the live dashboard folds it
// under a "Worked for" strip; that fold is not on main yet), so here a narration line IS a reply: it can be the target and
// it is counted. Where the live suite asserts the fold, this one asserts main's rows.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { buildRenderList, type ChatItem } from './transcript.ts';
import { CATCH_UP_PAGES, anchorKnown, catchUpLine, isOperatorNode, lastOperatorIndex, needsOlder, newestReplyTs, readSeen,
  unreadTarget, writeSeen, type CatchUpNode } from './threadKit/catchUp.ts';

let n = 0;
const at = (min: number) => new Date(Date.UTC(2026, 11, 2, 4, 0) + min * 60_000).toISOString();
const tool = (min: number): ChatItem[] => {
  const id = `toolu_${++n}`;
  return [{ kind: 'tool_use', id, tool: 'Bash', input: { command: 'ls' }, uuid: `u${n}a`, ts: at(min) } as ChatItem,
    { kind: 'tool_result', tool_use_id: id, text: 'ok', uuid: `u${n}b`, ts: at(min) } as ChatItem];
};
const say = (min: number, text: string, extra: object = {}): ChatItem =>
  ({ kind: 'text', role: 'assistant', text, uuid: `a${++n}`, ts: at(min), ...extra }) as ChatItem;
const shaw = (min: number, text: string, extra: object = {}): ChatItem =>
  ({ kind: 'text', role: 'user', text, uuid: `s${++n}`, ts: at(min), ...extra }) as ChatItem;
const relay = (min: number): ChatItem => shaw(min, '[MSG from pm-infra] read your inbox', { machine: 'relay' });
const nodes = (items: ChatItem[]) => buildRenderList(items) as unknown as CatchUpNode[];

/** Reads pages the way the chat does: the first page, then older pages above it while needsOlder says so. */
function open(pages: ChatItem[][]) {
  let loaded = pages[0], read = 0;
  while (needsOlder({ nodes: nodes(loaded), hasOlder: read + 1 < pages.length, loading: false, pagesRead: read })) {
    read += 1;
    loaded = [...pages[read], ...loaded];
  }
  return { loaded, read };
}

test('RED (today): a first page with no operator row reads older pages until his last message is in', () => {
  // gm's first page at 15:35Z: tool calls, thinking, a relay, a few narration lines, and none of Shaw's words.
  const first = [...tool(600), say(601, 'Checking the api log.'), relay(602), ...tool(603), ...tool(604), say(605, 'Done.')];
  const older1 = [...tool(300), say(310, 'Morning summary for you.'), ...tool(320)];
  const older2 = [shaw(-11, 'Oh so are we good on the card?'), say(-10, 'Yes: the card is live.'), ...tool(0)];
  const older3 = [shaw(-60, 'an older message'), ...tool(-59)];
  assert.equal(lastOperatorIndex(nodes(first)), -1, 'the first page holds no operator row (the defect)');
  const { loaded, read } = open([first, older1, older2, older3]);
  assert.equal(read, 2, 'two older pages read, and no more once his message is in');
  const ns = nodes(loaded);
  const op = lastOperatorIndex(ns);
  assert.ok(op >= 0);
  assert.equal((buildRenderList(loaded)[op] as { text: string }).text, 'Oh so are we good on the card?');
  assert.ok(ns.slice(op + 1).some((x) => x.kind === 'assistant'), 'the reply after it is loaded too');
});

test('catching up is bounded: CATCH_UP_PAGES at most, none past the start, none while a page is being read', () => {
  const pages = Array.from({ length: 30 }, (_, i) => tool(-i * 10));
  assert.equal(open(pages).read, CATCH_UP_PAGES);
  assert.equal(CATCH_UP_PAGES, 10);
  assert.equal(open([tool(1), tool(0)]).read, 1, 'stops at the start of the thread');
  const none = nodes(tool(5));
  assert.equal(needsOlder({ nodes: none, hasOlder: true, loading: true, pagesRead: 0 }), false);
  assert.equal(needsOlder({ nodes: none, hasOlder: false, loading: false, pagesRead: 0 }), false);
  assert.equal(needsOlder({ nodes: none, hasOlder: true, loading: false, pagesRead: 0 }), true);
  assert.equal(needsOlder({ nodes: nodes([shaw(1, 'hi')]), hasOlder: true, loading: false, pagesRead: 0 }), false);
  assert.equal(anchorKnown(nodes([shaw(1, 'hi')])), true);
});

test('only the operator\'s own words count: not a relay, not a system brief; a drained queued batch does', () => {
  assert.equal(isOperatorNode({ kind: 'user', key: 'k' }), true);
  assert.equal(isOperatorNode({ kind: 'user', key: 'k', machine: 'relay' }), false);
  assert.equal(isOperatorNode({ kind: 'user', key: 'k', machine: 'decision' }), false);
  assert.equal(isOperatorNode({ kind: 'user', key: 'k', isSystem: true }), false);
  // A batch is his only when an entry is his (gated proof 12-02: gm's first page held fallback-reaper's mail as a batch).
  assert.equal(isOperatorNode({ kind: 'queued_batch', key: 'k', entries: [{ agent: 'operator' }] }), true);
  assert.equal(isOperatorNode({ kind: 'queued_batch', key: 'k', entries: [{ agent: 'shaw' }] }, 'shaw'), true);
  assert.equal(isOperatorNode({ kind: 'queued_batch', key: 'k', entries: [{ agent: 'fallback-reaper' }] }), false);
  assert.equal(isOperatorNode({ kind: 'queued_batch', key: 'k', entries: [{ agent: 'operator', machine: 'relay' }] }), false);
  assert.equal(isOperatorNode({ kind: 'queued_batch', key: 'k' }), false);
  const mail = { kind: 'queued_batch', count: 1, ts: at(700), key: 'msg:msg_b4cc0389', audience: 'agent',
    entries: [{ agent: 'fallback-reaper', sent_ts: at(699), body: 'The 30-min rollback window of swap 700' }] } as unknown as ChatItem;
  assert.equal(needsOlder({ nodes: nodes([...tool(698), mail, ...tool(701)]), hasOlder: true, loading: false, pagesRead: 0 }), true,
    'an agent\'s mail batch never stops the reading');
  assert.equal(isOperatorNode({ kind: 'assistant', key: 'k' }), false);
  // A relay alone never stops the reading.
  assert.equal(needsOlder({ nodes: nodes([relay(1), ...tool(2)]), hasOlder: true, loading: false, pagesRead: 0 }), true);
});

test('the chat opens on the first reply after his last message, with how many of his turn\'s replies follow', () => {
  const items = [shaw(0, 'earlier'), say(1, 'old reply'), shaw(10, 'are we good?'), ...tool(11),
    say(12, 'Checking.'), ...tool(12), say(13, 'Yes, all good.'), relay(300), say(350, 'Reading the log.'), ...tool(350), ...tool(400), say(401, 'Morning: done.'), ...tool(402)];
  const ns = nodes(items);
  const t = unreadTarget(ns, null);
  assert.ok(t);
  const keyOf = (ts: string) => ns.find((x) => x.kind === 'assistant' && x.ts === ts)!;
  assert.notEqual(keyOf(at(12)).interim, true, 'main draws narration as a row (no fold yet)');
  assert.equal(t.key, keyOf(at(12)).key, 'the first reply after his message (main: narration is a row)');
  assert.equal(t.fallbackKey, ns[lastOperatorIndex(ns)].key, 'his message, when the reply has no row');
  assert.equal(t.replies, 2, 'his turn\'s two rows only: "Reading the log." and "Morning: done." are a turn a relay started (gm msg_ea1619b5)');
});

test('RED (gm ruling): only replies to turns HIS message started count; his last message is his own row, never mail', () => {
  // gm's night: his message, gm's reply; then agents' mail (tagged, and one an older server left untagged), a cron's
  // task notification, each starting a turn gm answered. Before: "N replies" counted every one of them.
  const items = [shaw(0, 'Oh so are we not pulling in contacts?'), ...tool(1), say(2, 'Checking the store.'), ...tool(2),
    say(3, 'No: 88 senders are number-only. A contacts table lands in 45 min.'),
    relay(10), ...tool(11), say(12, 'Done: relayed to intake-dev.'),
    shaw(20, '[MSG from pm-infra | high] (sent 0m ago) rotate the key'), ...tool(21), say(22, 'Rotated.'),
    shaw(30, '<task-notification><task-id>b1</task-id><status>completed</status></task-notification>'), say(31, 'The job is done.'),
    relay(40), ...tool(41), say(42, 'Acked.'), ...tool(43)];
  const ns = nodes(items);
  assert.equal(ns[lastOperatorIndex(ns)].ts, at(0), 'his last message: his own row, not the untagged [MSG from] or the notification');
  const t = unreadTarget(ns, null);
  assert.ok(t);
  assert.equal(t.key, ns.find((x) => x.kind === 'assistant' && x.ts === at(2))!.key, 'his turn\'s first reply (main: narration is a row)');
  assert.equal(t.replies, 2, 'his turn\'s two rows, not the six the agents\' turns add');
  assert.equal(catchUpLine(t.replies), '2 replies since you last looked');
  // seen already: none of the agents' turns is a reason to open up the thread
  assert.equal(unreadTarget(ns, at(3)), null);
  // the untagged mail row does not stop the reading either
  assert.equal(needsOlder({ nodes: nodes([shaw(50, '[MSG from gm] read your inbox'), ...tool(51)]), hasOlder: true, loading: false, pagesRead: 0 }), true);
  // a held message of his is not delivered yet: the reading goes on to one that is
  assert.equal(needsOlder({ nodes: nodes([shaw(60, 'later', { queued: true }), ...tool(61)]), hasOlder: true, loading: false, pagesRead: 0 }), true);
});

test('a reply is his when his own message opened its turn: mid-turn lines, hidden openers, voice lines', () => {
  const ns = nodes([shaw(0, 'first'), say(1, 'a'), shaw(2, 'steer', { mid_turn: true }), ...tool(3), say(4, 'b'), relay(5), say(6, 'c'), ...tool(7)]);
  const t = unreadTarget(ns, null);
  assert.ok(t);
  assert.equal(t.replies, 1, 'the steer is his and opens nothing; "b" ends his (second, mid-turn) message\'s turn');
  // mail that lands mid-turn (steered in) does not end his turn: his turn's reply after it is still his
  const steered = nodes([shaw(0, 'go'), say(1, 'Working.'), shaw(2, '[MSG from pm-infra] fyi', { machine: 'relay', mid_turn: true }),
    ...tool(3), say(4, 'Done for you.'), ...tool(5), relay(9)]);   // a row after it, so it is not the bottom's
  const st = unreadTarget(steered, null);
  assert.equal(st?.key, steered.find((x) => x.kind === 'assistant' && x.ts === at(1))?.key, 'his turn\'s first row (main: narration is a row)');
  assert.equal(st?.replies, 2, 'his turn runs on through a mid-turn line: "Done for you." is his too');
  const edge = nodes([shaw(0, 'hi'), say(1, 'hello'), { kind: 'text', role: 'user', text: '', uuid: 'w1', ts: at(2), reaction_wake: true } as ChatItem,
    say(3, 'thanks for the 👍'), ...tool(4)]);
  assert.equal(unreadTarget(edge, null)?.replies ?? 0, 1, 'a hidden wake opens a turn: "thanks" is not a reply to him');
  // codex r70b r1: a hidden opener after a tool (no reply next to it to mark) still ends his turn; and a turn mail started
  // that he steered mid-way is not his
  const hidden = nodes([shaw(0, 'hi'), say(1, 'A for you'), ...tool(2), { kind: 'text', role: 'user', text: '', uuid: 'e1', ts: at(3) } as ChatItem,
    say(4, 'B for a wake'), ...tool(5)]);
  const h = unreadTarget(hidden, null);
  assert.equal(h?.replies, 1, 'A only');
  assert.equal(h?.key, hidden.find((x) => x.kind === 'assistant' && x.ts === at(1))?.key);
  const steeredMail = nodes([relay(0), ...tool(1), shaw(2, 'also do X', { mid_turn: true }), ...tool(3), say(4, 'Done.'), ...tool(5)]);
  assert.equal(lastOperatorIndex(steeredMail) >= 0, true, 'his steer is his message');
  assert.equal(unreadTarget(steeredMail, null), null, 'but the turn mail started is not a reply to him');
  // a voice line he said on a call starts his turn; a held message of his starts nothing yet
  const voice = buildRenderList([relay(0), say(1, 'mail done'), { kind: 'text', role: 'user', text: 'call me back', uuid: 'v1', ts: at(2), voice_said: true } as ChatItem,
    say(3, 'Calling you back.')]) as unknown as CatchUpNode[];
  assert.equal(voice.find((x) => x.ts === at(3))?.byOperator, true);
  assert.equal(voice.find((x) => x.ts === at(1))?.byOperator, undefined);
  // a held line of his has not reached the agent: the reply after it is still the mail turn's
  const held = buildRenderList([relay(0), shaw(1, 'later', { queued: true }), say(2, 'mail done')]) as unknown as CatchUpNode[];
  assert.equal(held.find((x) => x.ts === at(2))?.byOperator, undefined);
  // his only words in view were said on a call (the call card holds them): no row of his to open on, the bottom
  assert.equal(unreadTarget(buildRenderList([relay(0), { kind: 'text', role: 'user', text: 'call me', uuid: 'v2', ts: at(1), voice_said: true } as ChatItem,
    say(2, 'On it.'), ...tool(3)]) as unknown as CatchUpNode[], null), null);
});

test('codex r70b r2: a first page that starts inside his turn reads on until the turn\'s opener is in', () => {
  const first = [shaw(5, 'and use staging', { mid_turn: true }), ...tool(6), say(7, 'Deployed to staging.'), ...tool(8), relay(9)];
  const older = [relay(-5), say(-4, 'mail done'), shaw(0, 'deploy r71 please'), ...tool(1)];
  assert.equal(needsOlder({ nodes: nodes(first), hasOlder: true, loading: false, pagesRead: 0 }), true, 'his steer alone: the opener is older');
  const { loaded, read } = open([first, older]);
  assert.equal(read, 1);
  const t = unreadTarget(nodes(loaded), null);
  assert.equal(t?.replies, 1, 'the reply to his turn counts once its opener is known');
  // a steer of his inside a mail turn: the mail opener is in, so the reading stops, and the turn is not his
  const inMail = nodes([relay(0), shaw(1, 'also X', { mid_turn: true }), ...tool(2), say(3, 'Done.'), ...tool(4)]);
  assert.equal(needsOlder({ nodes: inMail, hasOlder: true, loading: false, pagesRead: 0 }), false);
  assert.equal(unreadTarget(inMail, null), null);
});

test('a newer seen mark moves the target on; all seen, or the reply is the newest row, opens at the bottom', () => {
  const items = [shaw(10, 'are we good?'), say(13, 'Yes.'), ...tool(14), say(401, 'Morning: done.'), ...tool(402), relay(900)];
  const ns = nodes(items);
  const t = unreadTarget(ns, at(13));
  assert.ok(t);
  assert.equal(t.key, ns.find((x) => x.kind === 'assistant' && x.ts === at(401))!.key);
  assert.equal(unreadTarget(ns, at(401)), null, 'everything seen: the bottom, as before');
  assert.equal(unreadTarget(nodes([shaw(1, 'hi'), ...tool(2), say(3, 'hello')]), null), null, 'the newest row: the bottom');
  assert.equal(unreadTarget(nodes([...tool(1), say(2, 'x'), ...tool(3)]), null), null, 'no operator row and no mark: the bottom');
  assert.equal(unreadTarget(nodes([shaw(1, 'hi'), ...tool(2)]), null), null, 'no reply yet');
});

test('the line says how many', () => {
  assert.equal(catchUpLine(1), '1 reply since you last looked');
  assert.equal(catchUpLine(16), '16 replies since you last looked');
});

test('the seen mark only moves forward, and a store that throws is no mark', () => {
  const m = new Map<string, string>();
  const store = { getItem: (k: string) => m.get(k) ?? null, setItem: (k: string, v: string) => { m.set(k, v); } };
  writeSeen('gm', at(10), store);
  writeSeen('gm', at(5), store);
  assert.equal(readSeen('gm', store), at(10));
  writeSeen('gm', at(20), store);
  assert.equal(readSeen('gm', store), at(20));
  writeSeen('gm', null, store);
  assert.equal(readSeen('gm', store), at(20));
  assert.equal(readSeen('other', store), null);
  const bad = { getItem: () => { throw new Error('denied'); }, setItem: () => { throw new Error('denied'); } };
  assert.equal(readSeen('gm', bad), null);
  assert.doesNotThrow(() => writeSeen('gm', at(1), bad));
  assert.equal(newestReplyTs(nodes([say(1, 'a'), ...tool(2), say(3, 'b'), ...tool(4)])), at(3));
});

test('wiring: the chat catches up without a scroll and opens on the target (TranscriptChatView)', () => {
  const src = readFileSync(new URL('../components/chat/TranscriptChatView.tsx', import.meta.url), 'utf8');
  assert.match(src, /if \(paged\.canLoad && needsOlder\(\{ nodes: catchNodes, hasOlder: paged\.hasOlder, loading: paged\.loading, pagesRead: c\.pages \}\)\) \{\n\s+c\.pages \+= 1;\n\s+void paged\.loadOlder\(\);/);
  assert.match(src, /const target = unreadTarget\(catchNodes, c\.seen\);/);
  assert.match(src, /el\.scrollIntoView\(\{ block: 'start' \}\);\n[\s\S]{0,240}?stick\.hold\(\);\n\s+setCatchUp\(/);
  assert.match(src, /if \(!target \|\| !sc \|\| !stick\.following\(\)\) return;/, 'never pulls a reader who scrolled meanwhile');
  // Review (busy seats): the reader's place is the hook's flag, not the geometry a reveal or glide keeps above the bottom.
  assert.doesNotMatch(src.slice(src.indexOf('const frame = requestAnimationFrame'), src.indexOf('setCatchUp({ agentId, replies: target.replies })')),
    /isAtBottom\(/, 'the jump never asks the geometry');
  const stickSrc = readFileSync(new URL('./useStickToBottom.ts', import.meta.url), 'utf8');
  assert.match(stickSrc, /const following = useCallback\(\(\) => atBottom\.current, \[\]\);/);
  assert.match(stickSrc, /return \{ onScroll, follow, toBottom, hold, following \};/);
  // A jump that cannot move holds nothing: the chat goes on following.
  assert.match(src, /const before = sc\.scrollTop;\n\s+el\.scrollIntoView\(\{ block: 'start' \}\);\n(?:\s+\/\/[^\n]*\n)*\s+if \(Math\.abs\(sc\.scrollTop - before\) < 1\) return;\n\s+stick\.hold\(\);/);
  assert.match(src, /if \(caught\.current\?\.agentId !== agentId\) caught\.current = \{ agentId, pages: 0, seen: readSeen\(agentId\), phase: 'open' \}/,
    'each seat\'s visit starts its own count and reads the mark first');
  assert.match(src, /caught\.current\.phase !== 'done'/, 'nothing is marked seen before the open\'s jump');
  // Above the rows (codex r1: after them, a top-sticky line stays below the view once the chat jumps up).
  const line = src.indexOf('data-testid="catch-up-line"'), rows = src.indexOf('<div ref={columnRef}');
  assert.ok(line > 0 && rows > 0 && line < rows, 'the line is drawn before the rows');
  assert.match(src, /if \(paged\.canLoad && needsOlder\(/, 'no page counted or awaited when none can be read');
  const hook = readFileSync(new URL('./threadKit/useOlderPages.ts', import.meta.url), 'utf8');
  assert.match(hook, /const canLoad = pages\.hasOlder && !!\(pages\.cursor \?\? firstCursor\(joined\.items\)\);/);
  assert.match(src, /c\.phase = 'done';\n\s+setOpenDone\(agentId\);/, 'an open with no jump still marks what shows as seen');
  assert.match(src, /useEffect\(\(\) => \{ markSeen\(\); \}, \[markSeen, catchUp, openDone\]\);/);
  assert.match(src, /onScroll=\{onThreadScroll\}/);
});
