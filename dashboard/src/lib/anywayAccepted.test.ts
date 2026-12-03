// r65 residual (codex r65 r1 MINOR, gm carry list): a forced "Send anyway" passed no onAccepted, so when the server
// answered 202 (saved, being typed) the words stayed in the box and Send spun for up to 60 s with no Queued bubble.
// Now the forced send shows its bubble at once like a normal send, the box clears, and a send that then did not go puts
// the words back (with their held pastes) and takes the bubble away; the answer replaces the bubble's interim tip.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const src = readFileSync(new URL('../components/chat/ChatInput.tsx', import.meta.url), 'utf8');
const forced = src.slice(src.indexOf('const forcedId = newSendId();'), src.indexOf("if (!force && hasFiles) {"));

test('RED: the forced send passes onAccepted, and it draws the Queued bubble at once', () => {
  assert.match(forced, /res = await onSend\(\{ text: messageText, attachments \}, \{ force, priorRowIds, clientSendId: forcedId, onAccepted, \.\.\.replyOpt \}\);/);
  assert.match(forced, /acceptedId = newPendingId\(\);\n\s+usePendingSends\.getState\(\)\.add\(\{ id: acceptedId, agentId, display, \.\.\.pendingFields\(p\), priorRowIds, createdAt: Date\.now\(\) \}\);/);
  assert.match(forced, /createdAt: Date\.now\(\) \}\);\n\s+if \(boxNow\(\) === boxAtSend\) \{ draftNow\.setText\(''\); draftNow\.setPastes\(\[\]\); \}\n\s+\};/, 'the words leave the box at the accept, only if they are still the ones sent');
  // codex r65b r3: the row arriving, and the forced id kept for a resend, read the agent's draft too
  assert.match(forced, /landedEarly = true;\n\s+if \(boxNow\(\) === boxAtSend\) \{ draftNow\.setText\(''\); draftNow\.setPastes\(\[\]\); \}/);
  assert.match(forced, /!landedEarly && boxNow\(\) === boxAtSend && keptNow\?\.box !== boxAtSend\)/);
  assert.doesNotMatch(forced, /getTextRef\.current\(\)/, 'never this box\'s last render');
  // codex r65b r2: the agent's draft in the store, not this box (an answer after Dev-and-back finds a new box)
  assert.match(forced, /const boxNow = \(\) => readDraft\(agentId\)\.text;\n\s+const draftNow = draftSetters\(agentId\);/);
  assert.ok(forced.indexOf('const boxNow') < forced.indexOf('const onRows'), 'defined before the row watcher');
  assert.match(forced, /if \(landedEarly\) return;/, 'a row already on screen needs no bubble');
  assert.match(forced, /if \(acceptedId\) \{ usePendingSends\.getState\(\)\.update\(agentId, acceptedId, pendingFields\(p\)\); return; \}/, 'one bubble, never two');
});

test('a forced send that did not go after all: bubble removed, words and pastes back (unless new words were typed)', () => {
  assert.match(forced, /const pastesAtSend = stored\.pastes;/);
  assert.match(forced, /if \(acceptedId && !landedEarly && instantOutcome\(res\) !== 'settle'\) \{\n[^\n]*\n[^\n]*\n\s+usePendingSends\.getState\(\)\.remove\(agentId, acceptedId\);\n\s+acceptedId = null;\n\s+if \(!boxNow\(\)\.trim\(\)\) \{ draftNow\.setText\(boxAtSend\); draftNow\.setPastes\(pastesAtSend\); \}/);
});

test('the answer settles the same bubble: its interim tip and hold go (SETTLED), never a second bubble', () => {
  assert.match(forced, /if \(acceptedId\) \{\n\s+usePendingSends\.getState\(\)\.update\(agentId, acceptedId, \{ \.\.\.SETTLED, \.\.\.\(res\.pending \? pendingFields\(res\.pending\) : \{ kind: 'sent' \}\) \}\);\n\s+return;\n\s+\}/);
  assert.ok(forced.indexOf('if (acceptedId) {') < forced.indexOf('if (!res.pending) return;'), 'before the add');
});

test('codex r65b r1: delivered words never come back; words typed after the accept are never cleared by the answer', () => {
  assert.match(forced, /if \(acceptedId && !landedEarly && instantOutcome\(res\) !== 'settle'\)/, 'its row came: never restored');
  assert.match(forced, /if \(!acceptedId\) \{ setText\(''\); setPastes\(\[\]\); \} else if \(boxNow\(\) === boxAtSend\) \{ draftNow\.setText\(''\); draftNow\.setPastes\(\[\]\); \}/);
  // both final clears go through it (delivered, and queued/held)
  assert.equal((forced.match(/clearBox\(\);/g) || []).length, 2);
  assert.doesNotMatch(forced, /setBusy\(null\);\n\s+setText\(''\);\n\s+setPastes\(\[\]\);/);
});
