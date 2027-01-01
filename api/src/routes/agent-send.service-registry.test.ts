/**
 * The real deps of POST /api/agents/:id/send read "is this seat a service" from the registry row's runtime, so the
 * shipped route refuses a service seat, not only a test double. Run:
 * npx tsx --test src/routes/agent-send.service-registry.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';

const dir = testTmpDir('agent-send-service-');
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: {
  'demo-svc': { tmux_session: 'demo-svc', runtime: 'service' },
  'dev-demo': { tmux_session: 'dev-demo', runtime: 'claude' },
  'old-demo': { tmux_session: 'old-demo' },
  'bot-demo': { tmux_session: 'bot-demo', runtime: 'service', machine: 'external', contact: { inbox: 'bot-demo' } },
  'hook-demo': { tmux_session: 'hook-demo', runtime: 'service', contact: { inbox: 'hook-demo' } },
  'ext-demo': { tmux_session: 'ext-demo', runtime: 'service', machine: 'external' } } }));
process.env.ORCHESTRA_DIR = dir;

test('the default deps read runtime "service" from the registry row', async () => {
  const { defaultAgentSendDeps } = await import('./agent-send.js');
  const isService = defaultAgentSendDeps.isService!;
  assert.equal(typeof isService, 'function');
  assert.equal(isService('demo-svc'), true);
  assert.equal(isService('dev-demo'), false);
  assert.equal(isService('old-demo'), false);      // a row with no runtime is not a service
  assert.equal(isService('no-such-seat'), false);
  // an external service with its own mailbox (a bot woken by fleet mail) reads words: never refused
  assert.equal(isService('bot-demo'), false);
  assert.equal(isService('hook-demo'), false);
  assert.equal(isService('ext-demo'), false);      // operated elsewhere, even with no inbox on the row
});
