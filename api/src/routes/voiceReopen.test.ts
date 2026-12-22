/**
 * POST /api/approvals/unified/:id/reopen: the owner reopens a card friday answered by voice. The bridge argv carries
 * his words as a value (a reason that starts with "-" never becomes a flag) and always a --peer, so the core
 * (watch_gateway.voice_reopen) can refuse an agent caller; the route itself is admin-only.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { voiceReopenArgv } from './_canonical-approvals.js';

const SRC = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'unified-approvals.ts'), 'utf-8');

test('the argv names the verb, keeps the words a value, and always carries a peer', () => {
  const a = voiceReopenArgv('apr_1', '--help me', { peer: '127.0.0.1:5000:8888', forwardedFor: '100.64.0.9' });
  assert.deepEqual(a.slice(1), ['reopen-voice', '--id', 'apr_1', '--why=--help me', '--peer', '127.0.0.1:5000:8888',
                                '--forwarded-for', '100.64.0.9']);
  const b = voiceReopenArgv('apr_2', '   ', undefined);
  assert.deepEqual(b.slice(1), ['reopen-voice', '--id', 'apr_2', '--peer', 'unknown'], 'no words: no --why; no socket: unknown');
});

test('the route is admin-only and answers with the core status', () => {
  const route = SRC.slice(SRC.indexOf("router.post('/:id/reopen'"));
  const body = route.slice(0, route.indexOf('\n});'));
  assert.match(body, /isUnscopedAdmin\(principal\(req\)\) && installRole\(req\) === 'admin'/);
  assert.match(body, /res\.status\(403\)/);
  assert.match(body, /canonicalVoiceReopen\(id, req\.body\?\.why, answerPeer\(req\)\)/);
  assert.match(body, /res\.status\(out\.status\)\.json\(out\.body\)/);
});
