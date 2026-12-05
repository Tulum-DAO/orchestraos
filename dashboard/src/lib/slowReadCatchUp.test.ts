// The catch-up open's review found it (it ran on the live dashboard too): on a slow revisit the chat opened on the
// cached window. seatReady (the gate catching up waited for) turns true READY_FALLBACK_MS after the switch, or on a
// failed read, with no fresh rows yet: the open ran on the cached rows, found nothing unseen, finished, and the fresh
// replies that landed after were marked seen at the bottom with no jump and no "N replies since you last looked" line.
// Catching up now waits for this visit's fresh rows. With it: a list held at its 1500-row cap no longer stalls the
// older-page reads, and a reply with only tool work after it opens at the bottom (no jump, no line that flashes).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { buildRenderList, type ChatItem } from './transcript.ts';
import { unreadTarget, type CatchUpNode } from './threadKit/catchUp.ts';
import { pageWatch } from './threadKit/useOlderPages.ts';
import { transcriptKey } from './threadKit/paging.ts';
import { MAX_CLIENT_ITEMS, mergeWindow } from './transcriptStream.ts';

let n = 0;
const at = (min: number) => new Date(Date.UTC(2026, 11, 2, 4, 0) + min * 60_000).toISOString();
const tool = (min: number): ChatItem[] => {
  const id = `toolu_${++n}`;
  return [{ kind: 'tool_use', id, tool: 'Bash', input: { command: 'ls' }, uuid: `u${n}a`, ts: at(min) } as ChatItem,
    { kind: 'tool_result', tool_use_id: id, text: 'ok', uuid: `u${n}b`, ts: at(min) } as ChatItem];
};
const say = (min: number, text: string): ChatItem => ({ kind: 'text', role: 'assistant', text, uuid: `a${++n}`, ts: at(min) }) as ChatItem;
const shaw = (min: number, text: string): ChatItem => ({ kind: 'text', role: 'user', text, uuid: `s${++n}`, ts: at(min) }) as ChatItem;
const relay = (min: number): ChatItem =>
  ({ kind: 'text', role: 'user', text: '[MSG from pm-infra] read your inbox', machine: 'relay', uuid: `r${++n}`, ts: at(min) }) as ChatItem;
const nodes = (items: ChatItem[]) => buildRenderList(items) as unknown as CatchUpNode[];

const chat = readFileSync(new URL('../components/chat/TranscriptChatView.tsx', import.meta.url), 'utf8');

test('RED (live): catching up waits for this visit\'s fresh rows, never for seatReady', () => {
  const gate = chat.match(/const catchingUp = ([^;]+);/);
  assert.ok(gate, 'the catch-up gate');
  assert.match(gate[1], /freshFor === agentId/, 'gated on the seat\'s fresh rows');
  assert.doesNotMatch(gate[1], /seatReady/, 'seatReady turns true on a timer or a failed read: not a gate for the open');
  assert.match(chat, /const \[freshFor, setFreshFor\] = useState<string \| null>\(null\);/);
});

test('RED (live): only a read the route answered with no error, or the stream\'s rows, are fresh; a failure is not', () => {
  const read = chat.slice(chat.indexOf('const read = async (): Promise<boolean> =>'), chat.indexOf('/** One read (the one in flight'));
  const ok = read.slice(0, read.indexOf('} catch (e) {'));
  const failed = read.slice(read.indexOf('} catch (e) {'));
  assert.match(ok, /setItems\(\(prev\) => mergeWindow\(prev, pollItems\(prev, r\)\)\);\n\s+if \(!r\.error\) setFreshFor\(agentId\);/,
    'set in the same tick as the rows it vouches for, and not for a "no transcript" answer');
  assert.ok(ok.indexOf('setFreshFor') > ok.indexOf('if (cancelled || streamLive) return true;'), 'not for a closed view');
  assert.doesNotMatch(failed, /setFreshFor/, 'a failed or late read leaves the cached window not fresh');
  const items = chat.slice(chat.indexOf('onItems: (its) => {'), chat.indexOf('onFallback: () => {'));
  assert.match(items, /setItems\(\(prev\) => mergeWindow\(prev, its\)\);\n\s+if \(its\.length\) setFreshFor\(agentId\);/,
    'an empty snapshot (an API restart) keeps the cached rows and is not fresh');
  assert.equal(chat.match(/setFreshFor\(/g)?.length, 2, 'set nowhere else (not by a timer, not by a failure)');
});

test('RED (live): nothing is marked seen before the fresh rows', () => {
  const seen = chat.slice(chat.indexOf('const markSeen = useCallback(() => {'));
  assert.match(seen.slice(0, 300), /if \(freshFor !== agentId \|\| caught\.current\?\.agentId !== agentId \|\| caught\.current\.phase !== 'done' \|\| !sc\) return;/);
  assert.match(seen, /\}, \[agentId, newestReply, freshFor\]\);/);
});

test('RED (live): a list held at the cap still fires the next older-page read when its top row moves on', () => {
  const rows = (from: number) => Array.from({ length: MAX_CLIENT_ITEMS }, (_, i) => say(from + i, `row ${from + i}`));
  const held = rows(0);
  // A row in, the oldest out: the same length, another top row (lib/transcriptStream mergeWindow at the cap).
  const moved = mergeWindow(held, [...held.slice(-5), say(MAX_CLIENT_ITEMS, 'new')]);
  assert.equal(moved.length, held.length, 'the cap holds the length');
  assert.notEqual(transcriptKey(moved[0]), transcriptKey(held[0]), 'the top row moved on');
  assert.notEqual(pageWatch(moved, transcriptKey), pageWatch(held, transcriptKey), 'so the watch changes');
  assert.equal(pageWatch(held, transcriptKey), pageWatch([...held], transcriptKey), 'and stays put while nothing moves');
  assert.equal(pageWatch([], transcriptKey), '0');
  const near = chat.slice(chat.indexOf('useNearTop(scrollRef'));
  assert.match(near.slice(0, 120), /useNearTop\(scrollRef, sentinelRef, \(\) => \{ void paged\.loadOlder\(\); \}, pageWatch\(paged\.items, transcriptKey\),/);
});

test('RED (live): a reply with only tool work after it is the bottom\'s: no jump, no line', () => {
  // The turn's last words rest (lib/transcript turnTexts) though a tool call follows them: they are the newest row drawn.
  assert.equal(unreadTarget(nodes([shaw(1, 'hi'), say(2, 'hello'), ...tool(3)]), null), null);
  assert.equal(unreadTarget(nodes([shaw(1, 'hi'), say(2, 'hello'), ...tool(3), ...tool(4)]), null), null);
  const thinking = nodes([shaw(1, 'hi'), say(2, 'hello'), { kind: 'thinking', role: 'assistant', text: 'next step', uuid: `k${++n}`, ts: at(3) } as ChatItem]);
  assert.ok(thinking.some((x) => x.kind === 'thinking'), 'a thinking row is drawn after it');
  assert.equal(unreadTarget(thinking, null), null, 'thinking after it is tool work too');
  // A row of another kind after it (mail opening a turn) still leaves the reply above the bottom: the chat jumps.
  const ns = nodes([shaw(1, 'hi'), say(2, 'hello'), ...tool(3), relay(4), ...tool(5), say(6, 'mail done')]);
  const t = unreadTarget(ns, null);
  assert.ok(t, 'a target');
  assert.equal(t.key, ns.find((x) => x.kind === 'assistant' && x.ts === at(2))!.key);
  assert.equal(t.replies, 1);
});
