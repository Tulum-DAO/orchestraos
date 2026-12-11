/**
 * The quiet marker: a seat ends its reply in a turn that machine mail opened with the line "⤷ quiet" (U+2937, a space,
 * "quiet") when that turn has no news for the person (gm msg_aadb85bc, 12-11). The server folds that turn's replies
 * (routes/chat-transcript.ts foldMachineTurns) and never sends the line to a client: it is removed from every reply, in
 * any turn, and from a headless seat's live words while they are still being written (services/live-text.ts).
 * Only the LAST line, and only exactly the marker: a mention inside the text stays. Pure.
 */
export const QUIET_MARKER = '⤷ quiet';

/** `text` without a closing quiet-marker line (and the blank line before it), or null when its last line is not the
 *  marker. `partial`: a last line that so far is only the start of the marker goes too (live words, still written). */
export function stripQuietMarker(text: unknown, { partial = false }: { partial?: boolean } = {}): string | null {
  if (typeof text !== 'string') return null;
  const lines = text.replace(/\s+$/, '').split(/\r?\n/);
  const last = lines[lines.length - 1];
  const marker = last === QUIET_MARKER || (partial && last.length > 0 && QUIET_MARKER.startsWith(last));
  if (!marker) return null;
  lines.pop();
  if (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  return lines.join('\n');
}
