// P24 / TOOL09: the worker launches the unanswered-inquiry follow-ups through the existing `scheduler-launch` command (idempotent, asked again only
// until confirmed) and only when the trusted config enables them. Nothing else in the worker changes.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { loadConfig } from '../src/config.js';
import { startOutboxWorker } from '../src/outbox.js';

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(predicate, limitMs = 5000) {
  const end = Date.now() + limitMs;
  while (!predicate()) {
    if (Date.now() > end) throw new Error('condition not reached');
    await wait(1);
  }
}
const idle = async () => ({ state: 'unavailable' });
const base = { readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };

test('the trusted config asks for the initial follow-up cutover by default; TASK_FOLLOWUPS_INITIAL_LAUNCH=0 only skips asking (it is not an off switch)', () => {
  const env = { VOICE_BOT_TOKEN: 'x', DISCORD_GUILD_ID: '123456789012345678' };
  assert.equal(loadConfig(env).followupsInitialLaunch.enabled, true);
  assert.equal(loadConfig({ ...env, TASK_FOLLOWUPS_INITIAL_LAUNCH: '0' }).followupsInitialLaunch.enabled, false);
  assert.equal(loadConfig({ ...env, DAILY_SUMMARY_WORKER: '0' }).followupsInitialLaunch.enabled, true, 'independent of the daily summary switch');
  assert.equal('followups' in loadConfig(env), false, 'no misleading on/off key is exposed');
});

test('the outbox tick asks for the follow-up launch only when enabled, again until confirmed, and reports a failure by code only', async () => {
  const calls = [];
  let launches = 0;
  const storage = async ({ operation, request }) => {
    calls.push({ operation, request });
    if (operation === 'scheduler-launch') { launches += 1; return { ok: true, data: { launched_at: 'x', leader_events: true, followups: launches >= 3, followups_error: 'INTERNAL' } }; }
    if (operation === 'schedule') return { ok: true, data: { generation: 'g', followups: { launched: true, queued: 0, ended: 0, errors: 2 } } };
    return { ok: true, data: true };
  };
  const logged = [];
  const original = console.error;
  console.error = (...args) => logged.push(args.join(' '));
  try {
    const stop = startOutboxWorker({}, { ...base, followupsInitialLaunch: { enabled: true } }, { storage, intervalMs: 2, meetingSummary: { kick: () => false }, deliver: idle });
    await until(() => calls.filter((c) => c.operation === 'schedule').length >= 8);
    await stop();
  } finally {
    console.error = original;
  }
  const launchCalls = calls.filter((c) => c.operation === 'scheduler-launch');
  assert.equal(launchCalls.length, 3, 'asked until the follow-up launch is confirmed, then never again');
  assert.ok(launchCalls.every((c) => c.request.followups === true && !('daily_summary' in c.request)));
  assert.ok(logged.some((line) => line.includes('INTERNAL')), 'the launch failure is visible as a code');
  assert.ok(logged.some((line) => line.includes('2 筆')), 'a failing pass is visible as a count');
  assert.ok(logged.every((line) => !line.includes('追問內容')), 'never any content');

  const both = [];
  const together = startOutboxWorker({}, { ...base, dailySummary: { enabled: true, timeoutMs: 50 }, followupsInitialLaunch: { enabled: true } }, {
    storage: async ({ operation, request }) => { both.push({ operation, request }); return { ok: true, data: { leader_events: true, daily_summary: true, followups: true } }; },
    intervalMs: 2, meetingSummary: { kick: () => false }, dailySummary: { kick: () => false }, deliver: idle,
  });
  await until(() => both.length >= 3);
  await together();
  assert.deepEqual(both.find((c) => c.operation === 'scheduler-launch').request, { daily_summary: true, followups: true });

  const plain = [];
  const off = startOutboxWorker({}, base, {
    storage: async ({ operation, request }) => { plain.push({ operation, request }); return { ok: true, data: true }; }, intervalMs: 2, deliver: idle,
  });
  await until(() => plain.length >= 4);
  await off();
  assert.deepEqual(plain.find((c) => c.operation === 'scheduler-launch').request, {}, 'a worker without the feature configured never launches it');
  assert.ok(plain.some((c) => c.operation === 'schedule'), 'but it still polls: the storage runs the follow-up pass for every worker once the cutover exists');
  const disabled = [];
  const stopped = startOutboxWorker({}, { ...base, followupsInitialLaunch: { enabled: false } }, {
    storage: async ({ operation, request }) => { disabled.push({ operation, request }); return { ok: true, data: true }; }, intervalMs: 2, deliver: idle,
  });
  await until(() => disabled.length >= 4);
  await stopped();
  assert.deepEqual(disabled.find((c) => c.operation === 'scheduler-launch').request, {});
  assert.ok(disabled.some((c) => c.operation === 'schedule'), 'skipping the initial cutover request never stops the polling pass');
});

// ------------------------------------------------------------------------------------------------ the real launch path
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const python = process.env.PYTHON || 'python';
const py = (...args) => spawnSync(python, args, { cwd: repoRoot, encoding: 'utf8', env: { ...process.env, PYTHONIOENCODING: 'utf-8' } });

test('real launch path: the outbox worker writes the immutable follow-up launch row once through the real storage CLI', async (t) => {
  if (py('-c', 'import team_storage.cli').status !== 0) { t.skip('python with the repository dependencies is not available'); return; }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aisp-p24-js-'));
  const botDb = path.join(dir, 'bot.sqlite3');
  try {
    assert.equal(py('-c', 'import sys; from team_storage import TeamStore; TeamStore(sys.argv[1])', botDb).status, 0);
    const count = () => Number(py('-c', 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("SELECT count(*) FROM followup_launch").fetchone()[0])', botDb).stdout.trim());
    assert.equal(count(), 0, 'the migration itself never launches the follow-ups');
    const config = { readerPython: python, repoRoot, botDb, guildId: '1', followupsInitialLaunch: { enabled: true } };
    const stop = startOutboxWorker({ user: { id: '9001' } }, config, { intervalMs: 50, meetingSummary: { kick: () => false }, deliver: idle });
    await until(() => count() === 1, 60_000);
    await wait(300);
    await stop();
    assert.equal(count(), 1, 'the real scheduler-launch carried followups:true into the immutable launch row, once');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
