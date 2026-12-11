/**
 * The operator's own spoken words behind a voice relay's ask, read from the call's journal.
 *
 * A voice relay (services/arturo/arturo-proxy.py _ask_brain) mails a seat its OWN written request ("Shaw asked whether
 * ..."), stamped with the call's conversation id (metadata.voice_call). The chat draws "You (via Arturo)" only with HIS
 * verbatim words, full length, or nothing (gm ruling, #902): never the relay's summary. The words come from the call
 * journal (<data dir>/state/voice-calls/vc_*.json, `conv_id` + `turns`):
 *   1. the journal whose conv_id is the stamped call;
 *   2. the relay's own tool turn in it: the one that sent the mailed request, word for word (relayedRequest);
 *   3. his `user` turns before it, back to the relay's previous action (any tool turn that is not a read-only lookup) and
 *      no further than SPAN_S seconds; leading turns that share no content word with the request (a greeting, "can you
 *      hear me") are left off;
 *   4. those words must share at least MIN_SHARED content words with the request, or they are not shown to be the ask.
 * Any step that fails is null, and the caller keeps the line hidden.
 */
import * as fs from 'fs';
import { callsDir } from './agentCalls.js';

/** Tool turns that only read: the ask goes on past them (the relay looks something up, then sends his ask). */
const LOOKUP_TOOLS: ReadonlySet<string> = new Set(['knowledge', 'list_agents', 'get_agent_output', 'read_screen_context',
  'read_agent_conversation', 'read_thread', 'check_pending_decisions', 'query_roadmap', 'messages_search', 'focus_entity',
  'client_briefing']);
/** How far back his words for one ask can reach. */
export const SPAN_S = 300;
/** Content words his words and the relay's request must share. */
export const MIN_SHARED = 3;
const STOP: ReadonlySet<string> = new Set(('this that with what have from they them then there their about would could '
  + 'should which when where your yours into just like also been were will please asked asking says said want wants make '
  + 'sure kind sort really thing things going know think okay yeah right well').split(' '));

const contentWords = (s: string): Set<string> =>
  new Set((s.toLowerCase().match(/[a-z][a-z'-]{3,}/g) ?? []).filter((w) => !STOP.has(w)));
/** A transcription's sound tags ("[laugh ]", "[breath]"), U+FFFD replacement characters (an undecodable sound in the
 *  call record: drawn as a box) and runs of space. */
const clean = (s: string): string => s.replace(/\uFFFD/g, ' ').replace(/\[[a-z]+ ?\]/g, '').replace(/\s+/g, ' ').trim();
const shared = (a: Set<string>, b: Set<string>): number => { let n = 0; for (const w of a) if (b.has(w)) n++; return n; };

/** The request a relay tool turn sent on: gm_command's `prompt`, ask_gm's `request` (it runs gm_command with it), or an
 *  async_task's gm_command `tool_args.prompt`. _ask_brain mails it unchanged. */
function relayedRequest(input: any): string | null {
  for (const v of [input?.prompt, input?.request, input?.tool_args?.prompt]) if (typeof v === 'string' && v.trim()) return v.trim();
  return null;
}

/** His words behind the relay request `prompt` in a call's turns (steps 2-4 above), or null. */
export function spokenWords(turns: unknown, prompt: string): string | null {
  if (!Array.isArray(turns)) return null;
  const want = prompt.trim();
  if (!want) return null;
  let at = -1;
  for (let i = turns.length - 1; i >= 0; i--) {
    const t = turns[i];
    if (t?.role === 'tool' && relayedRequest(t.input) === want) { at = i; break; }
  }
  if (at < 0) return null;
  const ts = Number(turns[at].ts);
  if (!Number.isFinite(ts)) return null;
  const said: string[] = [];
  for (let i = at - 1; i >= 0; i--) {
    const t = turns[i];
    if (t?.role === 'tool' && !LOOKUP_TOOLS.has(String(t.tool))) break;
    const at_ = Number(t?.ts);
    if (Number.isFinite(at_) && at_ < ts - SPAN_S) break;
    if (t?.role === 'user' && typeof t.text === 'string' && clean(t.text)) said.unshift(clean(t.text));
  }
  const asked = contentWords(want);
  while (said.length && shared(contentWords(said[0]), asked) === 0) said.shift();
  const words = said.join(' ');
  return words && shared(contentWords(words), asked) >= MIN_SHARED ? words : null;
}

// conv_id -> journal files (a call can have a server and a client journal with the same conv_id), rebuilt when the
// directory changes (journals are written by atomic rename, so every write moves the directory's mtime) or, on a miss, at
// most every MISS_REBUILD_MS. Only each file's conv_id is kept per file signature; parsed journals live in a small LRU.
let index: { dir: string; sig: string; at: number; byConv: Map<string, string[]> } | null = null;
const MISS_REBUILD_MS = 30_000;
const convOf = new Map<string, { sig: string; conv: string | null }>();
const docs = new Map<string, { sig: string; doc: any }>();
const DOCS_MAX = 16;
const sigOf = (st: fs.Stats) => `${st.ino}:${st.mtimeMs}:${st.size}`;

function parse(file: string): { sig: string; doc: any } | null {
  let st: fs.Stats;
  try { st = fs.statSync(file); } catch { docs.delete(file); convOf.delete(file); return null; }
  const sig = sigOf(st);
  const hit = docs.get(file);
  if (hit && hit.sig === sig) { docs.delete(file); docs.set(file, hit); return hit; }
  let doc: any = null;
  try { doc = JSON.parse(fs.readFileSync(file, 'utf-8')); } catch { doc = null; }   // mid-write: the next read
  const got = { sig, doc };
  docs.delete(file);
  docs.set(file, got);
  if (docs.size > DOCS_MAX) docs.delete(docs.keys().next().value as string);
  return got;
}

function convIdOf(file: string): string | null {
  let st: fs.Stats;
  try { st = fs.statSync(file); } catch { convOf.delete(file); return null; }
  const hit = convOf.get(file);
  if (hit && hit.sig === sigOf(st)) return hit.conv;
  const doc = parse(file)?.doc;
  const conv = typeof doc?.conv_id === 'string' && doc.conv_id ? doc.conv_id : null;
  convOf.set(file, { sig: sigOf(st), conv });
  return conv;
}

function journalsFor(dataDir: string, convId: string): string[] {
  const dir = callsDir(dataDir);
  let st: fs.Stats;
  try { st = fs.statSync(dir); } catch { return []; }
  const stale = !index || index.dir !== dir || index.sig !== sigOf(st)
    || (!index.byConv.has(convId) && Date.now() - index.at > MISS_REBUILD_MS);
  if (stale) {
    const byConv = new Map<string, string[]>();
    let names: string[] = [];
    try { names = fs.readdirSync(dir).filter((n) => /^vc_[A-Za-z0-9_-]+\.json$/.test(n)).sort(); } catch { return []; }
    const live = new Set(names.map((n) => `${dir}/${n}`));
    for (const f of convOf.keys()) if (!live.has(f)) convOf.delete(f);
    for (const n of names) {
      const conv = convIdOf(`${dir}/${n}`);
      if (conv) byConv.set(conv, [...(byConv.get(conv) ?? []), `${dir}/${n}`]);
    }
    index = { dir, sig: sigOf(st), at: Date.now(), byConv };
  }
  return index!.byConv.get(convId) ?? [];
}

/** His words behind relay request `prompt` sent during the call `convId` (steps 1-4), or null: every journal of the
 *  call is tried (the server's and the client's). */
export function resolveSpokenAsk(dataDir: string, convId: unknown, prompt: string): string | null {
  if (typeof convId !== 'string' || !convId) return null;
  for (const file of journalsFor(dataDir, convId)) {
    const words = spokenWords(parse(file)?.doc?.turns, prompt);
    if (words) return words;
  }
  return null;
}

/** The call journals' directory signature: it moves on every journal write (atomic rename). A transcript finished while
 *  a relayed ask could not be resolved yet is finished again when it moves (routes/chat-transcript.ts). */
export function callJournalsSig(dataDir: string): string {
  try { return sigOf(fs.statSync(callsDir(dataDir))); } catch { return ''; }
}
