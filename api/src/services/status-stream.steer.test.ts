/**
 * The status-stream poll hands each queued message the gateway reports gone (/agents steer_delivered) to its listeners
 * once, however many polls still carry it; agent-status parses only well-formed entries.
 *
 * Run: npx tsx --test src/services/status-stream.steer.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import type { DetectorStatus } from './agent-status.js';

process.env.REALTIME_STATUS_FILE = join(testTmpDir('status-steer-'), 'status.json');
const { noteSteerDelivered, onSteerDelivered } = await import('./status-stream.js');
const { gatewayRowToStatus } = await import('./agent-status.js');

const A = 'stq_00000000000000a1';
const B = 'stq_00000000000000b2';

test('each delivered id goes to the listeners once', () => {
  const got: string[] = [];
  onSteerDelivered((session, mid, at) => got.push(`${session} ${mid} ${at}`));
  const map = new Map<string, DetectorStatus>([
    ['seat', { session: 'seat', state: 'working', activity: '', steer_delivered: [{ message_id: A, at: 10 }] }],
  ]);
  noteSteerDelivered(map, 1_000);
  noteSteerDelivered(map, 2_000);
  map.get('seat')!.steer_delivered!.push({ message_id: B, at: 11 });
  noteSteerDelivered(map, 3_000);
  assert.deepEqual(got, [`seat ${A} 10`, `seat ${B} 11`]);
});

test('a listener that throws never stops the others', () => {
  const got: string[] = [];
  onSteerDelivered(() => { throw new Error('boom'); });
  onSteerDelivered((_s, mid) => got.push(mid));
  const C = 'stq_00000000000000c3';
  noteSteerDelivered(new Map([['s', { session: 's', state: 'idle', activity: '', steer_delivered: [{ message_id: C, at: 1 }] }]]));
  assert.ok(got.includes(C));
});

test('the gateway row keeps only well-formed steer_delivered entries', () => {
  const st = gatewayRowToStatus({ tmux_session: 'seat', state: 'working', confidence: 'screen', steer_delivered: [
    { message_id: A, at: 12.5 }, { message_id: 'msg_1', at: 1 }, { message_id: B, at: 'soon' }, null,
  ] });
  assert.deepEqual(st?.steer_delivered, [{ message_id: A, at: 12.5 }]);
  const none = gatewayRowToStatus({ tmux_session: 'seat', state: 'working', confidence: 'screen', steer_delivered: [{ message_id: 'x', at: 1 }] });
  assert.equal(none?.steer_delivered, undefined);
});
