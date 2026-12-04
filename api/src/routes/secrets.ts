/**
 * POST /api/secrets/:id/submit — the in-chat secure form's one write (operator order 2026-12-03, gm msg_dfa262fb).
 *
 * Body {"fields": {"<field>": "<value>", ...}} for a card of kind 'secret_form'. The values go to
 * scripts/secret_store.py over STDIN (never argv, never env), which writes them by reference
 * (<data_dir>/secrets/<seat>/<NAME>, 0600), audits, and answers the card with "stored as <NAME>".
 *
 * A value must never reach a log, a response or an error. So this router is mounted BEFORE the app's global
 * express.json: that parser's error on a malformed body quotes part of the body ("Unexpected token 'S',
 * "SENTINEL-a"... is not valid JSON") and Express's default handler prints it to api.log. Here the body is read
 * raw (64 KB cap), parsed in a try, and every failure becomes a fixed code. The one log line names the card, the
 * field names (only when they are well formed) and byte counts.
 *
 * Only the operator (the unscoped install admin) may submit: an agent token, a client-scoped user or no identity
 * is refused before the body is read.
 */
import express, { Router, type NextFunction, type Request, type Response } from 'express';
import { spawn } from 'child_process';
import { join } from 'path';
import { CODE_ROOT } from '../lib/codeRoot.js';
import { principal as defaultPrincipal, installRole as defaultInstallRole, type Principal } from '../lib/principal.js';
import { isUnscopedAdmin } from '../lib/approval-scope.js';

const SCRIPTS = process.env.ORCHESTRA_SCRIPTS_DIR || join(CODE_ROOT, 'scripts');
const FIELD_RE = /^[a-z][a-z0-9_]{0,31}$/;
const ID_RE = /^apr_[A-Za-z0-9_]{1,64}$/;
const MAX_FIELDS = 4;
const STATUSES = new Set([200, 400, 403, 404, 409, 410, 500]);

export interface StoreResult { status: number; body: Record<string, unknown> }

export interface SecretsDeps {
  principal: (req: Request) => Principal | null;
  installRole: (req: Request) => string;
  /** Run the store with `input` on stdin; resolves to its verdict. Never sees the value in argv. */
  runStore: (cardId: string, by: string, input: string) => Promise<StoreResult>;
  log: (line: string) => void;
}

/** How long the API waits for the store's verdict line. The store can wait on a locked approvals db twice (the card
 * read before its lock, then the answer), up to 30 s each, so this is above 60 s (dashboard-proxy.js waits longer
 * still: SECRET_SUBMIT_PROXY_TIMEOUT_MS). The verdict is printed before the seat is resumed, and the answer goes back
 * on that line, not at process exit. A kill (SIGTERM) before the store takes its lock changes nothing; once it has
 * the lock the store finishes (or fully rolls back), and after the verdict SIGTERM is ignored. */
export const SECRET_STORE_TIMEOUT_MS = 75000;

const STORE_SCRIPT = join(SCRIPTS, 'secret_store.py');

/** Run the store with `input` on stdin; resolves on its first verdict line (one JSON object, never a value). */
export function runSecretStore(cardId: string, by: string, input: string, script = STORE_SCRIPT): Promise<StoreResult> {
  return new Promise((resolve) => {
    const child = spawn('python3', [script, 'submit', '--card', cardId, '--by', by], { stdio: ['pipe', 'pipe', 'ignore'] });
    let buf = '';
    let done = false;
    const finish = (r: StoreResult) => { if (!done) { done = true; clearTimeout(timer); resolve(r); } };
    const failed: StoreResult = { status: 500, body: { ok: false, error: 'store_failed' } };
    const timer = setTimeout(() => { child.kill('SIGTERM'); finish(failed); }, SECRET_STORE_TIMEOUT_MS);
    child.stdout.on('data', (chunk: Buffer) => {
      if (done) return;                    // the resume after the verdict prints nothing we read
      buf += chunk.toString('utf8');
      if (buf.length > 64 * 1024) { finish(failed); return; }
      const nl = buf.indexOf('\n');
      if (nl < 0) return;
      try {
        const v = JSON.parse(buf.slice(0, nl));
        const status = STATUSES.has(Number(v?.status)) ? Number(v.status) : 500;
        finish({ status, body: v });
      } catch {
        finish(failed);
      }
    });
    child.on('error', () => finish(failed));
    child.on('close', () => finish(failed)); // exited with no verdict line (killed, crashed)
    child.stdin.on('error', () => { /* the child exited early: its verdict (or none) decides */ });
    child.stdin.end(input);
  });
}

export function defaultSecretsDeps(): SecretsDeps {
  return { principal: defaultPrincipal, installRole: (req) => defaultInstallRole(req), runStore: runSecretStore,
    log: (line) => console.log(line) };
}

/** The values to send on, or a refusal code. Pure: shape only (the store checks them against the card). */
export function parseSubmitBody(raw: Buffer | undefined): { fields: Record<string, string> } | { error: string } {
  let body: unknown;
  try { body = JSON.parse((raw ?? Buffer.alloc(0)).toString('utf8')); } catch { return { error: 'bad_body' }; }
  const fields = (body && typeof body === 'object' ? (body as Record<string, unknown>).fields : null) as unknown;
  if (!fields || typeof fields !== 'object' || Array.isArray(fields)) return { error: 'bad_fields' };
  const names = Object.keys(fields as object);
  if (!names.length || names.length > MAX_FIELDS || !names.every((n) => FIELD_RE.test(n))) return { error: 'bad_fields' };
  const out: Record<string, string> = {};
  for (const n of names) {
    const v = (fields as Record<string, unknown>)[n];
    if (typeof v !== 'string' || !v.length) return { error: 'bad_fields' };
    out[n] = v;
  }
  return { fields: out };
}

/** What the client gets back: the store's verdict without anything it should not echo. */
function publicBody(id: string, r: StoreResult): Record<string, unknown> {
  const b = r.body || {};
  if (r.status === 200) return { status: 'stored', id, name: b.name, stored: b.stored, bytes: b.bytes };
  return { error: typeof b.error === 'string' ? b.error : 'store_failed', id,
    ...(typeof b.detail === 'string' && r.status !== 500 ? { detail: b.detail } : {}) };
}

export function createSecretsRouter(deps: SecretsDeps = defaultSecretsDeps()): Router {
  const router = Router();
  const line = (id: string, fields: string, bytes: string, result: string) =>
    deps.log(`[secret-submit ${new Date().toISOString()}] card=${id} fields=${fields} bytes=${bytes} result=${result}`);

  const gate = (req: Request, res: Response, next: NextFunction) => {
    const id = String(req.params.id);
    if (!ID_RE.test(id)) { line('?', '-', '-', 'bad_id'); res.status(404).json({ error: 'not_found' }); return; }
    const p = deps.principal(req);
    if (!p) { line(id, '-', '-', 'unauthenticated'); res.status(401).json({ error: 'unauthenticated', id }); return; }
    if (!(isUnscopedAdmin(p) && deps.installRole(req) === 'admin')) {
      line(id, '-', '-', 'not_admin'); res.status(403).json({ error: 'not_admin', id }); return;
    }
    next();
  };

  const parse = express.raw({ type: () => true, limit: '64kb' });

  const handler = async (req: Request, res: Response) => {
    const id = String(req.params.id);
    const parsed = parseSubmitBody(Buffer.isBuffer(req.body) ? req.body : undefined);
    if ('error' in parsed) { line(id, '?', '-', parsed.error); res.status(400).json({ error: parsed.error, id }); return; }
    const names = Object.keys(parsed.fields);
    const bytes = names.map((n) => Buffer.byteLength(parsed.fields[n], 'utf8')).join(',');
    const who = deps.principal(req)?.username || 'operator';
    let r: StoreResult;
    try { r = await deps.runStore(id, who, JSON.stringify({ fields: parsed.fields })); }
    catch { r = { status: 500, body: { error: 'store_failed' } }; }
    line(id, names.join(','), bytes, r.status === 200 ? 'stored' : String(r.body?.error || 'store_failed'));
    res.status(r.status).json(publicBody(id, r));
  };

  // A parse failure (too big, aborted) never reaches the default handler, which would log it.
  const onError = (err: unknown, req: Request, res: Response, _next: NextFunction) => {
    const id = ID_RE.test(String(req.params?.id)) ? String(req.params.id) : '?';
    const tooBig = (err as { type?: string })?.type === 'entity.too.large';
    line(id, '?', '-', tooBig ? 'too_big' : 'bad_body');
    if (!res.headersSent) res.status(tooBig ? 413 : 400).json({ error: tooBig ? 'too_big' : 'bad_body', id });
  };

  router.post('/:id/submit', gate, parse, handler, onError);
  return router;
}

export default createSecretsRouter;
