import assert from 'node:assert/strict';
import test from 'node:test';

import { startOutboxWorker } from '../src/outbox.js';

const config = { readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
/** Wait for a condition instead of a fixed delay (a loaded Windows runner only makes it slower, never wrong). */
async function until(predicate, limitMs = 10000) {
  const end = Date.now() + limitMs;
  while (!predicate()) {
    if (Date.now() > end) throw new Error('condition not reached');
    await wait(1);
  }
}

/** A synthetic storage bridge: records operations, answers {ok:true} unless ``fail`` says otherwise. */
function bridge(fail = {}) {
  const calls = [];
  const storage = async ({ operation, request }) => {
    calls.push({ operation, request });
    if (fail[operation]) throw new Error('synthetic ' + operation);
    return { ok: true, data: true };
  };
  return { calls, storage };
}

test('the worker launches the scheduler once, polls it every tick and delivers a bounded batch', async () => {
  const { calls, storage } = bridge();
  let delivered = 0;
  const stop = startOutboxWorker({}, config, { storage, intervalMs: 2, batch: 3, deliver: async () => (++delivered, { state: 'sent' }) });
  await until(() => calls.filter(c => c.operation === 'schedule').length >= 2 && delivered >= 3);
  await stop();
  const ops = calls.map(c => c.operation);
  assert.equal(ops.filter(op => op === 'scheduler-launch').length, 1);
  assert.equal(ops[0], 'scheduler-launch');
  assert.equal(calls.find(c => c.operation === 'schedule').request.full, true);           // the first poll is a full pass
});

test('a batch never exceeds its bound in one tick', async () => {
  let inTick = 0;
  let worst = 0;
  const counts = [];
  const { calls, storage } = bridge();
  const stop = startOutboxWorker({}, config, {
    storage: async request => { if (request.operation === 'schedule') { counts.push(inTick); inTick = 0; } return storage(request); },
    intervalMs: 2, batch: 2, deliver: async () => { inTick += 1; worst = Math.max(worst, inTick); return { state: 'sent' }; },
  });
  await until(() => calls.filter(c => c.operation === 'schedule').length >= 4);
  await stop();
  assert.ok(worst <= 2, 'at most batch deliveries between two planner polls');
});

test('the first tick (launch included) starts at once, not one interval after Ready', async () => {
  const { calls, storage } = bridge();
  const stop = startOutboxWorker({}, config, { storage, intervalMs: 3600000, deliver: async () => ({ state: 'unavailable' }) });
  await until(() => calls.some(c => c.operation === 'schedule'));
  await stop();
  assert.deepEqual(calls.slice(0, 2).map(c => c.operation), ['scheduler-launch', 'schedule']);
});

test('a failed launch is retried until storage confirms it and never blocks delivery', async () => {
  const { calls, storage } = bridge();
  let attempts = 0;
  const flaky = async request => {
    if (request.operation === 'scheduler-launch' && ++attempts < 3) throw new Error('down');
    return storage(request);
  };
  let delivered = 0;
  const stop = startOutboxWorker({}, config, { storage: flaky, intervalMs: 2, deliver: async () => (++delivered, { state: 'unavailable' }) });
  await until(() => calls.some(c => c.operation === 'schedule') && delivered >= 3);
  await stop();
  assert.equal(attempts, 3);                                                              // 2 failures, then the confirmed launch, never again
  assert.equal(calls.filter(c => c.operation === 'scheduler-launch').length, 1);
});

test('P25: an unconfirmed leader-event launch is asked again without ever delaying the reminder polls', async () => {
  const calls = [];
  let launches = 0;
  const storage = async ({ operation, request }) => {
    calls.push({ operation, request });
    if (operation === 'scheduler-launch') return { ok: true, data: { created: launches === 0, leader_events: ++launches >= 3 } };
    return { ok: true, data: true };
  };
  const stop = startOutboxWorker({}, config, { storage, intervalMs: 2, deliver: async () => ({ state: 'unavailable' }) });
  await until(() => calls.filter(c => c.operation === 'schedule').length >= 6);
  await stop();
  const ops = calls.map(c => c.operation);
  assert.equal(ops.filter(op => op === 'scheduler-launch').length, 3);                    // asked until the event launch is confirmed, then never again
  assert.deepEqual(ops.slice(0, 4), ['scheduler-launch', 'schedule', 'scheduler-launch', 'schedule']);   // reminders are polled from the first tick
});

test('P25: an event-pass failure is logged once, by code only, and never stops the reminder polls', async () => {
  const lines = [];
  const original = console.error;
  console.error = (...parts) => lines.push(parts.join(' '));
  let polls = 0;
  try {
    const storage = async ({ operation }) => {
      if (operation !== 'schedule') return { ok: true, data: true };
      polls += 1;
      return { ok: true, data: { generation: 'g', leader_events: polls % 2 ? { error: 'INTERNAL' } : { launched: true, queued: 0, errors: 0 } } };
    };
    const stop = startOutboxWorker({}, config, { storage, intervalMs: 2, deliver: async () => ({ state: 'unavailable' }) });
    await until(() => polls >= 6);
    await stop();
  } finally {
    console.error = original;
  }
  assert.ok(polls >= 6);
  assert.ok(lines.some(line => line.includes('組長事件通知偵測失敗（INTERNAL）')));
  assert.ok(lines.every(line => !/[<@#]/.test(line)));                                       // codes and counts only
});

test('the settings generation storage returns is echoed on the next poll and kept when a poll fails', async () => {
  const requests = [];
  let n = 0;
  const storage = async ({ operation, request }) => {
    if (operation !== 'schedule') return { ok: true, data: true };
    requests.push(request);
    if (requests.length === 3) throw new Error('synthetic poll failure');
    return { ok: true, data: { generation: 'g' + (++n) } };
  };
  const stop = startOutboxWorker({}, config, { storage, intervalMs: 2, deliver: async () => ({ state: 'unavailable' }) });
  await until(() => requests.length >= 5);
  await stop();
  assert.equal('generation' in requests[0], false);                                        // nothing known yet: storage plans everything
  assert.equal(requests[1].generation, 'g1');
  assert.equal(requests[2].generation, 'g2');
  assert.equal(requests[3].generation, 'g2');                                              // the failed poll did not advance it
  assert.equal(requests[4].generation, 'g3');
});

test('planner, maintenance and delivery failures are isolated from each other', async () => {
  const { calls, storage } = bridge({ schedule: true, maintenance: true });
  let delivered = 0;
  const stop = startOutboxWorker({}, config, { storage, intervalMs: 1, deliver: async () => (++delivered, { state: 'unavailable' }) });
  await until(() => calls.filter(c => c.operation === 'schedule').length >= 3 && delivered >= 3);
  await stop();
  let attempted = 0;
  const throwing = startOutboxWorker({}, config, { storage: bridge().storage, intervalMs: 1, deliver: async () => { attempted += 1; throw new Error('send'); } });
  await until(() => attempted >= 3);                                                      // a delivery error does not kill the worker
  await throwing();
});

test('stop() waits for the tick in flight and starts no new work afterwards', async () => {
  const { storage } = bridge();
  let started = 0;
  let finished = 0;
  const stop = startOutboxWorker({}, config, {
    storage, intervalMs: 1,
    deliver: async () => { started += 1; await wait(30); finished += 1; return { state: 'unavailable' }; },
  });
  await until(() => started >= 1);
  await stop();
  assert.equal(started, finished, 'the in-flight delivery finished before stop() resolved');
  const seen = started;
  await wait(60);
  assert.equal(started, seen);
});
