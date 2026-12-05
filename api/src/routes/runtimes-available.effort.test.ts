/**
 * Each model's default effort in GET /api/runtimes/available (lib/effortDefault.ts): the level an agent with no level
 * set runs, with where it comes from, so the picker names it ("High") instead of "CLI default". Added when served,
 * never stored in the response cache; a provider without effort levels gets none. Codex's own per-model default comes
 * from its model/list (`default_effort_key`).
 *
 * Run: npx tsx --test src/routes/runtimes-available.effort.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { readFileSync } from 'node:fs';
import {
  createRuntimesAvailableRouter, withDefaultEfforts,
  type CacheIO, type ModelInfo, type ProbeDeps, type ProviderConfig, type RuntimesAvailableResponse,
} from './runtimes-available.js';
import { probeModelCatalog, type ModelProbeConfig, type ProbeExec } from './model-catalog.js';
import { createEffortDefaults, UNKNOWN_EFFORT, type EffortDefaults } from '../lib/effortDefault.js';

const cap = { text: true, image: false, audio: false, video: false, context_window: null };
const model = (id: string, extra: Partial<ModelInfo> = {}): ModelInfo => ({ id, label: id, capabilities: cap, ...extra });

const WORDS = { modelSetting: 'model words', userSetting: 'user words', served: 'served words', servedNotUser: 'served, not user',
  servedSameAsUser: 'served, same as user', cli: 'cli words' };
const efforts = (): EffortDefaults => createEffortDefaults({
  runtimes: {
    codex: { words: WORDS, userSettingAlwaysApplies: true, readSettings: () => ({ user: null, byModel: {} }) },
    claude: { words: WORDS, userSettingAlwaysApplies: false, readSettings: () => ({ user: 'medium', byModel: { 'claude-opus-5': 'low' } }) },
  },
  run: async () => { throw new Error('no CLI in tests'); }, env: {},
});

test('withDefaultEfforts: every model of an installed runtime with effort gets default_effort; others none', () => {
  const resp: RuntimesAvailableResponse = { probed_at: 1, ttl_s: 300, providers: [
    { id: 'codex', label: 'Codex', logo_svg: '', installed: true, authed: true, model_catalog_source: 'probe', model_catalog_valid_ids: [],
      models: [model('gpt-6-astra', { served_effort: 'low' }), model('gpt-x')] },
    { id: 'claude', label: 'Claude', logo_svg: '', installed: true, authed: true, model_catalog_source: 'probe', model_catalog_valid_ids: [],
      models: [model('claude-opus-5'), model('opus')] },
    { id: 'grok', label: 'Grok', logo_svg: '', installed: true, authed: true, model_catalog_source: 'probe', model_catalog_valid_ids: [],
      models: [model('grok-4.7')] },
    { id: 'gemini', label: 'Gemini', logo_svg: '', installed: false, authed: false, model_catalog_source: 'static', model_catalog_valid_ids: [],
      models: [model('gemini-3.1-pro')] },
  ] };
  const out = withDefaultEfforts(resp, efforts());
  const [codex, claude, grok, gemini] = out.providers;
  assert.deepEqual(codex.models[0].default_effort, { level: 'low', source: 'served', from: 'served words' });
  assert.deepEqual(codex.models[1].default_effort, UNKNOWN_EFFORT, 'not known is said, never left out or guessed');
  assert.deepEqual(claude.models[0].default_effort, { level: 'low', source: 'model_setting', from: 'model words' });
  assert.deepEqual(claude.models[1].default_effort, UNKNOWN_EFFORT, 'Claude\'s CLI not asked yet: its top-level setting is not claimed');
  assert.equal('default_effort' in grok.models[0], false, 'a runtime without effort levels');
  assert.equal('default_effort' in gemini.models[0], false);
  assert.equal(withDefaultEfforts(resp, null), resp, 'no effort source: unchanged');
  assert.equal('default_effort' in resp.providers[0].models[0], false, 'the input is not changed');
});

test('the route serves default_effort, and the response cache never stores it', async () => {
  const written: RuntimesAvailableResponse[] = [];
  const io: CacheIO = { readCache: () => null, writeCache: (v) => { written.push(v); } };
  const codex: ProviderConfig = { id: 'codex', label: 'Codex', logo_svg: '', cli: 'codex', aliases: [], detect: { cmd: 'which codex' },
    auth_probe: { kind: 'cli-json', cmd: 'codex login status' }, model_catalog: { source: 'static', static: [] } };
  const deps: ProbeDeps = {
    loadProviders: () => [codex], isInstalled: () => true, probeAuth: () => ({ authed: true }),
    loadModelCatalog: () => ({ models: [model('gpt-5.6-terra', { served_effort: 'medium' })], valid_ids: ['gpt-5.6-terra'], source: 'probe' as const }),
    publishLiveCatalog: () => {}, now: () => 1,
  };
  const { router } = createRuntimesAvailableRouter(deps, io, null, efforts());
  const app = express(); app.use('/api/runtimes', router);
  const server = http.createServer(app);
  await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
  try {
    const port = (server.address() as { port: number }).port;
    const body = await (await fetch(`http://127.0.0.1:${port}/api/runtimes/available`)).json() as RuntimesAvailableResponse;
    assert.deepEqual(body.providers[0].models[0].default_effort, { level: 'medium', source: 'served', from: 'served words' });
    assert.equal('default_effort' in written[0].providers[0].models[0], false);
    assert.equal(written[0].providers[0].models[0].served_effort, 'medium', 'the catalog\'s own default is kept with the catalog');
  } finally {
    await new Promise<void>((r) => server.close(() => r()));
  }
});

test('the catalog probe reads a model\'s own default effort (codex model/list defaultReasoningEffort)', () => {
  const providers = JSON.parse(readFileSync(new URL('../../../config/providers.json', import.meta.url), 'utf8')).providers as ProviderConfig[];
  const cfg = providers.find((p) => p.id === 'codex')!.model_catalog.probe as ModelProbeConfig;
  assert.equal(cfg.default_effort_key, 'defaultReasoningEffort', 'providers.json names the key');
  const reply = JSON.stringify({ id: 2, result: { data: [
    { id: 'gpt-6-astra', displayName: 'GPT-6-Astra', hidden: false, isDefault: true, defaultReasoningEffort: 'low', inputModalities: ['text'] },
    { id: 'gpt-5.6-terra', displayName: 'GPT-5.6-Terra', hidden: false, isDefault: false, defaultReasoningEffort: 'medium', inputModalities: ['text'] },
    { id: 'gpt-old', displayName: 'GPT-Old', hidden: false, inputModalities: ['text'] },
  ], nextCursor: null } });
  const exec: ProbeExec = () => reply;
  const r = probeModelCatalog(cfg, [], exec);
  assert.deepEqual(r.models.map((m) => [m.id, m.served_effort ?? null]), [['gpt-6-astra', 'low'], ['gpt-5.6-terra', 'medium'], ['gpt-old', null]]);
  const without = probeModelCatalog({ ...cfg, default_effort_key: undefined }, [], exec);
  assert.equal(without.models.some((m) => 'served_effort' in m), false, 'only where the probe names the key');
});
