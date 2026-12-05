// A forced "Send anyway" passed no onAccepted, so when the server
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
  assert.match(forced, /const clearNow = \(\) => \{ if \(controlled\) setTextAll\(''\); else \{ draftNow\.setText\(''\); draftNow\.setPastes\(\[\]\); \} \};/);
  assert.match(forced, /createdAt: Date\.now\(\) \}\);\n\s+if \(boxNow\(\) === boxAtSend\) clearNow\(\);\n\s+\};/, 'the panel box clears; the page draft is left alone');
  assert.match(forced, /landedEarly = true;\n\s+if \(boxNow\(\) === boxAtSend\) clearNow\(\);/);
  assert.doesNotMatch(forced, /if \(boxNow\(\) === boxAtSend\) \{ draftNow\.setText\(''\);/, 'a controlled clear must not wipe the page draft');
  assert.match(forced, /!landedEarly && boxNow\(\) === boxAtSend && keptNow\?\.box !== boxAtSend\)/);
  // A controlled box (the agent panel) reads its own text. The page's box reads the draft store.
  assert.match(forced, /const boxNow = \(\) => \(controlled \? getTextRef\.current\(\) : readDraft\(agentId\)\.text\);\n\s+const draftNow = draftSetters\(agentId\);/);
  assert.ok(forced.indexOf('const boxNow') < forced.indexOf('const onRows'), 'defined before the row watcher');
  assert.match(forced, /if \(landedEarly\) \{ setBusy\(null\); setResultOk\(true\); setResult\(res\.ok \? res\.note \|\| null : null\); return; \}/, 'a row already on screen needs no bubble');
  assert.match(forced, /if \(acceptedId\) \{ usePendingSends\.getState\(\)\.update\(agentId, acceptedId, pendingFields\(p\)\); return; \}/, 'one bubble, never two');
});

test('a forced send that did not go after all: bubble removed, words and pastes back (unless new words were typed)', () => {
  assert.match(forced, /const pastesAtSend = stored\.pastes;/);
  assert.match(forced, /if \(acceptedId && !landedEarly && instantOutcome\(res\) !== 'settle'\) \{\n[^\n]*\n[^\n]*\n\s+usePendingSends\.getState\(\)\.remove\(agentId, acceptedId\);\n\s+acceptedId = null;/);
  assert.match(forced, /if \(controlled\) setTextAll\(boxAtSend\);\n\s+else \{ draftNow\.setText\(boxAtSend\); draftNow\.setPastes\(pastesAtSend\); \}/);
});

test('the answer settles the same bubble: its interim tip and hold go (SETTLED), never a second bubble', () => {
  assert.match(forced, /if \(acceptedId\) \{\n\s+usePendingSends\.getState\(\)\.update\(agentId, acceptedId, \{ \.\.\.SETTLED, \.\.\.\(res\.pending \? pendingFields\(res\.pending\) : \{ kind: 'sent' \}\) \}\);\n\s+return;\n\s+\}/);
  assert.ok(forced.indexOf('if (acceptedId) {') < forced.indexOf('if (!res.pending) return;'), 'before the add');
  const failedAt = forced.indexOf("if (!res.pending && instantOutcome(res) === 'failed')");
  const pendingAt = forced.indexOf('if (!res.pending) return;');
  assert.ok(failedAt >= 0 && failedAt < pendingAt, 'a failed forced send says so before the empty return');
  assert.match(forced, /if \(!res\.pending && instantOutcome\(res\) === 'failed'\) \{\n\s+setBusy\(null\);\n\s+setResultOk\(false\);\n\s+setResult\(res\.note \|\| 'Failed'\);\n\s+failed = true;\n\s+\}/);
});

test('delivered words never come back; words typed after the accept are never cleared by the answer', () => {
  assert.match(forced, /if \(acceptedId && !landedEarly && instantOutcome\(res\) !== 'settle'\)/, 'its row came: never restored');
  assert.match(forced, /if \(!acceptedId\) \{ setText\(''\); setPastes\(\[\]\); \} else if \(boxNow\(\) === boxAtSend\) clearNow\(\);/);
  assert.doesNotMatch(forced, /clearBox\(\)/, 'a settle must not wipe words typed after the accept');
  assert.doesNotMatch(forced, /setBusy\(null\);\n\s+setText\(''\);\n\s+setPastes\(\[\]\);/);
});
