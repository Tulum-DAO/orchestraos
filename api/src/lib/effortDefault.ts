/**
 * effortDefault.ts — the effort a CLI really runs when OrchestraOS passes none, per runtime AND model, and where that
 * level comes from. The model picker names it ("High") instead of a vague "CLI default" (the operator, 2026-11-20: "it should
 * never say 'CLI default' for effort, just what the CLI default is").
 *
 * Unset stays unset: nothing here passes a level to any CLI. This only READS what the CLI would do.
 *
 * The order, for one model:
 *   1. your setting for this model   (Claude: ~/.claude/settings.json modelSettings[<model>].effortLevel)
 *   2. your setting                  (Claude: its top-level effortLevel; Codex: ~/.codex/config.toml
 *                                     model_reasoning_effort, or its active profile's)
 *   3. the provider's own default for this model (Codex: model/list `defaultReasoningEffort`; Claude: what its CLI
 *                                     resolves from the served model catalog)
 *   4. not known: the picker says just "Default", never a guessed level.
 *
 * Claude's CLI does not apply its top-level effortLevel to every model: it is a "legacy" user-wide value the CLI skips
 * for newer and launch-pinned models (claude-opus-5-5 and claude-sonnet-5-5 among them, measured), and its served
 * per-model default is not in the initialize model list. So for Claude the CLI itself is asked, one model at a time:
 * `claude -p ... --model <id>` with a get_settings control request, whose `applied.effort` is "what will actually be
 * sent to the API" (its own schema's words). Its answer IS the level. Where it came from is read off the CLI's own
 * resolution, not off an equal value: a per-model setting always wins; otherwise a second question with the settings
 * taken out (CLAUDE_CODE_EFFORT_LEVEL=unset) gives the served default, and the top-level setting is the source only
 * when the CLI ran something other than that. Until the CLI has answered for the current settings, only a per-model
 * setting is claimed. Codex applies model_reasoning_effort to every model, so no CLI is asked.
 *
 * Asking is guarded against agent_effort.py's temporary /effort save (it rewrites settings.json host-wide for 8-18 s
 * and puts it back): no question starts while its journal (.orchestra-effort-switch.pending.json) exists or the host
 * model-switch lock is held, and an answer is dropped when settings.json changed (content or mtime) or a switch began
 * while the CLI ran. Each question runs under nice 19 (taskset 6,7 where the host has those CPUs), with no hooks and
 * no MCP servers, in its own process group, killed as a group at a hard deadline.
 *
 * The answers are cached (TTL 1 h) per key: the effort settings, the CLAUDE_CODE_EFFORT_LEVEL env, the installed CLI
 * (its resolved binary, so an upgrade is a new key) and the active account. A key that comes back (an /effort switch
 * put back) is served from its own entry: one switch does not cost a full re-ask. A GET never waits on a CLI.
 */
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, realpathSync, renameSync, statSync, writeFileSync } from 'node:fs';
import { cpus, homedir } from 'node:os';
import { delimiter, dirname, join } from 'node:path';
import { dataDir } from './config.js';

export type EffortSource = 'model_setting' | 'user_setting' | 'served' | 'cli' | 'unknown';

/** Served per model as `default_effort` by GET /api/runtimes/available. level null: not known. */
export interface DefaultEffort {
  level: string | null;
  source: EffortSource;
  /** Where it comes from, in words a tooltip can say ("Anthropic's default for this model"). */
  from: string;
}

/** A level as a CLI or a settings file spells it, lower-cased; anything else is no level. */
export function levelWord(v: unknown): string | null {
  if (typeof v !== 'string') return null;
  const w = v.trim().toLowerCase();
  return /^[a-z]{2,16}$/.test(w) ? w : null;
}

export interface EffortWords {
  modelSetting: string;
  userSetting: string;
  served: string;
  /** Served, while the top-level setting names another level the CLI does not apply to this model. */
  servedNotUser: string;
  /** Served, and the top-level setting names the same level. */
  servedSameAsUser: string;
  /** The CLI's level, from something the settings read here do not explain. */
  cli: string;
}

export interface EffortInputs {
  /** The setting for this one model, when there is one. */
  modelSetting?: string | null;
  /** The user-wide setting, when there is one. */
  userSetting?: string | null;
  /** Whether the runtime applies the user-wide setting to every model (Codex). Claude's does not. */
  userSettingAlwaysApplies: boolean;
  /** What the CLI reports it runs for this model when no level is passed: undefined = not asked (or not for the
   *  current settings), null = asked and it reports none. */
  cli?: string | null;
  /** What the CLI runs for this model with the settings taken out (its served default): undefined = not asked. */
  cliServed?: string | null;
  /** The provider's own default for this model, from its catalog (Codex model/list `defaultReasoningEffort`). */
  served?: string | null;
  words: EffortWords;
}

export const UNKNOWN_EFFORT: DefaultEffort = { level: null, source: 'unknown', from: 'not known' };

/** The level an unset agent runs, and from where (the order in the header). Never a guess: no evidence, unknown. */
export function resolveDefaultEffort(i: EffortInputs): DefaultEffort {
  const model = levelWord(i.modelSetting);
  const user = levelWord(i.userSetting);
  const w = i.words;
  if (i.cli !== undefined) {
    // The CLI answered: its level is the truth. The source is the step of the CLI's resolution that decided it.
    const cli = levelWord(i.cli);
    if (!cli) return UNKNOWN_EFFORT;
    if (model) return cli === model ? { level: cli, source: 'model_setting', from: w.modelSetting } : { level: cli, source: 'cli', from: w.cli };
    const served = i.cliServed === undefined ? undefined : levelWord(i.cliServed);
    if (!user) {
      // No setting at all: the served default, unless the second answer says the CLI ran something else.
      return served !== undefined && served !== cli ? { level: cli, source: 'cli', from: w.cli } : { level: cli, source: 'served', from: w.served };
    }
    if (!served) return { level: cli, source: 'cli', from: w.cli };   // which step decided cannot be told
    if (cli !== served) return cli === user ? { level: cli, source: 'user_setting', from: w.userSetting } : { level: cli, source: 'cli', from: w.cli };
    return { level: cli, source: 'served', from: user === served ? w.servedSameAsUser : w.servedNotUser };
  }
  if (model) return { level: model, source: 'model_setting', from: w.modelSetting };
  if (user && i.userSettingAlwaysApplies) return { level: user, source: 'user_setting', from: w.userSetting };
  const served = levelWord(i.served);
  if (served) return { level: served, source: 'served', from: w.served };
  return UNKNOWN_EFFORT;
}

// ---- the settings each runtime reads (read only) -------------------------------------------------------------

export interface EffortSettings {
  user: string | null;
  /** {model id as written: level} */
  byModel: Record<string, string>;
}

const NO_SETTINGS: EffortSettings = { user: null, byModel: {} };

export function claudeSettingsPath(env: NodeJS.ProcessEnv = process.env): string {
  return join(env.CLAUDE_CONFIG_DIR || join(homedir(), '.claude'), 'settings.json');
}

export function codexConfigPath(env: NodeJS.ProcessEnv = process.env): string {
  return join(env.CODEX_HOME || join(homedir(), '.codex'), 'config.toml');
}

/** ~/.claude/settings.json's effort keys: top-level effortLevel and modelSettings.<model>.effortLevel. */
export function parseClaudeSettings(text: string): EffortSettings {
  try {
    const d = JSON.parse(text) as { effortLevel?: unknown; modelSettings?: Record<string, { effortLevel?: unknown } | null> };
    const byModel: Record<string, string> = {};
    for (const [k, v] of Object.entries(d?.modelSettings && typeof d.modelSettings === 'object' ? d.modelSettings : {})) {
      const l = levelWord(v?.effortLevel);
      if (l) byModel[k] = l;
    }
    return { user: levelWord(d?.effortLevel), byModel };
  } catch { return NO_SETTINGS; }
}

/** ~/.codex/config.toml's model_reasoning_effort: the active profile's (`profile = "x"`, [profiles.x]) when it sets
 *  one, else the top-level one. Only these flat `key = "value"` lines are read; no TOML library is needed. */
export function parseCodexConfig(text: string): EffortSettings {
  let table = '';
  let profile: string | null = null;
  const values: Record<string, string> = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.replace(/\s+#.*$/, '').trim();
    if (!line || line.startsWith('#')) continue;
    const t = line.match(/^\[\s*([^\]]+?)\s*\]$/);
    if (t) { table = t[1].replace(/["']/g, ''); continue; }
    const kv = line.match(/^([A-Za-z0-9_.-]+)\s*=\s*["']([^"']*)["']$/);
    if (!kv) continue;
    if (!table && kv[1] === 'profile') profile = kv[2];
    if (kv[1] === 'model_reasoning_effort') values[table] = kv[2];
  }
  const fromProfile = profile !== null ? levelWord(values[`profiles.${profile}`]) : null;
  return { user: fromProfile ?? levelWord(values['']), byModel: {} };
}

/** The setting for one model: its own key, else the key the CLI files it under (no [1m], the resolved id). */
export function modelSettingFor(byModel: Record<string, string>, ...ids: (string | null | undefined)[]): string | null {
  const keys = Object.keys(byModel);
  for (const id of ids) {
    if (!id) continue;
    for (const c of [id, id.replace(/\[1m\]$/i, '')]) {
      const k = keys.find((x) => x.toLowerCase() === c.toLowerCase());
      if (k) return byModel[k];
    }
  }
  return null;
}

// ---- running a CLI ------------------------------------------------------------------------------------------

/** Runs a CLI with `input` on stdin and extra env; resolves its stdout, or rejects. Never inherits a terminal. */
export type CliRunner = (bin: string, args: string[], input: string, timeoutMs: number, env?: Record<string, string>) => Promise<string>;

/** Its own process group (detached), so a kill at the deadline takes every child with it; a hard deadline settles
 *  the promise even when the process never closes its pipes. The group is killed only at the deadline (or on a
 *  spawn error), never after a normal close: by then its id may belong to someone else. */
export const defaultCliRunner: CliRunner = (bin, args, input, timeoutMs, env) => {
  let child: ReturnType<typeof spawn> | null = null;
  let timer: NodeJS.Timeout | null = null;
  let closed = false;
  const killGroup = () => {
    if (closed || !child?.pid) return;
    try { process.kill(-child.pid, 'SIGKILL'); } catch { try { child.kill('SIGKILL'); } catch { /* gone */ } }
  };
  const run = new Promise<string>((resolve, reject) => {
    let out = '';
    child = spawn(bin, args, { detached: true, stdio: ['pipe', 'pipe', 'ignore'], env: { ...process.env, ...(env ?? {}) }, windowsHide: true });
    child.stdout?.setEncoding('utf-8');
    child.stdout?.on('data', (d: string) => { if (out.length < 8 * 1024 * 1024) out += d; });
    child.on('error', (e) => { killGroup(); reject(e); });
    child.on('close', (code) => { closed = true; if (out || code === 0) resolve(out); else reject(new Error(`exit ${code}`)); });
    child.stdin?.on('error', () => { /* the CLI closed stdin early: its stdout still answers */ });
    child.stdin?.end(input);
  });
  run.catch(() => { /* settled by the race below; a late rejection after the deadline is not an unhandled one */ });
  const deadline = new Promise<string>((_, reject) => {
    timer = setTimeout(() => { killGroup(); reject(new Error(`deadline ${timeoutMs} ms`)); }, timeoutMs);
  });
  return Promise.race([run, deadline]).finally(() => { if (timer) clearTimeout(timer); });
};

/** A program on PATH, resolved to its real file, or null. */
export function whichReal(name: string, env: NodeJS.ProcessEnv = process.env): string | null {
  for (const d of (env.PATH || '').split(delimiter)) {
    if (!d) continue;
    const p = join(d, name);
    try { if (statSync(p).isFile()) return realpathSync(p); } catch { /* next */ }
  }
  return null;
}

/** The command for one question, at the lowest priority: nice 19, and taskset 6,7 where the host has CPUs 6 and 7. */
export function lowPriority(bin: string, args: string[], has: { taskset: boolean; cpus: number }): { bin: string; args: string[] } {
  return { bin: 'nice', args: ['-n', '19', ...(has.taskset && has.cpus >= 8 ? ['taskset', '-c', '6,7'] : []), bin, ...args] };
}

// ---- asking the Claude CLI -----------------------------------------------------------------------------------

const PROBE_ID = 'orchestraos-effort-probe';

/** One model's question: get_settings only. No turn is taken and nothing is written: no session is kept, no hook
 *  runs, no MCP server starts (--strict-mcp-config with none given). */
export function claudeEffortArgs(model: string, opts: { served?: boolean } = {}): string[] {
  const settings = opts.served ? '{"disableAllHooks":true,"maxEffortLevel":"xhigh"}' : '{"disableAllHooks":true}';
  return ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--no-session-persistence',
    '--strict-mcp-config', '--model', model, '--settings', settings];
}
/** The served default: CLAUDE_CODE_EFFORT_LEVEL=unset makes the CLI skip every settings level and resolve the model's
 *  own default; it answers that only while some level cap is set, hence maxEffortLevel xhigh (a default above xhigh
 *  would read as xhigh: used for the source only, never as the level). */
export const CLAUDE_SERVED_ENV: Record<string, string> = { CLAUDE_CODE_EFFORT_LEVEL: 'unset' };
export const CLAUDE_EFFORT_INPUT = `${JSON.stringify({ type: 'control_request', request_id: PROBE_ID, request: { subtype: 'get_settings' } })}\n`;

/** get_settings' answer: `applied.effort` (null: the CLI sends no level for this model), or undefined when the
 *  answer is missing or an error: that is "not asked", never "none". */
export function parseClaudeEffortAnswer(stdout: string): { effort: string | null; model: string | null } | undefined {
  for (const line of stdout.split('\n')) {
    const t = line.trim();
    if (!t.startsWith('{')) continue;
    let o: { type?: string; response?: { request_id?: string; subtype?: string; response?: { applied?: { effort?: unknown; model?: unknown } } } };
    try { o = JSON.parse(t); } catch { continue; }
    if (o.type !== 'control_response' || o.response?.request_id !== PROBE_ID) continue;
    if (o.response.subtype !== 'success') return undefined;
    const applied = o.response.response?.applied;
    if (!applied || !('effort' in applied)) return undefined;
    return { effort: levelWord(applied.effort), model: typeof applied.model === 'string' ? applied.model : null };
  }
  return undefined;
}

/** agent_effort.py's host switch: its journal exists, or its lock (agent_model.py host_model_lock) is held. The lock
 *  is tested with a SHARED non-blocking flock on a read-only fd (never created here); anything but a clean "free" is
 *  "switching": a question then waits for the next GET. */
export function claudeSwitching(settingsPath: string, run: CliRunner): Promise<boolean> {
  const dir = dirname(settingsPath);
  if (existsSync(join(dir, '.orchestra-effort-switch.pending.json'))) return Promise.resolve(true);
  const lock = join(dir, '.orchestra-model-switch.lock');
  if (!existsSync(lock)) return Promise.resolve(false);
  return run('sh', ['-c', 'exec 9<"$1" || exit 3; flock -n -s -E 75 9 && echo free', 'sh', lock], '', 3000)
    .then((out) => out.trim() !== 'free', () => true);
}

// ---- the runtimes ------------------------------------------------------------------------------------------

export interface EffortAsk {
  /** The command for one model's question; `served`: with the settings taken out. */
  command: (model: string, served: boolean) => { bin: string; args: string[]; env?: Record<string, string> };
  input: string;
  parse: typeof parseClaudeEffortAnswer;
  /** Changes whenever the settings file is written, even back to the same content (mtime, size, inode). */
  stamp: () => string;
  /** The installed CLI and the active account: part of the cache key. */
  identity: () => string;
  /** A host /effort switch is in progress: no question starts and an answer read during one is dropped. */
  switching: (run: CliRunner) => Promise<boolean>;
}

export interface EffortRuntime {
  words: EffortWords;
  userSettingAlwaysApplies: boolean;
  readSettings: () => EffortSettings;
  /** Ask the CLI for each model (Claude). */
  ask?: EffortAsk;
}

const readText = (p: string): string | null => { try { return existsSync(p) ? readFileSync(p, 'utf-8') : null; } catch { return null; } };
const fileStamp = (p: string): string => { try { const s = statSync(p); return `${s.mtimeMs}:${s.size}:${s.ino}`; } catch { return 'absent'; } };

/** The active Claude account: CLAUDE_CONFIG_DIR, and the account registry's active profile (<data>/state/
 *  claude_profiles.json, scripts/profile_switcher.py), so an account swap is a new key. */
export function claudeAccount(env: NodeJS.ProcessEnv = process.env, dir?: string): string {
  let reg = 'none';
  try {
    const d = JSON.parse(readFileSync(join(dir ?? dataDir(), 'state', 'claude_profiles.json'), 'utf-8')) as
      { enabled?: unknown; active?: unknown; profiles?: { id?: unknown; config_dir?: unknown }[] };
    const active = (d.profiles ?? []).find((p) => p?.id === d.active);
    reg = JSON.stringify([d.enabled === true, d.active ?? null, active?.config_dir ?? null]);
  } catch { /* no registry: one account */ }
  return `${env.CLAUDE_CONFIG_DIR ?? ''}|${reg}`;
}

export function defaultEffortRuntimes(env: NodeJS.ProcessEnv = process.env): Record<string, EffortRuntime> {
  const has = { taskset: !!whichReal('taskset', env), cpus: cpus().length };
  const settingsPath = () => claudeSettingsPath(env);
  return {
    claude: {
      words: {
        modelSetting: 'your setting for this model (~/.claude/settings.json)',
        userSetting: 'your setting (effortLevel in ~/.claude/settings.json)',
        served: "Anthropic's default for this model",
        servedNotUser: "Anthropic's default for this model (your effortLevel in ~/.claude/settings.json does not apply to it)",
        servedSameAsUser: "Anthropic's default for this model (your effortLevel is the same)",
        cli: 'what the CLI resolves for this model',
      },
      userSettingAlwaysApplies: false,
      readSettings: () => { const t = readText(settingsPath()); return t === null ? NO_SETTINGS : parseClaudeSettings(t); },
      ask: {
        command: (model, served) => ({ ...lowPriority('claude', claudeEffortArgs(model, { served }), has), ...(served ? { env: CLAUDE_SERVED_ENV } : {}) }),
        input: CLAUDE_EFFORT_INPUT,
        parse: parseClaudeEffortAnswer,
        stamp: () => fileStamp(settingsPath()),
        identity: () => { const bin = whichReal('claude', env); return `${bin ?? 'none'}@${bin ? fileStamp(bin) : ''}|${claudeAccount(env)}`; },
        switching: (run) => claudeSwitching(settingsPath(), run),
      },
    },
    codex: {
      words: {
        modelSetting: 'your setting for this model (~/.codex/config.toml)',
        userSetting: 'your setting (model_reasoning_effort in ~/.codex/config.toml)',
        served: "OpenAI's default for this model",
        servedNotUser: "OpenAI's default for this model",
        servedSameAsUser: "OpenAI's default for this model",
        cli: 'what the CLI resolves for this model',
      },
      userSettingAlwaysApplies: true,
      readSettings: () => { const t = readText(codexConfigPath(env)); return t === null ? NO_SETTINGS : parseCodexConfig(t); },
    },
  };
}

// ---- the cache of CLI answers ------------------------------------------------------------------------------

export const EFFORT_TTL_MS = 60 * 60 * 1000;
export const EFFORT_DISK_MAX_AGE_MS = 24 * 60 * 60 * 1000;
/** Keys kept per runtime: a switch and its put-back are two; a few more cover a day of agents' /effort switches. */
export const EFFORT_KEYS_KEPT = 8;
const ASK_TIMEOUT_MS = 30_000;

/** {model id: the CLI's answer}: the level (null: none), the model id it resolved to, and its served default when
 *  that was asked (undefined: not asked). */
type Answer = { effort: string | null; model: string | null; served?: string | null };
interface Answers { at: number; asked: string[]; answers: Record<string, Answer> }
type Held = Record<string, Record<string, Answers>>;   // runtime -> key -> answers

export interface EffortCacheIO { read: () => Held | null; write: (v: Held) => void }

export function defaultEffortCacheIO(path: string): EffortCacheIO {
  return {
    read: () => { const t = readText(path); return t === null ? null : JSON.parse(t) as Held; },
    write: (v) => {
      mkdirSync(dirname(path), { recursive: true });
      const tmp = `${path}.${process.pid}.tmp`;
      writeFileSync(tmp, `${JSON.stringify(v, null, 1)}\n`);
      renameSync(tmp, path);
    },
  };
}

export interface EffortDefaults {
  /** {model id: default effort} for these models of this runtime; null when the runtime has no effort. Never waits on
   *  a CLI: a missing or stale answer starts the asking behind the caller. */
  get: (runtime: string, models: { id: string; served?: string | null }[]) => Record<string, DefaultEffort> | null;
  /** Resolves when the asking in flight (if any) is done. For tests and a forced refresh. */
  settle: () => Promise<void>;
}

/** The settings, env, CLI and account an answer was read under: the same key, the same answers. */
function cacheKey(s: EffortSettings, env: NodeJS.ProcessEnv, identity: string): string {
  const sorted = Object.keys(s.byModel).sort().map((k) => [k, s.byModel[k]]);
  return createHash('sha1').update(JSON.stringify([s.user, sorted, env.CLAUDE_CODE_EFFORT_LEVEL ?? null, identity])).digest('hex').slice(0, 16);
}

export function createEffortDefaults(opts: {
  runtimes?: Record<string, EffortRuntime>;
  run?: CliRunner;
  now?: () => number;
  ttlMs?: number;
  io?: EffortCacheIO | null;
  env?: NodeJS.ProcessEnv;
} = {}): EffortDefaults {
  const env = opts.env ?? process.env;
  const runtimes = opts.runtimes ?? defaultEffortRuntimes(env);
  const run = opts.run ?? defaultCliRunner;
  const now = opts.now ?? Date.now;
  const ttlMs = opts.ttlMs ?? EFFORT_TTL_MS;
  const io = opts.io ?? null;
  let held: Held = {};
  try {
    const seed = io?.read();
    if (seed && typeof seed === 'object') {
      for (const [rt, keys] of Object.entries(seed)) {
        for (const [k, a] of Object.entries(keys && typeof keys === 'object' ? keys : {})) {
          if (a && typeof a.at === 'number' && Array.isArray(a.asked) && a.answers && now() - a.at < EFFORT_DISK_MAX_AGE_MS) {
            (held[rt] ??= {})[k] = a;
          }
        }
      }
    }
  } catch { held = {}; }
  const inflight = new Map<string, Promise<void>>();

  const keep = (runtime: string, key: string, a: Answers) => {
    const keys = { ...(held[runtime] ?? {}), [key]: a };
    const order = Object.keys(keys).sort((x, y) => keys[y].at - keys[x].at).slice(0, EFFORT_KEYS_KEPT);
    held = { ...held, [runtime]: Object.fromEntries(order.map((k) => [k, keys[k]])) };
    try { io?.write(held); } catch { /* cache only */ }
  };

  /** The key and stamp right now, to tell whether a question was answered under the settings it started with. */
  const current = (rt: EffortRuntime) => {
    let settings: EffortSettings;
    try { settings = rt.readSettings(); } catch { settings = NO_SETTINGS; }
    let identity = '';
    try { identity = rt.ask?.identity() ?? ''; } catch { identity = 'unknown'; }
    let stamp = '';
    try { stamp = rt.ask?.stamp() ?? ''; } catch { stamp = 'unknown'; }
    return { settings, key: cacheKey(settings, env, identity), stamp };
  };

  const ask = (runtime: string, rt: EffortRuntime, start: { settings: EffortSettings; key: string; stamp: string }, ids: string[]) => {
    if (inflight.has(runtime) || !rt.ask) return;
    const q = rt.ask;
    const p = (async () => {
      const prior = held[runtime]?.[start.key];
      const answers: Record<string, Answer> = {};
      const asked: string[] = [];
      /** One question, kept only when it started and ended with no switch and the very same settings file. */
      const one = async (id: string, served: boolean) => {
        const c = q.command(id, served);
        const out = await run(c.bin, c.args, q.input, ASK_TIMEOUT_MS, c.env).catch(() => null);
        const after = current(rt);
        if (after.key !== start.key || after.stamp !== start.stamp || await q.switching(run)) return 'moved' as const;
        return out === null ? undefined : q.parse(out);
      };
      for (const id of ids) {
        // One CLI at a time, and none while a host /effort switch is on: settings.json is not what it will be.
        if (await q.switching(run)) break;
        const now0 = current(rt);
        if (now0.key !== start.key || now0.stamp !== start.stamp) break;
        const a = await one(id, false);
        if (a === 'moved') break;                   // dropped: re-asked on a later GET, under the settings then
        asked.push(id);
        if (!a) continue;                           // failed: settings alone for it until the TTL
        const answer: Answer = { ...a };
        // The served default, only where it decides the source: no per-model setting and a top-level one.
        if (a.effort && !modelSettingFor(start.settings.byModel, id, a.model) && start.settings.user) {
          const s = await one(id, true);
          if (s === 'moved') { asked.pop(); break; }
          if (s) answer.served = s.effort;
        }
        answers[id] = answer;
      }
      if (!asked.length) return;
      // A partial sweep adds to what this key already had; a fresh one (past the TTL) replaces it.
      const base = prior && now() - prior.at < ttlMs ? prior : null;
      keep(runtime, start.key, {
        at: base ? base.at : now(),
        asked: [...new Set([...(base?.asked ?? []), ...asked])],
        answers: { ...(base?.answers ?? {}), ...answers },
      });
    })().finally(() => { inflight.delete(runtime); });
    inflight.set(runtime, p);
  };

  return {
    get: (runtime, models) => {
      const rt = runtimes[runtime];
      if (!rt) return null;
      const now0 = current(rt);
      const { settings, key } = now0;
      const mine = held[runtime]?.[key];
      const fresh = mine && now() - mine.at < ttlMs ? mine : null;
      // Answers read under another key say nothing about these settings; a stale entry still serves until re-asked.
      const answers = mine ? mine.answers : null;
      const ids = models.map((m) => m.id);
      if (rt.ask) {
        const todo = fresh ? ids.filter((id) => !fresh.asked.includes(id)) : ids;
        if (todo.length) ask(runtime, rt, now0, fresh ? todo : ids);
      }
      const out: Record<string, DefaultEffort> = {};
      for (const m of models) {
        const a = answers && Object.hasOwn(answers, m.id) ? answers[m.id] : undefined;
        out[m.id] = resolveDefaultEffort({
          modelSetting: modelSettingFor(settings.byModel, m.id, a?.model),
          userSetting: settings.user,
          userSettingAlwaysApplies: rt.userSettingAlwaysApplies,
          ...(a ? { cli: a.effort } : {}),
          ...(a && a.served !== undefined ? { cliServed: a.served } : {}),
          served: m.served ?? null,
          words: rt.words,
        });
      }
      return out;
    },
    settle: async () => { while (inflight.size) await Promise.all([...inflight.values()]); },
  };
}
