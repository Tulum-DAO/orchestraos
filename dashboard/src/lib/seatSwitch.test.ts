// Seat switch latency: a switch could show the last seat's conversation for several seconds.
// Measured before: every switch kept the last seat's chat on screen (p50 410 ms, p95 737 ms) and fired ~20 reads at once,
// the transcript queued behind them (p50 420 ms server time). Now: the chat is keyed by seat and draws the seat's last
// window at once (lib/seatWindow), its other reads wait for the transcript's answer (stores/seatReady), and a resting
// pointer or a landing finger reads a seat ahead of the click.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { cachedWindow, rememberWindow, prefetchWindow, forgetWindows, MAX_SEATS, FRESH_MS } from './seatWindow.ts';
import { useSeatReadyStore, markSeatReady, clearSeatReady } from '../stores/seatReady.ts';
import type { ChatItem } from './transcript.ts';

const item = (n: number) => ({ kind: 'text', role: 'assistant', text: `line ${n}`, ts: `2026-11-25T07:00:${String(n).padStart(2, '0')}Z` }) as unknown as ChatItem;
const src = (rel: string) => readFileSync(new URL(rel, import.meta.url), 'utf8');

test('a seat opened before has its last window; a seat never opened has none; an empty window is not kept', () => {
  forgetWindows();
  rememberWindow('gm', [item(1), item(2)]);
  assert.deepEqual(cachedWindow('gm')?.map((i) => i.text), ['line 1', 'line 2']);
  assert.equal(cachedWindow('codex-gm'), undefined);
  rememberWindow('codex-gm', []);
  assert.equal(cachedWindow('codex-gm'), undefined, 'would draw "no messages" for a seat that has them');
});

test('only the newest MAX_SEATS seats are kept; opening one again makes it newest', () => {
  forgetWindows();
  for (let i = 0; i < MAX_SEATS; i++) rememberWindow(`s${i}`, [item(i)]);
  rememberWindow('s0', [item(0)]);                 // used again: now the newest
  rememberWindow('extra', [item(1)]);              // one past the cap: the oldest (s1) goes
  assert.ok(cachedWindow('s0'));
  assert.equal(cachedWindow('s1'), undefined);
  assert.ok(cachedWindow('extra'));
});

test('read ahead of a click: once at a time, not again while fresh, a failure keeps what was there', async () => {
  forgetWindows();
  let reads = 0;
  let release: (v: { items: ChatItem[] }) => void = () => {};
  const slow = () => { reads += 1; return new Promise<{ items: ChatItem[] }>((r) => { release = r; }); };
  const first = prefetchWindow('pm-sample', slow);
  assert.equal(await prefetchWindow('pm-sample', slow), false, 'a second hover while the first read is out');
  release({ items: [item(3)] });
  assert.equal(await first, true);
  assert.equal(reads, 1);
  assert.equal(cachedWindow('pm-sample')?.[0].text, 'line 3');
  assert.equal(await prefetchWindow('pm-sample', slow), false, 'fresh: not read again');
  // Past FRESH_MS it is read again; a failed read keeps the window it had.
  const failing = async () => { throw new Error('offline'); };
  assert.equal(await prefetchWindow('pm-sample', failing, Date.now() + FRESH_MS + 1), false);
  assert.equal(cachedWindow('pm-sample')?.[0].text, 'line 3');
});

test("the ready mark: set by the chat's first answer, cleared when it closes, so a later visit starts not ready", () => {
  clearSeatReady('gm');
  assert.equal(useSeatReadyStore.getState().ready.gm, undefined);
  markSeatReady('gm');
  assert.equal(useSeatReadyStore.getState().ready.gm, true);
  clearSeatReady('gm');
  assert.equal(useSeatReadyStore.getState().ready.gm, undefined);
});

test('wiring: the chat is keyed by seat, draws the cached window first, and holds the other reads until ready', () => {
  const feed = src('../components/agent/Feed.tsx');
  assert.match(feed, /<TranscriptChatView\s+key=\{agentId\}/);
  const chat = src('../components/chat/TranscriptChatView.tsx');
  assert.match(chat, /useState<ChatItem\[\]>\(\(\) => \(fixtureItems \? \[\] : cachedWindow\(agentId\) \?\? \[\]\)\)/);
  assert.match(chat, /useState\(\(\) => !fixtureItems && !cachedWindow\(agentId\)\)/);
  assert.match(chat, /clearSeatReady\(agentId\)/);
  // The first frame is light (the loading line), the rows on the next: the last seat's chat is replaced at once.
  assert.match(chat, /const shownItems = firstFrame \? NO_ITEMS : paged\.items;/);
  assert.match(chat, /\{loading \|\| firstFrame \? \(/);
  for (const q of ['agent-decisions', 'agent-menu-batches']) {
    const at = chat.indexOf(`queryKey: ['${q}'`);
    assert.match(chat.slice(at, at + 300), /enabled: !fixtureItems && seatReady/, q);
  }
  assert.match(chat, /useReactions\('agent-chat', seatReady \|\| fixtureItems \? agentId : null\)/);
  assert.match(chat, /if \(fixtureItems \|\| onCallHere \|\| !seatReady\) return;/);
  assert.match(src('../pages/AgentPage.tsx'), /usePollAgentJobs\(agentId, seatReady\)/);
  // The hooks honour the flag: nothing is read while the seat is not ready (source checks; no DOM in these tests).
  assert.match(src('../stores/agentJobs.ts'), /usePollAgentJobs\(agentId: string, ready = true\)[\s\S]{0,60}if \(!ready\) return;/);
  assert.match(src('./agentCallsOn.ts'), /if \(!agentId \|\| !ready\) return;/);
  assert.match(src('../components/agent/Composer.tsx'), /useAgentCallsOn\(agentId, seatReady\)/);
  assert.match(src('../components/agent/Composer.tsx'), /if \(seatReady\) void refreshModel\(\)/);
  assert.match(src('../components/workbench/AgentRail.tsx'), /onTouchStart=\{active \? undefined : \(\) => \{ void prefetchWindow\(/);
});

// A warm switch read a page of history on every visit. The light first frame draws an
// empty column while the cached window means "not loading", so the sentinel above the first row sat in range and
// useNearTop fired. Older pages wait for the rows to be drawn and for the seat's first answer (stores/seatReady).
test('wiring: no older page is read before the rows are drawn and the seat has answered', () => {
  const chat = src('../components/chat/TranscriptChatView.tsx');
  const near = chat.slice(chat.indexOf('useNearTop(scrollRef'));
  assert.match(near.slice(0, 220), /,\s*!fixtureItems && !loading && !firstFrame && seatReady && paged\.hasOlder\);/);
  // firstFrame is declared before the line that reads it.
  assert.ok(chat.indexOf('const [firstFrame, setFirstFrame]') < chat.indexOf('useNearTop(scrollRef'));
});
