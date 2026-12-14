/**
 * last_preview: the newest CONVERSATION message of a seat's chat, as one short plain line for the agent list's second
 * row (avatar-dev msg_5d12d5c1, Shaw 12-13: a two-line sidebar row shows the last message under the name).
 *
 * Read off the chat as the server finishes it (routes/chat-transcript.ts normalizeTranscriptFile: audience tagged,
 * machine turns folded, wakes hidden), so the preview is a line the chat itself draws:
 *   - the agent's reply (`from: 'agent'`): any reply the chat draws, i.e. not folded as a quiet machine turn (a reply
 *     to machine mail that carries news stays drawn, gm msg_aadb85bc);
 *   - the person's own words (`from: 'you'`): a turn he opened, or his words relayed (Arturo `via`).
 * Never machine or seat mail, a hook, a wake, a card answer relay, a task notification, a slash command, a tool call or
 * result, thinking, or the spawn brief. The closing "⤷ quiet" / "⤷ continuing" line is removed; a reply that was only
 * a marker is skipped. Pure.
 */
import { mailSender, openerKind } from './audience.js';
import { stripQuietMarker } from './quietMarker.js';

export interface LastPreview { text: string; at: string | null; from: 'agent' | 'you' }

/** The longest preview sent; the client cuts it to one or two lines. */
export const PREVIEW_CHARS = 160;
const ACK_MARKER = '⤷ continuing';
const COMMAND_ROW = /^(?:<command-name>|<local-command-std(?:out|err)>|Caveat: The messages below were generated)/;
/** Lines the fleet types into a pane that the chat's machine rules do not name: the mailbox nudge. */
const FLEET_LINE = /^\[fleet-mail\] /;
/** The spawn boot line ("You are X. Read /tmp/agent-init-X.md ..."): the chat hides it (chat-transcript.ts BOOT_LINE). */
const BOOT_LINE = /^You are [\w.-]+\. Read \/tmp\/agent-init-[\w.-]+\.md\b/;

/** A reply that is one raw JSON object or array (a service seat's output): never a preview. */
function rawJson(text: string): boolean {
  const t = text.trim();
  if (!/^[[{]/.test(t)) return false;
  try { JSON.parse(t); return true; } catch { return false; }
}

/** `text` without a closing "⤷ continuing" line (the dashboard hides it, lib/ackMarker.ts). */
function stripAckMarker(text: string): string {
  const lines = text.replace(/\s+$/, '').split(/\r?\n/);
  if (lines[lines.length - 1] !== ACK_MARKER) return text;
  lines.pop();
  return lines.join('\n');
}

/** One plain line: attachment lines as their file's name, markdown marks and links reduced to their words, whitespace
 *  collapsed, at most PREVIEW_CHARS (cut at a word when one ends near the limit). */
export function plainPreview(text: string): string {
  let t = String(text ?? '');
  t = t.replace(/^\[attached: "([^"\n]*)"[^\n]*\]$/gm, '$1');                       // routes/agent-send.ts named upload
  t = t.replace(/^\[(?:IMAGE|FILE): ([^\]\n]*)\]$/gm, (_m, p: string) => p.split('/').pop() || p);
  t = t.replace(/^```[^\n]*$/gm, '');                                                // code fence lines (the code stays)
  t = t.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
  t = t.replace(/^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)/gm, '');
  t = t.replace(/(\*\*|__)(?=\S)([^\n]*?\S)\1/g, '$2').replace(/(^|[\s(])[*_](?=\S)([^*_\n]*?\S)[*_](?=[\s).,;:!?]|$)/g, '$1$2');
  t = t.replace(/~~(?=\S)([^\n]*?\S)~~/g, '$1').replace(/`+([^`\n]*)`+/g, '$1');
  t = t.replace(/^\s*(?:[-*_]\s*){3,}$/gm, '').replace(/^\|?\s*:?-{2,}.*$/gm, '');   // rules, table separators
  t = t.replace(/\s+/g, ' ').trim();
  if (t.length <= PREVIEW_CHARS) return t;
  const cut = t.slice(0, PREVIEW_CHARS);
  const space = cut.lastIndexOf(' ');
  return (space >= PREVIEW_CHARS - 30 ? cut.slice(0, space) : cut).trimEnd();
}

/** The person's own words, or null: a turn he opened, never mail (even mail carrying his words: the reply to it is the
 *  line he reads), a card answer, a wake, a notification, a slash command or a harness line. */
function personText(it: any): string | null {
  if (it.is_system || it.wake || it.reaction_wake || it.voice_said || it.machine) return null;
  const text = String(it.text ?? '');
  if (FLEET_LINE.test(text.trimStart()) || BOOT_LINE.test(text.trimStart())) return null;
  if (it.via) return text;                                    // his words relayed (Arturo): his line, by design
  if (mailSender(text) !== null || COMMAND_ROW.test(text.trimStart())) return null;
  if (it.mid_turn && !it.queued) return null;                 // a job's notice inside a turn
  return openerKind(it) === 'person' ? text : null;
}

/** The newest conversation message in `items` (a finished chat window, oldest first), or null. */
export function lastPreviewOf(items: readonly any[]): LastPreview | null {
  for (let i = items.length - 1; i >= 0; i--) {
    const it = items[i];
    // A reply is drawn unless the quiet-turn fold put it in the work strip; his line is judged by personText.
    if (it?.kind !== 'text' || it.fold) continue;
    let raw: string | null = null;
    let from: LastPreview['from'];
    if (it.role === 'assistant') {
      const t = String(it.text ?? '');
      raw = stripAckMarker(stripQuietMarker(t) ?? t);
      from = 'agent';
    } else if (it.role === 'user') {
      raw = personText(it);
      from = 'you';
    } else continue;
    if (raw === null || rawJson(raw)) continue;
    const text = plainPreview(raw);
    if (!text) continue;
    const at = it.ts ?? it.timestamp;
    return { text, at: typeof at === 'string' && at ? at : null, from };
  }
  return null;
}
