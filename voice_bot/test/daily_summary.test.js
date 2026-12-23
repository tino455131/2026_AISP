import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { loadConfig } from '../src/config.js';
import { WORKER_MODULE, createDailySummaryDriver, runDailySummaryWorker } from '../src/daily_summary.js';
import { startOutboxWorker } from '../src/outbox.js';

const BOT = '9001';
const enabled = { readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3', guildId: '1', dailySummary: { enabled: true, timeoutMs: 50 } };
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
  assert.equal(createDailySummaryDriver({ user: { id: BOT } }, { ...enabled, dailySummary: { enabled: false } }, { run }).kick(), false);
  assert.equal(createDailySummaryDriver({ user: { id: BOT } }, { readerPython: 'p' }, { run }).kick(), false);
  assert.equal(createDailySummaryDriver({}, enabled, { run }).kick(), false);
  assert.equal(createDailySummaryDriver({ user: { id: 'abc' } }, enabled, { run }).kick(), false);
  assert.equal(runs, 0);
});

test('one run at a time, results are logged as codes only, a throwing run is contained, a stopped driver never restarts', async () => {
  const logs = [];
  let release = null;
  let runs = 0;
  const run = (args) => { runs += 1; assert.equal(args.botUserId, BOT); assert.equal(args.guildId, '1'); return new Promise((resolve) => { release = () => resolve({ ok: false, error_code: 'WORKER_FAILED' }); }); };
  const driver = createDailySummaryDriver({ user: { id: BOT } }, enabled, { run, log: (line) => logs.push(line) });
  assert.equal(driver.kick(), true);
  assert.equal(driver.kick(), false);
  await until(() => release !== null);
  release();
  release = null;
  await until(() => logs.length === 1);
  assert.match(logs[0], /WORKER_FAILED/);
  assert.equal(driver.kick(), true);
  await until(() => release !== null);
  assert.equal(runs, 2);
  release();
  await driver.stop();
  assert.equal(driver.kick(), false);
  const thrown = [];
  const bad = createDailySummaryDriver({ user: { id: BOT } }, enabled, { run: async () => { throw new Error('secret provider text'); }, log: (line) => thrown.push(line) });
  assert.equal(bad.kick(), true);
  await until(() => thrown.length === 1);
  assert.ok(!thrown[0].includes('secret'));
  await bad.stop();
});

test('the worker process: the daily module is started with ids only, one RESULT line is parsed, failures and timeouts become codes', async () => {
  const base = { python: 'python', repoRoot: '.', botDb: 'db', guildId: '1', botUserId: BOT };
  const seen = [];
  const spawnFn = (python, args) => { seen.push({ python, args }); return fakeChild({ stdout: 'noise\nRESULT {"ok":true,"data":{"idle":true}}\n' }); };
  assert.deepEqual(await runDailySummaryWorker({ ...base, spawnFn }), { ok: true, data: { idle: true } });
  assert.equal(WORKER_MODULE, 'meeting_ai.daily_summary_worker');
  assert.deepEqual(seen[0].args, ['-m', 'meeting_ai.daily_summary_worker', '--db', 'db', '--guild-id', '1', '--bot-user-id', BOT, '--one']);
  assert.deepEqual(await runDailySummaryWorker({ ...base, spawnFn: () => fakeChild({ stdout: 'RESULT {"ok":true}', code: 1 }) }), { ok: false, error_code: 'WORKER_FAILED' });
  assert.deepEqual(await runDailySummaryWorker({ ...base, spawnFn: () => fakeChild({ stdout: 'no result line' }) }), { ok: false, error_code: 'WORKER_FAILED' });
  const hung = fakeChild({ hang: true });
  assert.deepEqual(await runDailySummaryWorker({ ...base, timeoutMs: 5, spawnFn: () => hung }), { ok: false, error_code: 'WORKER_TIMEOUT' });
  assert.equal(hung.killed, true);
  assert.deepEqual(await runDailySummaryWorker({ ...base, spawnFn: () => { throw new Error('boom'); } }), { ok: false, error_code: 'SPAWN_FAILED' });
});

test('the trusted config switches the daily summary on by default and DAILY_SUMMARY_WORKER=0 turns it off', () => {
  const env = { VOICE_BOT_TOKEN: 'x', DISCORD_GUILD_ID: '123456789012345678' };
  assert.equal(loadConfig(env).dailySummary.enabled, true);
  assert.equal(loadConfig({ ...env, DAILY_SUMMARY_WORKER: '0' }).dailySummary.enabled, false);
  assert.equal(loadConfig(env).dailySummary.timeoutMs, 450_000);
});

test('the outbox tick launches the daily planner only when enabled, asks again until confirmed, and starts the worker without awaiting it', async () => {
  const calls = [];
  let launches = 0;
  const storage = async ({ operation, request }) => {
    calls.push({ operation, request });
    if (operation === 'scheduler-launch') { launches += 1; return { ok: true, data: { launched_at: 'x', leader_events: true, daily_summary: launches >= 3 } }; }
    return { ok: true, data: true };
  };
  let started = 0;
  const dailySummary = { kick() { started += 1; return true; }, stop: async () => {} };
  const stop = startOutboxWorker({}, { ...enabled, repoRoot: '.' }, { storage, intervalMs: 2, dailySummary, meetingSummary: { kick: () => false }, deliver: async () => ({ state: 'unavailable' }) });
  await until(() => calls.filter((c) => c.operation === 'schedule').length >= 8);
  await stop();
  const launchCalls = calls.filter((c) => c.operation === 'scheduler-launch');
  assert.equal(launchCalls.length, 3, 'asked until the planner launch is confirmed, then never again');
  assert.ok(launchCalls.every((c) => c.request.daily_summary === true));
  assert.ok(started >= 2, `kicked on the tick, got ${started}`);

  const plain = [];
  const off = startOutboxWorker({}, { readerPython: 'python', repoRoot: '.', botDb: 'db' }, {
    storage: async ({ operation, request }) => { plain.push({ operation, request }); return { ok: true, data: true }; }, intervalMs: 2, deliver: async () => ({ state: 'unavailable' }),
  });
  await until(() => plain.length >= 4);
  await off();
  assert.deepEqual(plain.find((c) => c.operation === 'scheduler-launch').request, {}, 'a bot without the feature configured never asks for the daily launch');
});

// ------------------------------------------------------------------------------------------------ the real launch path
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const python = process.env.PYTHON || 'python';
const py = (...args) => spawnSync(python, args, { cwd: repoRoot, encoding: 'utf8', env: { ...process.env, PYTHONIOENCODING: 'utf-8' } });

test('real launch path: the outbox worker launches the planner through the real storage CLI and spawns the real Python worker (idle on an empty ledger)', async (t) => {
  const probe = py('-c', 'import meeting_ai.daily_summary_worker, team_storage.cli');
  if (probe.status !== 0) { t.skip('python with the repository dependencies is not available'); return; }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aisp-p31-js-'));
  const botDb = path.join(dir, 'bot.sqlite3');
  try {
    assert.equal(py('-c', 'import sys; from team_storage import TeamStore; TeamStore(sys.argv[1])', botDb).status, 0);
    const config = { readerPython: python, repoRoot, botDb, guildId: '1', dailySummary: { enabled: true, timeoutMs: 60_000 } };
    const results = [];
    const dailySummary = createDailySummaryDriver({ user: { id: BOT } }, config, {
      run: async (args) => { const result = await runDailySummaryWorker(args); results.push(result); return result; }, log: () => {},
    });
    const launched = () => Number(py('-c', 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("SELECT count(*) FROM daily_summary_launch").fetchone()[0])', botDb).stdout.trim());
    const stop = startOutboxWorker({ user: { id: BOT } }, config, { intervalMs: 50, dailySummary, meetingSummary: { kick: () => false }, deliver: async () => ({ state: 'unavailable' }) });
    await until(() => results.length > 0, 60_000);
    await stop();
    assert.equal(launched(), 1, 'the real scheduler-launch carried daily_summary:true into the immutable launch row');
    assert.ok(results.some((r) => r.ok === true && r.data?.idle === true), `the real worker process answered idle: ${JSON.stringify(results)}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
