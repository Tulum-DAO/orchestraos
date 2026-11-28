/**
 * ackMarker.ts — the ack marker is never drawn.
 *
 * A seat may end a reply with the line "⤷ continuing" (U+2937, a space, "continuing"): it has answered and goes on
 * working. The chat drops that line, plus the blank line before it if there is one, and shows the rest as written. Only
 * the LAST line, and only exactly the marker: a mention inside the text stays. A reply that is only the marker is ''
 * (no row). Pure: no DOM.
 */
export const ACK_MARKER = '⤷ continuing';

/** `text` without a closing ack marker line; unchanged when its last line is not exactly the marker. `partial`: a
 *  last line that so far is only the start of the marker goes too (live words, still being written). */
export function stripAckMarker(text: string, { partial = false }: { partial?: boolean } = {}): string {
  const lines = text.replace(/\s+$/, '').split(/\r?\n/);
  const last = lines[lines.length - 1];
  const marker = last.trim().toLowerCase() === ACK_MARKER.toLowerCase() || (partial && ACK_MARKER.startsWith(last));
  if (!marker) return text;
  lines.pop();
  if (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  return lines.join('\n');
}
