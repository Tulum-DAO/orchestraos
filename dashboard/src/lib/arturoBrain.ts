/**
 * arturoBrain.ts: which brain Arturo's NEXT turn should use (DEC-1790669162399904 spec v4 §1.5).
 *
 * Deliberately separate from the older shared model choice (the `orchestra.modelSelection` key, which the
 * retired model sheet wrote). That older picker persisted choices that never reached a brain. Honouring them now
 * would silently reroute existing users, so this reads ONLY its own versioned key, and `null` means the
 * install's default brain (nothing is sent).
 */
import type { ArturoReply } from './arturo';

export const ARTURO_BRAIN_KEY = 'orchestra.arturoBrain.v1';

export interface ArturoBrainChoice { provider: string; model: string; label: string }
type Storage = Pick<globalThis.Storage, 'getItem' | 'setItem' | 'removeItem'>;

export function loadArturoBrain(storage: Storage): ArturoBrainChoice | null {
  try {
    const raw = storage.getItem(ARTURO_BRAIN_KEY);
    if (!raw) return null;
    const v = JSON.parse(raw);
    if (!v || v.v !== 1 || typeof v.provider !== 'string' || !v.provider || typeof v.model !== 'string') return null;
    return { provider: v.provider, model: v.model, label: typeof v.label === 'string' && v.label ? v.label : v.provider };
  } catch {
    return null;
  }
}

export function saveArturoBrain(storage: Storage, choice: ArturoBrainChoice | null): void {
  try {
    // An explicit default is kept as a record too ({v:1, default:true}, read back as null): it is this browser's
    // own pick, so the server's copy is not adopted over it (adoptServerPick).
    if (!choice) storage.setItem(ARTURO_BRAIN_KEY, JSON.stringify({ v: 1, default: true }));
    else storage.setItem(ARTURO_BRAIN_KEY, JSON.stringify({ v: 1, ...choice }));
  } catch {
    /* private mode / quota: the choice just won't persist */
  }
}

/** Does this browser hold a pick of its own (a brain, or an explicit default)? */
export function hasLocalPick(storage: Storage): boolean {
  try { return !!storage.getItem(ARTURO_BRAIN_KEY); } catch { return false; }
}

/** The pick to hold once the server's copy (GET /threads brain_pick, kept per principal) arrives: a browser with
 *  no pick of its own (a fresh profile, another device, or one that dropped its storage after days away) takes the
 *  server's; one with its own keeps it. `pickedHere`: a pick made on this page already, even one storage could not
 *  keep (private mode, quota), is never overridden by a reply that lands after it. */
export function adoptServerPick(storage: Storage, current: ArturoBrainChoice | null,
                                server: { provider: string; model: string } | null | undefined,
                                pickedHere = false): ArturoBrainChoice | null {
  if (!server?.provider || pickedHere || hasLocalPick(storage)) return current;
  return { provider: server.provider, model: server.model || '', label: '' };
}

/** What a typed turn with no pick answers on, from /health `text_default`; null = the install's brain. */
export function defaultTextBrain(h: { text_default?: { provider: string; model: string } | null } | null | undefined):
  { provider: string; model: string } | null {
  const d = h?.text_default;
  return d?.provider ? { provider: d.provider, model: d.model || '' } : null;
}

/** Said in the brain picker, in words: calls do not use the brain picked here (calls keep their own voice engine). */
export const VOICE_BRAIN_NOTE = 'Calls don\'t use this pick. It\'s the brain for typed messages.';

/** A turn's brain on the wire: {provider, model}, or null for the default. null is an explicit default pick, so
 *  the server clears the thread's remembered brain; a client that sends no field at all leaves it as it was. */
export function turnWireBrain(choice: ArturoBrainChoice | null): { provider: string; model: string } | null {
  return choice ? { provider: choice.provider, model: choice.model } : null;
}

/** What goes on the wire for a prewarm: {provider, model}, or nothing at all for the default brain. */
export function toWireBrain(choice: ArturoBrainChoice | null): { provider: string; model: string } | undefined {
  return choice ? { provider: choice.provider, model: choice.model } : undefined;
}

/** The brain a thread last recorded, or null when it recorded none (see resumeBrain: null never resets a pick).
 *  `labels` maps `${provider}:${model}` to a display label (from the runtime catalog). */
export function brainFromThread(thread: { last_brain?: { provider: string; model: string } | null } | null,
                                labels: Record<string, string>): ArturoBrainChoice | null {
  const b = thread?.last_brain;
  if (!b || !b.provider) return null;
  return { provider: b.provider, model: b.model || '', label: labels[`${b.provider}:${b.model || ''}`] || b.model || b.provider };
}

/** The pick to hold after the pill reopens `thread`: the brain the thread last recorded, else the CURRENT pick. A
 *  thread with no recorded brain (a voice call started it, or it ran on the default) never resets the pick: the pill
 *  resumes on every open, and resetting there wiped an Opus pick each time. Same brain again = the same object. */
export function resumeBrain(current: ArturoBrainChoice | null,
                            thread: { last_brain?: { provider: string; model: string } | null } | null,
                            labels: Record<string, string>): ArturoBrainChoice | null {
  const b = brainFromThread(thread, labels);
  if (!b) return current;
  return current && current.provider === b.provider && current.model === b.model ? current : b;
}

const PRETTY: Record<string, string> = { claude: 'Claude', gemini: 'Gemini', codex: 'Codex', api: 'The API brain' };
const pretty = (p?: string) => (p && PRETTY[p]) || p || 'That brain';

export interface TurnErrorView { message: string; action: 'connect' | 'retry' | 'pick'; provider?: string }

/** Honest wording for the refusals and failures a chosen brain can produce. null = not ours,
 *  so the caller's existing error handling stays in charge. */
export function describeTurnError(r: ArturoReply): TurnErrorView | null {
  if (r.ok) return null;
  const who = pretty(r.provider);
  if (r.error === 'provider_unavailable') {
    return { action: 'connect', provider: r.provider,
             message: `${who} isn't available on this machine: ${r.reason || 'it is not set up'}. Connect it to use it, or switch brains.` };
  }
  if (r.error === 'brain_failed' && r.reason === 'not_logged_in') {
    const ran = (r.tools_called || []).length ? ` These actions already ran: ${(r.tools_called || []).join(', ')}.` : '';
    return { action: 'connect', provider: r.provider,
             message: `${who} isn't logged in any more on this machine (its session expired). Log in again, or pick another brain.${ran}` };
  }
  if (r.error === 'brain_failed' || r.error === 'empty_response') {
    const what = r.error === 'empty_response' ? 'came back empty' : "didn't answer";
    const ran = (r.tools_called || []).length
      ? ` These actions already ran, so check before retrying: ${(r.tools_called || []).join(', ')}.`
      : '';
    return { action: 'retry', provider: r.provider, message: `${who} ${what} that time.${ran}` };
  }
  if (r.error === 'unknown_model' || r.error === 'bad_brain') {
    return { action: 'pick', message: "That model isn't available. Pick another one." };
  }
  return null;
}
