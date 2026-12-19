// P28 TOOL03: Node driver of the durable meeting-summary worker (meeting_ai.meeting_summary_worker, one job per run).
//
// Trusted transport only: it spawns the Python CLI with ids (DB path, guild, bot user) and reads one "RESULT {json}" line of codes. It
// never sees meeting text, never talks to a model and never decides anything. Isolation from the reminder / outbox tick:
//   * ``kick()`` returns at once; the tick never awaits a summary run, so a slow model call can not delay reminders or deliveries;
//   * at most one run at a time (an overlapping kick is ignored); a run is killed after ``timeoutMs`` (the job lease outlives it, so
//     the ledger recovers the job by itself);
//   * disabled (``config.meetingSummary.enabled !== true``) = a no-op driver, so tests and bots without the feature spawn nothing.
import { spawn } from 'node:child_process';

export const DEFAULT_TIMEOUT_MS = 450_000;

export function parseResultLine(stdout) {
  const line = String(stdout).split(/\r?\n/).find((text) => text.startsWith('RESULT '));
  return line ? JSON.parse(line.slice('RESULT '.length)) : null;
}

/** One worker run. Resolves the parsed RESULT object, or {ok:false, error_code}; never rejects. */
export function runMeetingSummaryWorker({ python, repoRoot, botDb, guildId, botUserId, timeoutMs = DEFAULT_TIMEOUT_MS, signal, spawnFn = spawn }) {
  return new Promise((resolve) => {
    const args = ['-m', 'meeting_ai.meeting_summary_worker', '--db', botDb, '--guild-id', String(guildId), '--bot-user-id', String(botUserId), '--one'];
    let child;
    try {
      child = spawnFn(python, args, { cwd: repoRoot, env: { ...process.env, PYTHONIOENCODING: 'utf-8' }, windowsHide: true, signal });
    } catch {
      resolve({ ok: false, error_code: 'SPAWN_FAILED' });
      return;
    }
    let stdout = '';
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; child.kill(); }, timeoutMs);
    timer.unref?.();
    child.stdout?.on('data', (data) => { stdout += data; });
    child.stderr?.on('data', () => {});          // diagnostics never leave the child (they could carry provider text)
    child.stdin?.end?.();
    child.once('error', () => { clearTimeout(timer); resolve({ ok: false, error_code: signal?.aborted ? 'ABORTED' : 'SPAWN_FAILED' }); });
    child.once('close', (code) => {
      clearTimeout(timer);
      if (timedOut) return resolve({ ok: false, error_code: 'WORKER_TIMEOUT' });
      try {
        const result = code === 0 ? parseResultLine(stdout) : null;
        resolve(result && typeof result === 'object' ? result : { ok: false, error_code: 'WORKER_FAILED' });
      } catch {
        resolve({ ok: false, error_code: 'WORKER_FAILED' });
      }
    });
  });
}

/**
 * The driver the outbox worker owns. ``run`` is injectable (tests); the default spawns the Python CLI.
 * -> { kick(): boolean (a run was started), stop(): Promise<void> }
 */
export function createMeetingSummaryDriver(client, config, { run = runMeetingSummaryWorker, log = console.error } = {}) {
  if (config?.meetingSummary?.enabled !== true) return { kick: () => false, stop: async () => {} };
  const controller = new AbortController();
  let running = null;
  return {
    kick() {
      const botUserId = client?.user?.id;
      if (running || controller.signal.aborted || !/^[1-9][0-9]{0,19}$/.test(String(botUserId ?? ''))) return false;
      running = Promise.resolve()
        .then(() => run({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb, guildId: config.guildId, botUserId,
          timeoutMs: config.meetingSummary.timeoutMs ?? DEFAULT_TIMEOUT_MS, signal: controller.signal }))
        .then((result) => {
          if (result?.ok === false) log(`[meeting-summary] 整理程序失敗：${String(result.error_code ?? 'UNKNOWN').slice(0, 40)}`);
          else if (result?.data && result.data.idle !== true) log(`[meeting-summary] ${String(result.data.state ?? 'done').slice(0, 20)} ${String(result.data.code ?? '').slice(0, 40)}`.trim());
        })
        .catch((error) => log(`[meeting-summary] 失敗：${error?.name ?? 'Error'}`))
        .finally(() => { running = null; });
      return true;
    },
    async stop() {
      controller.abort();
      await running;
    },
  };
}
