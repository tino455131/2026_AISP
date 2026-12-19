import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';

import { loadConfig } from '../src/config.js';
import { createMeetingSummaryDriver, parseResultLine, runMeetingSummaryWorker } from '../src/meeting_summary.js';
import { startOutboxWorker } from '../src/outbox.js';

const BOT = '9001';
const enabled = { readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3', guildId: '1', meetingSummary: { enabled: true, timeoutMs: 50 } };
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(predicate, limitMs = 5000) {
  const end = Date.now() + limitMs;
  while (!predicate()) {
    if (Date.now() > end) throw new Error('condition not reached');
    await wait(1);
  }
}

function fakeChild({ stdout = '', code = 0, hang = false } = {}) {
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.stdin = { end() {} };
  child.killed = false;
  child.kill = () => { child.killed = true; setImmediate(() => child.emit('close', null)); };
  if (!hang) setImmediate(() => { child.stdout.emit('data', stdout); child.emit('close', code); });
  return child;
}

test('the driver is a no-op unless the trusted config enables it, and never starts without a valid bot id', () => {
  let runs = 0;
  const run = async () => { runs += 1; return { ok: true, data: { idle: true } }; };
  assert.equal(createMeetingSummaryDriver({ user: { id: BOT } }, { ...enabled, meetingSummary: { enabled: false } }, { run }).kick(), false);
  assert.equal(createMeetingSummaryDriver({ user: { id: BOT } }, { readerPython: 'p' }, { run }).kick(), false);
  assert.equal(createMeetingSummaryDriver({}, enabled, { run }).kick(), false);
  assert.equal(createMeetingSummaryDriver({ user: { id: 'abc' } }, enabled, { run }).kick(), false);
  assert.equal(runs, 0);
});

test('one run at a time: an overlapping kick is ignored, a finished run allows the next, results are logged as codes only', async () => {
  const logs = [];
  let release = null;
  let runs = 0;
  const run = (args) => { runs += 1; assert.equal(args.botUserId, BOT); assert.equal(args.guildId, '1'); return new Promise((resolve) => { release = () => resolve({ ok: false, error_code: 'WORKER_FAILED' }); }); };
  const driver = createMeetingSummaryDriver({ user: { id: BOT } }, enabled, { run, log: (line) => logs.push(line) });
  assert.equal(driver.kick(), true);
  assert.equal(driver.kick(), false);
  await until(() => release !== null);          // the run itself starts in a microtask after kick() returned
  release();
  release = null;
  await until(() => logs.length === 1);
  assert.match(logs[0], /WORKER_FAILED/);
  assert.equal(driver.kick(), true);
  await until(() => release !== null);
  assert.equal(runs, 2);
  release();
  await driver.stop();
  assert.equal(driver.kick(), false, 'a stopped driver never starts again');
});

test('a throwing run is contained and logged without its message', async () => {
  const logs = [];
  const driver = createMeetingSummaryDriver({ user: { id: BOT } }, enabled, { run: async () => { throw new Error('secret provider text'); }, log: (line) => logs.push(line) });
  assert.equal(driver.kick(), true);
  await until(() => logs.length === 1);
  assert.ok(!logs[0].includes('secret'));
  await driver.stop();
});

test('the worker process: one RESULT line is parsed, failures and timeouts become codes, nothing rejects', async () => {
  const base = { python: 'python', repoRoot: '.', botDb: 'db', guildId: '1', botUserId: BOT };
  const seen = [];
  const spawnFn = (python, args) => { seen.push({ python, args }); return fakeChild({ stdout: 'noise\nRESULT {"ok":true,"data":{"idle":true}}\n' }); };
  assert.deepEqual(await runMeetingSummaryWorker({ ...base, spawnFn }), { ok: true, data: { idle: true } });
  assert.deepEqual(seen[0].args, ['-m', 'meeting_ai.meeting_summary_worker', '--db', 'db', '--guild-id', '1', '--bot-user-id', BOT, '--one']);
  assert.deepEqual(await runMeetingSummaryWorker({ ...base, spawnFn: () => fakeChild({ stdout: 'RESULT {"ok":true}', code: 1 }) }), { ok: false, error_code: 'WORKER_FAILED' });
  assert.deepEqual(await runMeetingSummaryWorker({ ...base, spawnFn: () => fakeChild({ stdout: 'no result line' }) }), { ok: false, error_code: 'WORKER_FAILED' });
  const hung = fakeChild({ hang: true });
  assert.deepEqual(await runMeetingSummaryWorker({ ...base, timeoutMs: 5, spawnFn: () => hung }), { ok: false, error_code: 'WORKER_TIMEOUT' });
  assert.equal(hung.killed, true);
  assert.deepEqual(await runMeetingSummaryWorker({ ...base, spawnFn: () => { throw new Error('boom'); } }), { ok: false, error_code: 'SPAWN_FAILED' });
  assert.deepEqual(parseResultLine('x\nRESULT {"a":1}'), { a: 1 });
  assert.equal(parseResultLine('nothing here'), null);
});

test('the outbox tick starts the summary worker without ever awaiting it (a slow run can not delay deliveries)', async () => {
  const calls = [];
  const storage = async ({ operation }) => { calls.push(operation); return { ok: true, data: true }; };
  let started = 0;
  const meetingSummary = { kick() { started += 1; return true; }, stop: async () => {} };
  let delivered = 0;
  const stop = startOutboxWorker({}, { readerPython: 'python', repoRoot: '.', botDb: 'db' }, {
    storage, intervalMs: 2, meetingSummary, deliver: async () => (++delivered, { state: 'unavailable' }),
  });
  await until(() => calls.filter((op) => op === 'schedule').length >= 8);
  await stop();
  assert.ok(started >= 2 && started <= Math.ceil(calls.filter((op) => op === 'schedule').length / 3) + 1, `kicked every third tick, got ${started}`);
  assert.ok(delivered >= 8, 'deliveries kept flowing');
});

test('the trusted config switches the feature on by default and MEETING_SUMMARY_WORKER=0 turns it off', () => {
  const env = { VOICE_BOT_TOKEN: 'x', DISCORD_GUILD_ID: '123456789012345678' };
  assert.equal(loadConfig(env).meetingSummary.enabled, true);
  assert.equal(loadConfig({ ...env, MEETING_SUMMARY_WORKER: '0' }).meetingSummary.enabled, false);
  assert.equal(loadConfig(env).meetingSummary.timeoutMs, 450_000);
});

test('a bot without the feature configured starts nothing (hand-made configs of every other test stay unchanged)', async () => {
  const calls = [];
  const stop = startOutboxWorker({}, { readerPython: 'python', repoRoot: '.', botDb: 'db' }, {
    storage: async ({ operation }) => { calls.push(operation); return { ok: true, data: true }; }, intervalMs: 2, deliver: async () => ({ state: 'unavailable' }),
  });
  await until(() => calls.length >= 4);
  await stop();
});
