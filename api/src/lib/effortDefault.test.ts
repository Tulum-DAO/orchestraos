/**
 * The effort a CLI runs when none is passed (lib/effortDefault.ts): the order (your setting for the model > your
 * setting > the provider's default > not known), the source read off the CLI's own resolution, each runtime's
 * settings file, the Claude CLI's answer, the guard against agent_effort.py's temporary /effort save, the runner's
 * deadline and process-group kill, and the per-key cache. No real Claude CLI runs and no real settings file is read.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { testTmpDir } from './testTmp.js';
import { join } from 'node:path';
import {
  CLAUDE_EFFORT_INPUT, CLAUDE_SERVED_ENV, claudeAccount, claudeEffortArgs, claudeSwitching, createEffortDefaults, defaultCliRunner,
  defaultEffortRuntimes, lowPriority, modelSettingFor, parseClaudeEffortAnswer, parseClaudeSettings, parseCodexConfig,
  resolveDefaultEffort, UNKNOWN_EFFORT,
  type CliRunner, type EffortCacheIO, type EffortRuntime, type EffortSettings,
} from './effortDefault.js';

const WORDS = { modelSetting: 'model words', userSetting: 'user words', served: 'served words', servedNotUser: 'served, not user',
  servedSameAsUser: 'served, same as user', cli: 'cli words' };

test('the order: your setting for this model, then your setting, then the provider\'s default, then not known', () => {
  const codex = { userSettingAlwaysApplies: true, words: WORDS };
  assert.deepEqual(resolveDefaultEffort({ ...codex, modelSetting: 'low', userSetting: 'medium', served: 'high' }),
    { level: 'low', source: 'model_setting', from: 'model words' });
  assert.deepEqual(resolveDefaultEffort({ ...codex, userSetting: 'medium', served: 'high' }),
    { level: 'medium', source: 'user_setting', from: 'user words' });
  assert.deepEqual(resolveDefaultEffort({ ...codex, served: 'high' }), { level: 'high', source: 'served', from: 'served words' });
  assert.deepEqual(resolveDefaultEffort({ ...codex }), UNKNOWN_EFFORT, 'no evidence: not known, never a guessed level');
  assert.deepEqual(resolveDefaultEffort({ ...codex, userSetting: 'Not a level!' }), UNKNOWN_EFFORT, 'a malformed value is no level');
  assert.equal(resolveDefaultEffort({ ...codex, userSetting: ' HIGH ' }).level, 'high', 'spelled as the CLI takes it');
});

test('Claude: the CLI\'s answer is the level; the source is the step of its resolution that decided it, not an equal value', () => {
  const claude = { userSettingAlwaysApplies: false, words: WORDS };
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'medium' }), UNKNOWN_EFFORT,
    'not asked yet: the CLI skips its top-level effortLevel for some models, so it is not claimed');
  assert.deepEqual(resolveDefaultEffort({ ...claude, modelSetting: 'low', userSetting: 'medium' }),
    { level: 'low', source: 'model_setting', from: 'model words' }, 'a per-model setting is always honoured');
  assert.deepEqual(resolveDefaultEffort({ ...claude, modelSetting: 'low', cli: 'low' }).source, 'model_setting');
  assert.deepEqual(resolveDefaultEffort({ ...claude, modelSetting: 'low', cli: 'xhigh' }),
    { level: 'xhigh', source: 'cli', from: 'cli words' }, 'the CLI wins over a file; the file is not named as the source');
  // Measured on this host, 2026-11-20, effortLevel "high": Opus 5.5 runs medium, its served default; Opus 4.7 runs
  // high (the top-level setting) over a served xhigh.
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'high', cli: 'medium', cliServed: 'medium' }),
    { level: 'medium', source: 'served', from: 'served, not user' }, 'the CLI does not apply your effortLevel to this model');
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'high', cli: 'high', cliServed: 'xhigh' }),
    { level: 'high', source: 'user_setting', from: 'user words' });
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'medium', cli: 'medium', cliServed: 'medium' }),
    { level: 'medium', source: 'served', from: 'served, same as user' },
    'equal to your setting is not "your setting": the CLI ran its served default and your setting happens to match');
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'medium', cli: 'medium' }),
    { level: 'medium', source: 'cli', from: 'cli words' }, 'no served answer: which step decided is not claimed');
  assert.deepEqual(resolveDefaultEffort({ ...claude, userSetting: 'high', cli: 'low', cliServed: 'medium' }).source, 'cli',
    'neither your setting nor the served default: something else decided');
  assert.deepEqual(resolveDefaultEffort({ ...claude, cli: 'high' }), { level: 'high', source: 'served', from: 'served words' },
    'no setting at all: the served default');
  assert.deepEqual(resolveDefaultEffort({ ...claude, modelSetting: 'low', cli: null }), UNKNOWN_EFFORT,
    'asked, and it sends no level for this model (Haiku): not known');
});

test('Codex config: top-level model_reasoning_effort, the active profile\'s first; other tables ignored', () => {
  assert.deepEqual(parseCodexConfig('model = "gpt-6-astra"\nmodel_reasoning_effort = "low"\n'), { user: 'low', byModel: {} });
  assert.deepEqual(parseCodexConfig('model_reasoning_effort = "low" # a note\n[profiles.deep]\nmodel_reasoning_effort = "high"\n').user, 'low',
    'a profile that is not active does not count');
  assert.equal(parseCodexConfig('profile = "deep"\nmodel_reasoning_effort = "low"\n[profiles.deep]\nmodel_reasoning_effort = "high"\n').user, 'high');
  assert.equal(parseCodexConfig('profile = "x"\nmodel_reasoning_effort = "low"\n[profiles.deep]\nmodel_reasoning_effort = "high"\n').user, 'low',
    'an active profile without the key: the top-level one');
  assert.equal(parseCodexConfig('[mcp_servers.a]\nmodel_reasoning_effort = "high"\n').user, null, 'only top level or the profile');
  assert.equal(parseCodexConfig('# model_reasoning_effort = "high"\n').user, null);
  assert.equal(parseCodexConfig('').user, null);
});

test('Claude settings: top-level effortLevel and modelSettings; a model\'s key found by its id, without [1m], or its resolved id', () => {
  const s = parseClaudeSettings(JSON.stringify({ effortLevel: 'medium', model: 'opus',
    modelSettings: { 'claude-fable-5-1': { effortLevel: 'medium' }, 'claude-opus-5': { effortLevel: 'low' }, 'claude-x': { other: 1 } } }));
  assert.deepEqual(s, { user: 'medium', byModel: { 'claude-fable-5-1': 'medium', 'claude-opus-5': 'low' } });
  assert.equal(modelSettingFor(s.byModel, 'claude-opus-5'), 'low');
  assert.equal(modelSettingFor(s.byModel, 'claude-opus-5[1m]'), 'low');
  assert.equal(modelSettingFor(s.byModel, 'opus', 'claude-opus-5'), 'low', 'an alias row: the model it resolves to');
  assert.equal(modelSettingFor(s.byModel, 'claude-opus-5-5'), null, 'claude-opus-5 is not a prefix match');
  assert.deepEqual(parseClaudeSettings('{not json'), { user: null, byModel: {} });
});

const answerLine = (effort: unknown, model = 'claude-opus-5') => JSON.stringify({
  type: 'control_response',
  response: { subtype: 'success', request_id: 'orchestraos-effort-probe',
    response: { effective: { effortLevel: 'medium' }, sources: [], applied: { model, effort, advisor: null } } },
});

test('the Claude question: get_settings only, no hooks, no MCP servers, at the lowest priority; an error is "not asked"', () => {
  const out = ['{"type":"system","subtype":"init"}', 'garbage', answerLine('low')].join('\n');
  assert.deepEqual(parseClaudeEffortAnswer(out), { effort: 'low', model: 'claude-opus-5' });
  assert.deepEqual(parseClaudeEffortAnswer(answerLine(null, 'claude-haiku-4-5')), { effort: null, model: 'claude-haiku-4-5' });
  assert.equal(parseClaudeEffortAnswer(''), undefined);
  assert.equal(parseClaudeEffortAnswer(JSON.stringify({ type: 'control_response', response: { subtype: 'error', request_id: 'orchestraos-effort-probe', error: 'x' } })), undefined);
  assert.equal(parseClaudeEffortAnswer(answerLine('low').replace('orchestraos-effort-probe', 'other')), undefined, 'another request\'s answer');
  const args = claudeEffortArgs('claude-opus-5-5[1m]');
  assert.deepEqual(args.slice(args.indexOf('--model'), args.indexOf('--model') + 2), ['--model', 'claude-opus-5-5[1m]']);
  assert.ok(args.includes('--no-session-persistence') && args.includes('-p'), 'print mode, no session kept');
  assert.ok(args.includes('--strict-mcp-config') && !args.includes('--mcp-config'), 'no MCP server of the user\'s starts');
  assert.match(args[args.indexOf('--settings') + 1], /"disableAllHooks":true/, 'no hook runs for a question');
  const served = claudeEffortArgs('x', { served: true });
  assert.ok(served.includes('--strict-mcp-config'));
  assert.match(served[served.indexOf('--settings') + 1], /"disableAllHooks":true,"maxEffortLevel":"xhigh"/);
  assert.deepEqual(CLAUDE_SERVED_ENV, { CLAUDE_CODE_EFFORT_LEVEL: 'unset' });
  assert.match(CLAUDE_EFFORT_INPUT, /"subtype":"get_settings"/);
  assert.doesNotMatch(CLAUDE_EFFORT_INPUT + args.join(' ') + served.join(' '), /update_settings|apply_flag_settings|\/effort|--effort/, 'it only reads');
  assert.deepEqual(lowPriority('claude', ['-p'], { taskset: true, cpus: 8 }), { bin: 'nice', args: ['-n', '19', 'taskset', '-c', '6,7', 'claude', '-p'] });
  assert.deepEqual(lowPriority('claude', ['-p'], { taskset: true, cpus: 4 }), { bin: 'nice', args: ['-n', '19', 'claude', '-p'] }, 'no CPUs 6,7: nice only');
  assert.deepEqual(lowPriority('claude', ['-p'], { taskset: false, cpus: 8 }), { bin: 'nice', args: ['-n', '19', 'claude', '-p'] });
  const real = defaultEffortRuntimes({ PATH: '', HOME: '/nonexistent' }).claude.ask!.command('claude-opus-5', true);
  assert.equal(real.bin, 'nice');
  assert.deepEqual(real.args.slice(0, 3), ['-n', '19', 'claude'], 'the production command is niced');
  assert.deepEqual(real.env, CLAUDE_SERVED_ENV);
});

/** A fake host: settings that can change, a stamp that moves on every write, a switch flag, and a fake CLI. */
function fakeHost(start: EffortSettings, answers: Record<string, string | null>, served: Record<string, string> = {}) {
  const host = { settings: start, writes: 0, switching: false, identity: 'claude-2.1.284|default', calls: [] as string[] };
  let running = 0; let most = 0;
  host.calls = [];
  const write = (s: EffortSettings) => { host.settings = s; host.writes += 1; };
  let during: (() => void) | null = null;
  const run: CliRunner = async (_bin, args, _input, _t, env) => {
    const model = args[args.indexOf('--model') + 1];
    const isServed = env?.CLAUDE_CODE_EFFORT_LEVEL === 'unset';
    host.calls.push(`${model}${isServed ? ':served' : ''}`);
    running += 1; most = Math.max(most, running);
    await new Promise((r) => setTimeout(r, 1));
    // What the CLI reads: settings.json as it is WHILE it runs.
    const level = isServed ? served[model] : (host.settings.byModel[model] ?? answers[model]);
    if (during) { const d = during; during = null; d(); }
    running -= 1;
    if (!isServed && !(model in answers)) throw new Error('boom');
    return answerLine(level ?? null, model);
  };
  const runtime: EffortRuntime = {
    words: WORDS, userSettingAlwaysApplies: false, readSettings: () => host.settings,
    ask: {
      command: (m, s) => ({ bin: 'claude', args: claudeEffortArgs(m, { served: s }), ...(s ? { env: CLAUDE_SERVED_ENV } : {}) }),
      input: CLAUDE_EFFORT_INPUT, parse: parseClaudeEffortAnswer,
      stamp: () => String(host.writes), identity: () => host.identity, switching: async () => host.switching,
    },
  };
  return { host, write, run, runtime, most: () => most, onNextRun: (f: () => void) => { during = f; } };
}

test('the cache: a GET never waits; one model at a time; the served default only where it decides the source', async () => {
  const f = fakeHost({ user: 'medium', byModel: { 'claude-opus-5': 'low' } },
    { opus: 'medium', 'claude-opus-5': 'low', 'claude-fable-5-1': 'high', haiku: null }, { opus: 'medium', 'claude-fable-5-1': 'high' });
  let t = 1000;
  const e = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, now: () => t, env: {} });
  const models = [{ id: 'opus' }, { id: 'claude-opus-5' }, { id: 'claude-fable-5-1' }, { id: 'haiku' }, { id: 'claude-gone' }];
  const first = e.get('claude', models)!;
  assert.deepEqual(first.opus, UNKNOWN_EFFORT, 'before the CLI answers: the user-wide setting is not claimed');
  assert.equal(first['claude-opus-5'].level, 'low', 'a per-model setting is known at once');
  e.get('claude', models);                                  // a second GET while the first asking runs
  await e.settle();
  assert.deepEqual(f.host.calls, ['opus', 'opus:served', 'claude-opus-5', 'claude-fable-5-1', 'claude-fable-5-1:served', 'haiku', 'claude-gone'],
    'a served question only where no per-model setting decides it');
  assert.equal(f.most(), 1, 'one CLI at a time');
  const next = e.get('claude', models)!;
  assert.deepEqual(next.opus, { level: 'medium', source: 'served', from: 'served, same as user' });
  assert.deepEqual(next['claude-fable-5-1'], { level: 'high', source: 'served', from: 'served, not user' });
  assert.deepEqual(next['claude-opus-5'], { level: 'low', source: 'model_setting', from: 'model words' });
  assert.deepEqual(next.haiku, UNKNOWN_EFFORT, 'the CLI sends no level for it');
  assert.deepEqual(next['claude-gone'], UNKNOWN_EFFORT, 'its question failed: settings alone, nothing for it');
  await e.settle();
  assert.equal(f.host.calls.length, 7, 'fresh: not asked again (a failed model is not asked again until the TTL)');
  assert.equal(e.get('grok', models), null, 'a runtime without effort: nothing');
  t += 61 * 60 * 1000;
  e.get('claude', models);
  await e.settle();
  assert.equal(f.host.calls.length, 14, 'past the TTL: asked again');
});

test('the cache is per key: a setting changed and put back is served from its own entry, not asked twice', async () => {
  const before: EffortSettings = { user: 'medium', byModel: {} };
  const f = fakeHost(before, { opus: 'medium' }, { opus: 'medium' });
  const e = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, env: {} });
  e.get('claude', [{ id: 'opus' }]); await e.settle();
  assert.equal(f.host.calls.length, 2);
  f.write({ user: 'high', byModel: {} });                    // someone set effortLevel high
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'answers read under other settings are not served');
  await e.settle();
  assert.equal(f.host.calls.length, 4, 'asked once for the new settings');
  f.write(before);                                           // and back
  assert.equal(e.get('claude', [{ id: 'opus' }])!.opus.level, 'medium', 'its own entry, at once');
  await e.settle();
  assert.equal(f.host.calls.length, 4, 'no second sweep for a key that came back');
});

test('race: a host /effort switch while the CLI is asked is never cached (agent_effort.py saves for 8-18 s, then puts back)', async () => {
  // The reviewer's zz_race case: the GET starts the asking under "medium"; the CLI reads settings.json inside the
  // switch's window (xhigh saved into modelSettings) and the switch is put back before the CLI's answer arrives.
  const base: EffortSettings = { user: 'medium', byModel: {} };
  const f = fakeHost(base, { 'claude-opus-5-5': 'medium' }, { 'claude-opus-5-5': 'medium' });
  let first = true;
  const run: CliRunner = async (b, a, i, t, env) => {
    if (!first || env) return f.run(b, a, i, t, env);
    first = false;
    f.write({ user: 'medium', byModel: { 'claude-opus-5-5': 'xhigh' } });   // /effort xhigh saved
    const out = await f.run(b, a, i, t, env);                                 // the CLI reads it: xhigh
    f.write(base);                                                            // put back before the answer is in
    return out;
  };
  const e2 = createEffortDefaults({ runtimes: { claude: f.runtime }, run, env: {} });
  e2.get('claude', [{ id: 'claude-opus-5-5' }]);
  await e2.settle();
  const d = e2.get('claude', [{ id: 'claude-opus-5-5' }])!['claude-opus-5-5'];
  assert.notEqual(d.level, 'xhigh', 'the transient level is never kept');
  await e2.settle();
  const after = e2.get('claude', [{ id: 'claude-opus-5-5' }])!['claude-opus-5-5'];
  assert.deepEqual(after, { level: 'medium', source: 'served', from: 'served, same as user' }, 'asked again after the put-back: the real level');
});

test('race: no question starts while a switch is on (journal or lock); one that began before it is dropped', async () => {
  const f = fakeHost({ user: 'high', byModel: {} }, { opus: 'medium' }, { opus: 'medium' });
  f.host.switching = true;
  const e = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, env: {} });
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'switching: the settings-derived level, here not known');
  await e.settle();
  assert.equal(f.host.calls.length, 0, 'no CLI while a switch is on');
  f.host.switching = false;
  f.onNextRun(() => { f.host.switching = true; });          // a switch begins while the CLI runs
  e.get('claude', [{ id: 'opus' }]); await e.settle();
  assert.equal(f.host.calls.length, 1);
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'dropped, not cached');
  await e.settle();
  f.host.switching = false;
  e.get('claude', [{ id: 'opus' }]); await e.settle();
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, { level: 'medium', source: 'served', from: 'served, not user' },
    'asked again once the switch is over; Opus 5.5 does not take your effortLevel high');
  // A write back to the very same content during a run (the put-back alone) also drops the answer: the stamp moved.
  const g = fakeHost({ user: 'high', byModel: {} }, { opus: 'medium' }, { opus: 'medium' });
  const e3 = createEffortDefaults({ runtimes: { claude: g.runtime }, run: g.run, env: {} });
  g.onNextRun(() => g.write({ user: 'high', byModel: {} }));
  e3.get('claude', [{ id: 'opus' }]); await e3.settle();
  assert.deepEqual(e3.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'same content, rewritten: dropped');
});

test('the key carries the CLI and the account: an upgrade or an account swap is asked again, never served the old default', async () => {
  const f = fakeHost({ user: null, byModel: {} }, { opus: 'medium' });
  const e = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, env: {} });
  e.get('claude', [{ id: 'opus' }]); await e.settle();
  assert.equal(e.get('claude', [{ id: 'opus' }])!.opus.level, 'medium');
  f.host.identity = 'claude-2.1.300|default';
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'a new CLI: not the old answer');
  await e.settle();
  f.host.identity = 'claude-2.1.300|work';
  assert.deepEqual(e.get('claude', [{ id: 'opus' }])!.opus, UNKNOWN_EFFORT, 'another account: not the old answer');
  await e.settle();
  assert.equal(f.host.calls.length, 3);
  const dir = testTmpDir('effort-acct-');
  try {
    const a = claudeAccount({}, dir);
    const reg = (active: string) => JSON.stringify({ enabled: true, active, profiles: [{ id: 'default', config_dir: '/a' }, { id: 'work', config_dir: '/b' }] });
    mkdirSync(join(dir, 'state'), { recursive: true });
    writeFileSync(join(dir, 'state', 'claude_profiles.json'), reg('default'));
    const b = claudeAccount({}, dir);
    writeFileSync(join(dir, 'state', 'claude_profiles.json'), reg('work'));
    const c = claudeAccount({}, dir);
    assert.notEqual(a, b); assert.notEqual(b, c);
    assert.notEqual(claudeAccount({ CLAUDE_CONFIG_DIR: '/x' }, dir), c, 'CLAUDE_CONFIG_DIR counts');
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('the cache: kept on disk across a restart, per key, and not older than a day', async () => {
  const f = fakeHost({ user: null, byModel: {} }, { opus: 'medium' });
  let disk: unknown = null;
  const io: EffortCacheIO = { read: () => disk as never, write: (v) => { disk = JSON.parse(JSON.stringify(v)); } };
  let t = 5000;
  const a = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, now: () => t, io, env: {} });
  a.get('claude', [{ id: 'opus' }]);
  await a.settle();
  assert.ok(disk, 'written');
  const b = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, now: () => t, io, env: {} });
  assert.equal(b.get('claude', [{ id: 'opus' }])!.opus.level, 'medium', 'seeded: known at once after a restart');
  t += 25 * 60 * 60 * 1000;
  const c = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, now: () => t, io, env: {} });
  assert.equal(c.get('claude', [{ id: 'opus' }])!.opus.level, null, 'a day-old file is not trusted');
  const broken = createEffortDefaults({ runtimes: { claude: f.runtime }, run: f.run, now: () => t,
    io: { read: () => { throw new Error('corrupt'); }, write: () => {} }, env: {} });
  assert.equal(broken.get('claude', [{ id: 'opus' }])!.opus.level, null, 'a corrupt file is no seed, not a failure');
});

test('Codex: no CLI is asked; config.toml, then the model\'s own default from its catalog', async () => {
  let asked = 0;
  const e = createEffortDefaults({
    runtimes: { codex: { words: WORDS, userSettingAlwaysApplies: true, readSettings: () => ({ user: null, byModel: {} }) } },
    run: async () => { asked += 1; return ''; }, env: {},
  });
  const d = e.get('codex', [{ id: 'gpt-6-astra', served: 'low' }, { id: 'gpt-5.6-terra', served: 'medium' }, { id: 'gpt-x' }])!;
  assert.deepEqual(d['gpt-6-astra'], { level: 'low', source: 'served', from: 'served words' });
  assert.equal(d['gpt-5.6-terra'].level, 'medium');
  assert.deepEqual(d['gpt-x'], UNKNOWN_EFFORT);
  const withSetting = createEffortDefaults({
    runtimes: { codex: { words: WORDS, userSettingAlwaysApplies: true, readSettings: () => ({ user: 'low', byModel: {} }) } }, env: {},
  }).get('codex', [{ id: 'gpt-5.6-terra', served: 'medium' }])!;
  assert.deepEqual(withSetting['gpt-5.6-terra'], { level: 'low', source: 'user_setting', from: 'user words' });
  await e.settle();
  assert.equal(asked, 0);
});

// ---- real processes (sh, sleep, flock only; no CLI of a provider) ----

const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };

test('the runner: a stuck question settles at its deadline and its whole process group is killed', async () => {
  const dir = testTmpDir('effort-run-');
  try {
    const pidFile = join(dir, 'pid');
    // A child that keeps stdout open (so the pipe never closes) and a grandchild in the same group.
    const t0 = Date.now();
    await assert.rejects(defaultCliRunner('sh', ['-c', `sleep 30 & echo $! > ${pidFile}; sleep 30`], '', 400), /deadline/);
    assert.ok(Date.now() - t0 < 3000, 'settled at the deadline, not when the process ends');
    const grandchild = Number(readFileSync(pidFile, 'utf8'));
    await new Promise((r) => setTimeout(r, 100));
    assert.equal(alive(grandchild), false, 'the grandchild went with the group');
    assert.equal(await defaultCliRunner('sh', ['-c', 'cat; echo " $X"'], 'in', 3000, { X: 'env' }), 'in env\n', 'stdin and env reach it');
    await assert.rejects(defaultCliRunner('/nonexistent-cli', [], '', 1000), 'a CLI that is not there rejects, never hangs');
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('switching: the journal, or the host model-switch lock held; a free or absent lock is not (and is never created)', async () => {
  const dir = testTmpDir('effort-sw-');
  try {
    const settings = join(dir, 'settings.json');
    assert.equal(await claudeSwitching(settings, defaultCliRunner), false, 'nothing there');
    assert.equal(existsSync(join(dir, '.orchestra-model-switch.lock')), false, 'the lock file is not created');
    writeFileSync(join(dir, '.orchestra-model-switch.lock'), '');
    assert.equal(await claudeSwitching(settings, defaultCliRunner), false, 'present and free');
    const holder = spawn('flock', [join(dir, '.orchestra-model-switch.lock'), 'sleep', '5'], { stdio: 'ignore' });
    await new Promise((r) => setTimeout(r, 300));
    try {
      assert.equal(await claudeSwitching(settings, defaultCliRunner), true, 'held by a switch');
    } finally { holder.kill('SIGKILL'); }
    await new Promise((r) => setTimeout(r, 200));
    writeFileSync(join(dir, '.orchestra-effort-switch.pending.json'), '{"keys":{}}');
    assert.equal(await claudeSwitching(settings, defaultCliRunner), true, 'a pending journal');
  } finally { rmSync(dir, { recursive: true, force: true }); }
});
