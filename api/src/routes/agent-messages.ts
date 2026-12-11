/**
 * GET /api/agents/:id/messages/:msgId — one message another agent (or a service) sent this agent, in full.
 *
 * An agent's chat holds only the line the router typed into its pane ("[MSG from <sender> | <priority>]
 * <subject> — Read /tmp/agent-msg-<id>.md …"); the body itself is in the message store. The chat draws that
 * line as "Message from <sender>" with the body under it, and reads the body here.
 *
 * Read-only. Scoped like the chat itself (lib/agent-scope): whoever can see this agent's chat can read the
 * messages it was sent, and only those: a message addressed to another agent is the same 404 as an unknown one.
 */
import { Router, type Request, type Response } from 'express';
import { existsSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';
import { loadConfig } from '../lib/config.js';
import { agentScopeParam } from '../lib/agent-scope.js';
import { isJsonBody } from '../lib/mailSenders.js';

const router = Router();
router.param('id', agentScopeParam);

export interface AgentMessage {
  id: string; from_agent: string; to_agent: string; priority: string | null;
  subject: string | null; body: string | null; created_at: string | null;
  /** msg_store's message type (task, reply, status, phase_report, handoff, ...): a hand-back is drawn as a
   *  finished-work card. Additive. */
  type: string | null;
  /** gm msg_88449ca1 (12-04): whether the mail went out, so a held send's chip can clear from here. msg_store's
   *  status, delivered_at and acknowledged_at (as acked_at); null on a store without those columns. Additive. */
  status: string | null;
  delivered_at: string | null;
  acked_at: string | null;
  /** Set when the body is withheld (`body` is then null and the subject stands in): "json" = a raw JSON body, which
   *  no person ever sees, whoever sent it (Shaw 2026-12-10). Additive. */
  body_hidden?: 'json';
}


const MSG_ID = /^[A-Za-z0-9_]{1,80}$/;
/** A seat's generations share its messages ("dev-demo-g2" reads what "dev-demo" was sent). */
const base = (id: string) => id.replace(/-(?:gen|g)\d+$/, '');

let msgDb: { path: string; db: Database.Database } | null = null;
function openMsgDb(dbPath: string): Database.Database {
  if (msgDb && msgDb.path === dbPath) return msgDb.db;
  try { msgDb?.db.close(); } catch { /* previous handle */ }
  const db = new Database(dbPath, { readonly: true, fileMustExist: true });
  msgDb = { path: dbPath, db };
  return db;
}

export function readAgentMessage(dbPath: string, agentId: string, msgId: string): AgentMessage | null {
  if (!MSG_ID.test(msgId) || !existsSync(dbPath)) return null;
  try {
    const db = openMsgDb(dbPath);
    // select *: a store from before the delivery columns still reads (they come back null).
    const r = db.prepare(`select * from messages where id = ?`).get(msgId) as Record<string, any> | undefined;
    if (!r || base(String(r.to_agent || '')) !== base(agentId)) return null;
    const v = (k: string) => (r[k] ?? null) as string | null;
    const json = isJsonBody(r.body);
    return { id: r.id, from_agent: r.from_agent, to_agent: r.to_agent, priority: v('priority'), subject: v('subject'),
             body: json ? null : v('body'), created_at: v('created_at'), type: v('type'), status: v('status'),
             delivered_at: v('delivered_at'), acked_at: v('acknowledged_at'), ...(json ? { body_hidden: 'json' as const } : {}) };
  } catch { return null; }
}

/** A message's delivery, by id alone: {status, delivered_at}, or null when it is unknown or the store can't be read.
 *  For a send the API parked as mail (GET /api/agents/:id/send/:client_send_id): the id comes from that agent's own
 *  ledger row, already scoped, and the parked row's to_agent is the tmux session, which need not be the agent id. */
export function readMessageDelivery(dbPath: string, msgId: string): { status: string; delivered_at: string | null } | null {
  if (!MSG_ID.test(msgId) || !existsSync(dbPath)) return null;
  try {
    const row = openMsgDb(dbPath).prepare(`select status, delivered_at from messages where id = ?`).get(msgId) as
      { status: string; delivered_at: string | null } | undefined;
    return row ?? null;
  } catch { return null; }
}

router.get('/:id/messages/:msgId', (req: Request, res: Response) => {
  const dataDir = process.env.ORCHESTRA_DIR || loadConfig().dataDir;
  const msg = readAgentMessage(join(dataDir, 'state', 'tasks.db'), String(req.params.id), String(req.params.msgId));
  if (!msg) { res.status(404).json({ error: 'Message not found' }); return; }
  res.json(msg);
});

export default router;
