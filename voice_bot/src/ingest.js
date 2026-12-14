// After /record stop, two Python steps run (in voice_stt's virtual environment):
//   1. voice_stt:  recording folder -> transcript in the bot database
//   2. meeting_ai: transcript -> summary, stored in the database
// /meeting end runs meeting_ai.summarize_text_meeting the same way (messages on stdin).
// The "查看" buttons run a third one (in text_bot's environment, it needs discord.py):
//   meeting_ai.show_session reads for one person through the AI team's reader interface.
import { spawn } from 'node:child_process';
import path from 'node:path';
import { createToolLogForwarder, stripToolLogLines } from './tool_logs.js';

/** Both Python steps print one line "RESULT {json}" when they succeed. */
export function parseResultLine(stdout) {
  const line = stdout.split(/\r?\n/).find((text) => text.startsWith('RESULT '));
  return line ? JSON.parse(line.slice('RESULT '.length)) : null;
}

/** Test seam only: tests may replace spawn with a tiny local child. Production never changes it. */
export const pythonProcess = { spawn };

function runPython(python, args, cwd, extraEnv = {}, input = null, signal) {
  return new Promise((resolve, reject) => {
    const child = pythonProcess.spawn(python, args, {
      cwd,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', ...extraEnv },
      windowsHide: true,
      signal,
    });
    let stdout = '';
    let stderr = '';
    // Checked TOOL_LOG metadata lines go to this process's stderr live; other stderr is not forwarded
    // here and keeps its existing handling (it may still appear in the failure summary below).
    const toolLogs = createToolLogForwarder();
    child.stdout.on('data', (data) => (stdout += data));
    child.stderr.setEncoding('utf8');
    child.stderr.on('data', (data) => {
      stderr += data;
      toolLogs.push(data);
    });
    child.stdin.on('error', () => {}); // the child may exit before reading everything
    child.stdin.end(input ?? undefined);
    child.once('error', (error) => {
      toolLogs.end();
      reject(signal?.aborted ? signal.reason : new Error(`無法啟動 Python（${python}）：${error.message}`));
    });
    child.once('close', (code) => {
      toolLogs.end();
      if (code === 0) {
        try {
          const result = parseResultLine(stdout);
          if (result) return resolve(result);
        } catch (error) {
          return reject(error);
        }
      }
      // Tool log lines are metadata for the console, never part of an error message.
      const diagnostic = stripToolLogLines(stderr).trim() || stripToolLogLines(stdout).trim();
      const tail = diagnostic.split(/\r?\n/).slice(-3).join(' / ');
      reject(new Error(`${args[1]} 失敗（結束碼 ${code}）：${tail}`));
    });
  });
}

export function runIngest({ python, sttDir, sessionDir, botDb, keepAudio = false }) {
  const args = ['-m', 'stt.ingest_recording', sessionDir, '--db', botDb];
  if (keepAudio) args.push('--keep-audio');
  return runPython(python, args, sttDir);
}

export function runSummary({ python, repoRoot, sessionId, sessionDir, botDb }) {
  const args = ['-m', 'meeting_ai.summarize_session', sessionId, '--db', botDb];
  args.push('--names', path.join(sessionDir, 'manifest.json'));
  return runPython(python, args, repoRoot);
}

/**
 * Summary or transcript of one recording, for one person. Whether they may read it is
 * decided by AuthorizedTranscriptReader asking Discord, not here.
 * Resolves {ok: true, text} or {ok: false, error_code, message}; error_code is one of spec.md's
 * ACCESS_DENIED_USER | PERMISSION_UNVERIFIED | NOT_FOUND.
 */
/**
 * Summarize a text meeting (/meeting end): the meeting and its messages go in as JSON on stdin.
 * Resolves {meeting_id, markdown, decisions, action_items, summarizer}.
 */
export function runTextMeeting({ python, repoRoot, botDb, meeting }) {
  const args = ['-m', 'meeting_ai.summarize_text_meeting', '--db', botDb];
  return runPython(python, args, repoRoot, {}, JSON.stringify(meeting));
}

/** Summarize logged messages in the current channel after checking Discord access. */
export function runChannelSummary({ python, repoRoot, botDb, guildId, channelId }) {
  const args = ['-m', 'meeting_ai.summarize_channel', '--db', botDb, '--guild', guildId, '--channel', channelId];
  return runPython(python, args, repoRoot);
}

/** Answer a private /ask using the Python environment with Discord authorization. */
export function runChannelAsk({ python, repoRoot, botDb, request, signal }) {
  const args = ['-m', 'meeting_ai.ask_channel', '--db', botDb];
  return runPython(python, args, repoRoot, {}, JSON.stringify(request), signal);
}

export function runDmAsk({ python, repoRoot, botDb, request, signal }) {
  return runPython(python, ['-m', 'meeting_ai.ask_dm', '--db', botDb], repoRoot, {}, JSON.stringify(request), signal);
}

export function runSettingsApply({ python, repoRoot, botDb, request, signal }) {
  return runPython(python, ['-m', 'meeting_ai.apply_settings', '--db', botDb], repoRoot, {}, JSON.stringify(request), signal);
}

/** Startup-only synthetic API probe; no Discord/source data enters it. */
export function runToolModeCheck({ readerPython, repoRoot }) {
  return runPython(readerPython, ['-m', 'meeting_ai.check_ptc', '--startup'], repoRoot);
}

/** Trusted transport/storage bridge; never registered as an AI tool. */
export function runStorage({ python, repoRoot, botDb, operation, request = {} }) {
  return runPython(python, ['-m', 'team_storage.cli', '--db', botDb, operation], repoRoot, {}, JSON.stringify(request));
}

/** /ai (test): run ai_demo in bot mode; resolves its RESULT object ({ok, …} or {ok: false, error_code, message}). */
export function runAiDemo({ python, repoRoot, botDb, recordingsDir, args, input = null }) {
  return runPython(python, ['-m', 'ai_demo', '--bot', '--db', botDb, '--recordings', recordingsDir, ...args], repoRoot, {}, input);
}

export function runShow({ python, repoRoot, botDb, token, sessionId, memberId, guildId, what }) {
  const args = ['-m', 'meeting_ai.show_session', sessionId, '--member', memberId, '--guild-id', guildId];
  args.push('--what', what, '--db', botDb);
  return runPython(python, args, repoRoot, { VOICE_BOT_TOKEN: token });
}
