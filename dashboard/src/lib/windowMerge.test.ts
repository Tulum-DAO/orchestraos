// The chat never throws away turns it has drawn (a chat fell to one bubble under "Reconnecting…"
// while its transcript route took 11-20 s). A window merges into what is drawn, never replaces it; an empty or short
// window keeps the rows above it; a slow route gets one read at a time, further apart while it keeps failing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { applyStreamEvent, mergeWindow, nextPollDelay, POLL_MS, POLL_MAX_MS, reduceStream } from './transcriptStream.ts';
import { cachedWindow, rememberWindow, CACHED_ITEMS } from './seatWindow.ts';
import { CHAT_WINDOW } from './transcriptUrl.ts';
import { joinHead, joinTail, transcriptKey } from './threadKit/paging.ts';

type It = { kind: string; role: string; text: string; uuid: string };
const it = (uuid: string, text = uuid) => ({ kind: 'text', role: 'assistant', text, uuid }) as never as It;
const run = (from: number, to: number) => Array.from({ length: to - from }, (_, i) => it(`u${from + i}`));
const ids = (xs: readonly object[]) => xs.map((x) => (x as It).uuid);
const snap = (items: It[], session_id: string | null = 's1') =>
  ({ type: 'snapshot' as const, id: 'x', agent_id: 'gm', session_id, grammar_version: 2, items: items as never[] });
const delta = (items: It[]) => ({ ...snap(items), type: 'delta' as const });

test('an empty window never empties a drawn thread, with or without a session', () => {
  const drawn = run(0, 150);
  assert.deepEqual(ids(mergeWindow(drawn as never[], [])), ids(drawn));
  assert.deepEqual(ids(applyStreamEvent(drawn as never[], snap([], 's2'))), ids(drawn));
  assert.deepEqual(ids(applyStreamEvent(drawn as never[], snap([], null))), ids(drawn));
  assert.deepEqual(mergeWindow([], []), []);
});

test('a short window over a longer thread keeps every row above it, and its own copies win from where they meet', () => {
  const drawn = run(0, 150);
  const next = [...run(140, 149), it('u149', 'grown'), it('u150')];
  const out = mergeWindow(drawn as never[], next as never[]) as never as It[];
  assert.deepEqual(ids(out), [...ids(run(0, 150)), 'u150']);
  assert.equal(out.find((x) => x.uuid === 'u149')!.text, 'grown');
  // One bubble's worth of window is a merge, not the thread.
  assert.equal(mergeWindow(drawn as never[], [it('u149')] as never[]).length, 150);
});

test('a reconnect snapshot of the newest 40 over a 150-row thread keeps all 150, then deltas append', () => {
  let items = applyStreamEvent([], snap(run(0, 150)));
  items = applyStreamEvent(items, snap(run(120, 160)));
  assert.deepEqual(ids(items), ids(run(0, 160)));
});

// After an empty snapshot the server's tail starts from nothing, so its next delta is the WHOLE transcript from offset 0
// (api services/transcript-tail.ts refresh/delta): merged, not appended.
test('after an empty snapshot, the next delta is merged: the same chat once, no row twice; a new chat switches', () => {
  let s = reduceStream({ items: [], afterEmpty: false }, snap(run(0, 150)));
  s = reduceStream(s, snap([], 's1'));
  assert.deepEqual(ids(s.items), ids(run(0, 150)), 'the empty snapshot keeps the thread');
  s = reduceStream(s, delta(run(0, 151)));
  assert.deepEqual(ids(s.items), ids(run(0, 151)), 'the delta from 0 is the same chat plus one: no row twice');
  s = reduceStream(s, delta([it('u151')]));
  assert.deepEqual(ids(s.items), ids(run(0, 152)), 'after that, deltas append again');
  // /clear or a new session: an empty reset snapshot keeps what is drawn until the new chat's first line, then switches.
  s = reduceStream(s, { ...snap([], 's2'), reset: true });
  assert.equal(s.items.length, 152);
  s = reduceStream(s, delta([it('n0'), it('n1')]));
  assert.deepEqual(ids(s.items), ['n0', 'n1']);
});

// A change inside the overlap (a held message become the delivered one, an interrupted line put in before the tail)
// must not make the window look like another chat: it meets where its first item is.
test('a window whose tail differs from the drawn one still meets it: the rows above stay, the window wins below', () => {
  const drawn = [...run(0, 100), it('held-1')];
  const next = [...run(70, 100), it('u100')];
  assert.deepEqual(ids(mergeWindow(drawn as never[], next as never[])), [...ids(run(0, 100)), 'u100']);
  // An item put in near the window's top: the window still meets at its first item the drawn list knows.
  const next2 = [it('ins-0'), ...run(71, 101)];
  const out = ids(mergeWindow(run(0, 100) as never[], next2 as never[]));
  assert.deepEqual(out.slice(0, 71), ids(run(0, 71)));
  assert.equal(new Set(out).size, out.length, 'no row twice');
  assert.equal(out[out.length - 1], 'u100');
});

// Keys are not unique everywhere: every call card is "|text|" (no uuid, no id), and a codex
// seat's uuids are per-file ordinals that repeat in its next generation. The loose meet must not lose or mix them.
test('the loose meet keeps an older call card, and never meets a new generation far up the list', () => {
  const card = (start: string) => ({ kind: 'text', role: 'assistant', text: `call ${start}` }) as never as It;
  const head = [card('old'), ...run(0, 60), it('held-1')];
  const live = [...run(40, 60), card('new'), it('u60')];
  const out = mergeWindow(head as never[], live as never[]) as never as It[];
  assert.equal(out[0].text, 'call old', 'the older call card stays');
  assert.equal(out.filter((x) => x.text?.startsWith('call ')).length, 2);
  // A window that starts on a call card (or on a line's later block, same key as its earlier one): each drawn once.
  const top = mergeWindow([...run(0, 60), card('c'), ...run(60, 80), it('held-3')] as never[], [card('c'), ...run(60, 81)] as never[]) as never as It[];
  assert.equal(top.filter((x) => x.text === 'call c').length, 1, 'the card once');
  assert.equal(top.length, 82);
  const blk = (n: number) => ({ kind: 'text', role: 'assistant', text: `block ${n}`, uuid: 'L' }) as never as It;
  const cut = mergeWindow([...run(0, 50), blk(0), blk(1), ...run(50, 70), it('held-4')] as never[], [blk(1), ...run(50, 71)] as never[]) as never as It[];
  assert.deepEqual(cut.filter((x) => x.uuid === 'L').map((x) => x.text), ['block 0', 'block 1'], 'the line\'s first block stays');
  const whole = mergeWindow([...run(0, 50), blk(0), blk(1), ...run(50, 70), it('held-8')] as never[], [blk(0), blk(1), ...run(50, 71)] as never[]) as never as It[];
  assert.deepEqual(whole.filter((x) => x.uuid === 'L').map((x) => x.text), ['block 0', 'block 1'], 'a window from the line\'s first block: each once');
  // The window's first row far up a list that holds many held rows past the window: still once.
  const far = mergeWindow([...run(0, 30), ...run(30, 41), ...Array.from({ length: 12 }, (_, n) => it(`held-x${n}`))] as never[], [...run(30, 41), it('u41')] as never[]) as never as It[];
  assert.equal(far.filter((x) => x.uuid === 'u30').length, 1);
  // A window that starts with six call cards (a burst) still meets past them.
  const burst = [...run(0, 60), ...[1, 2, 3, 4, 5, 6].map((n) => card(`b${n}`)), ...run(60, 70), it('held-5')];
  const burstWin = [...[1, 2, 3, 4, 5, 6].map((n) => card(`b${n}`)), ...run(60, 71)];
  assert.equal(mergeWindow(burst as never[], burstWin as never[]).length, 77);
  // A codex seat's next generation numbers its lines from 0 again: its window is not the old one's start.
  const gen = (g: string, from: number, to: number) => Array.from({ length: to - from },
    (_, i) => ({ ...it(String(from + i), `${g}${from + i}`), ts: `${g}-${from + i}` }) as never as It);
  const old = [...gen('a', 0, 100), it('held-2')];
  const fresh = [it('rot:s2'), ...gen('b', 0, 3)];
  assert.deepEqual(mergeWindow(old as never[], fresh as never[]).map((x) => (x as never as It).text), ['rot:s2', 'b0', 'b1', 'b2']);
  // ...and the older pages hear it as another conversation (lib/threadKit/useOlderPages.ts drops them on `reset`).
  assert.equal(joinTail(old as never[], fresh as never[], transcriptKey).reset, true);
  // A SHORT old generation (its ordinals inside the window's reach), and a new one read further on (no marker in its
  // window): the same keys, other lines (their times differ): another conversation, not a meet.
  const at = (g: string, n: number, ts: string) => ({ ...it(String(n), `${g}${n}`), ts }) as never as It;
  const shortOld = [...Array.from({ length: 121 }, (_, n) => at('a', n, `2026-11-26T01:${String(n % 60).padStart(2, '0')}:00Z`)), it('held-6')];
  const later = Array.from({ length: 40 }, (_, k) => at('b', 71 + k, `2026-11-26T05:${String(k).padStart(2, '0')}:30Z`));
  assert.equal(joinTail(shortOld as never[], later as never[], transcriptKey).reset, true);
  const tiny = [...Array.from({ length: 10 }, (_, n) => at('a', n, `2026-11-26T01:0${n}:00Z`)), it('held-7')];
  const tinyNew = [it('rot:s3'), ...Array.from({ length: 3 }, (_, n) => at('b', n, `2026-11-26T06:0${n}:00Z`))];
  assert.equal(joinTail(tiny as never[], tinyNew as never[], transcriptKey).reset, true);
});

// A held batch keeps ONE identity while it drains, its time moving on (api services/queued-merge.ts): the same card.
test('a held batch whose time moved is still the same card: drawn once', () => {
  const batch = (ts: string) => ({ kind: 'queued_batch', role: 'user', text: 'held', key: 'msg:42', ts }) as never as It;
  const drawn = [...run(0, 40), batch('t1'), ...run(40, 50), it('held-9')];
  const out = mergeWindow(drawn as never[], [batch('t2'), ...run(40, 51)] as never[]) as never as It[];
  assert.equal(out.filter((x) => x.kind === 'queued_batch').length, 1);
});

// An older page above the list drops only what is the SAME item (key and time): a codex seat's older generation
// reuses its line numbers, and those are other lines.
test('an older page from an earlier generation never takes the newer generation\'s lines off the list', () => {
  const line = (n: number, g: string) => ({ ...it(String(n), `${g}${n}`), ts: `${g}-${n}` }) as never as It;
  const list = [it('rot:s2'), line(7, 'b'), line(9, 'b')];
  const page = [line(6, 'a'), line(7, 'a'), line(8, 'a'), line(9, 'a')];
  assert.deepEqual(joinHead(page as never[], list as never[], transcriptKey).map((x) => (x as never as It).text),
    ['a6', 'a7', 'a8', 'a9', 'rot:s2', 'b7', 'b9']);
});

test('the switch cache keeps the newest rows only, so a revisit draws a window, not the whole merged thread', () => {
  rememberWindow('gm-cache-test', run(0, 1000) as never[]);
  assert.equal(cachedWindow('gm-cache-test')!.length, CACHED_ITEMS);
  assert.equal((cachedWindow('gm-cache-test')!.at(-1) as never as It).uuid, 'u999');
});

test('a window that does not meet the thread at all is another conversation (or a jump past it): it is drawn alone', () => {
  // Scrolling up reads the rest back (lib/threadKit/useOlderPages.ts pages from its first line).
  assert.deepEqual(ids(mergeWindow(run(0, 50) as never[], run(500, 540) as never[])), ids(run(500, 540)));
});

test('one read at a time on the poll lane, further apart while the route keeps failing, back to the cadence on an answer', () => {
  assert.equal(nextPollDelay(POLL_MS, true), POLL_MS);
  assert.equal(nextPollDelay(POLL_MS, false), POLL_MS * 2);
  assert.equal(nextPollDelay(POLL_MS * 4, false), POLL_MS * 8);
  assert.equal(nextPollDelay(POLL_MAX_MS, false), POLL_MAX_MS);
  assert.equal(nextPollDelay(POLL_MAX_MS, true), POLL_MS);
});

test('the chat asks for the newest window, merges every answer into what it drew, and polls one read at a time', () => {
  assert.equal(CHAT_WINDOW, 40);
  const v = readFileSync(new URL('../components/chat/TranscriptChatView.tsx', import.meta.url), 'utf8');
  assert.match(v, /fetchTranscript\(agentId, CHAT_WINDOW, \{ signal: ctl\.signal \}\)/);
  assert.match(v, /subscribeTranscriptStream\(agentId, CHAT_WINDOW,/);
  assert.doesNotMatch(v, /fetchTranscript\(agentId, 150\)|subscribeTranscriptStream\(agentId, 150/);
  const send = readFileSync(new URL('./agentSendFlow.ts', import.meta.url), 'utf8');
  assert.match(send, /fetchTranscript\(agentId, PROBE_WINDOW(, \{ signal: ctl\.signal \})?\)/, 'the send probe reads wider than the chat window');
  assert.match(send, /export const PROBE_WINDOW = 150;/);
  const rail = readFileSync(new URL('../components/workbench/AgentRail.tsx', import.meta.url), 'utf8');
  assert.match(rail, /fetchTranscript\(id, CHAT_WINDOW\)/);
  assert.match(v, /setTimeout\(\(\) => ctl\.abort\(\), READ_TIMEOUT_MS\)/, 'a read that never settles is given up');
  assert.match(v, /stop\.abort\(\);/, 'and the one in flight ends with the view');
  assert.match(v, /setItems\(\(prev\) => mergeWindow\(prev, its\)\)/);
  assert.match(v, /setItems\(\(prev\) => mergeWindow\(prev, pollItems\(prev, r\)\)\)/);
  assert.doesNotMatch(v, /setInterval\(tick/);
});
