// Tool usage logs from Python children (meeting_ai/tool_logging.py).
// Python writes one "TOOL_LOG {json}" line on stderr per tool call phase. Only lines that pass a
// strict check (exact keys, enums, fixed patterns) are rebuilt from the checked fields and
// printed with console.error; raw stderr is never echoed. Lines are capped at 2 KB.
// The logs are content-free metadata and never go into chat replies or error messages.

export const TOOL_LOG_PREFIX = 'TOOL_LOG ';
export const MAX_TOOL_LOG_LINE = 2048;

const STARTED_KEYS = ['v', 'phase', 'ts', 'call_id', 'event_key', 'tool', 'context_mode'];
const FINISHED_KEYS = [...STARTED_KEYS, 'status', 'error_code', 'elapsed_ms'];
const STATUSES = new Set([
  'completed', 'awaiting_confirmation', 'needs_clarification', 'queued', 'error', 'returned', 'cancelled',
]);
const TS = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
const CALL_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const EVENT_KEY = /^(message|interaction):[1-9][0-9]{0,19}$/;
const TOOL = /^[a-z][a-z0-9_]{0,63}$/;
// Closed list: team_storage.common.ErrorCode plus the boundary's own codes. Maintain it together with
// meeting_ai/tool_logging.py ERROR_CODES (a local, unpublished regression check compares them);
// a line with any other code is dropped whole.
export const ERROR_CODES = new Set([
  'INVALID_ARGUMENT', 'ROLE_REQUIRED', 'VERSION_CONFLICT', 'STALE_JOB', 'INVALID_EVIDENCE',
  'CONFIRMATION_REQUIRED', 'SETTINGS_DRAFT_STALE', 'TOOL_NOT_AVAILABLE', 'ACCESS_DENIED_USER',
  'SOURCE_UNAVAILABLE_BOT', 'PERMISSION_UNVERIFIED', 'PTC_UNSUPPORTED', 'PTC_UNVERIFIED', 'PTC_PROTOCOL_ERROR',
  'UPSTREAM_UNAVAILABLE', 'TIMED_OUT', 'UNCLASSIFIED',
]);
const MAX_ELAPSED_MS = 7 * 24 * 3600 * 1000;

/** Any line mentioning the reserved marker, valid or not; these never appear in diagnostic error tails. */
export function isReservedToolLogLine(line) {
  return line.includes('TOOL_LOG');
}

/** Remove every reserved TOOL_LOG line (even malformed ones) from diagnostic text. */
export function stripToolLogLines(text) {
  return String(text ?? '')
    .split(/\r?\n/)
    .filter((line) => !isReservedToolLogLine(line))
    .join('\n');
}

function sameKeys(record, keys) {
  const actual = Object.keys(record);
  return actual.length === keys.length && keys.every((key) => Object.hasOwn(record, key));
}

/** A checked copy of one tool log line, or null. Never returns any field it did not check. */
export function parseToolLogLine(line) {
  if (typeof line !== 'string' || line.length > MAX_TOOL_LOG_LINE || !line.startsWith(TOOL_LOG_PREFIX)) return null;
  let record;
  try {
    record = JSON.parse(line.slice(TOOL_LOG_PREFIX.length));
  } catch {
    return null;
  }
  if (!record || typeof record !== 'object' || Array.isArray(record)) return null;
  const finished = record.phase === 'finished';
  if (record.phase !== 'started' && !finished) return null;
  if (!sameKeys(record, finished ? FINISHED_KEYS : STARTED_KEYS)) return null;
  if (record.v !== 1) return null;
  if (typeof record.ts !== 'string' || !TS.test(record.ts)) return null;
  if (typeof record.call_id !== 'string' || !CALL_ID.test(record.call_id)) return null;
  if (record.event_key !== null && (typeof record.event_key !== 'string' || !EVENT_KEY.test(record.event_key))) return null;
  if (record.tool !== '<unregistered>' && (typeof record.tool !== 'string' || !TOOL.test(record.tool))) return null;
  if (record.context_mode !== null && record.context_mode !== 'direct' && record.context_mode !== 'ptc') return null;
  const checked = {
    v: 1, phase: record.phase, ts: record.ts, call_id: record.call_id,
    event_key: record.event_key, tool: record.tool, context_mode: record.context_mode,
  };
  if (!finished) return checked;
  if (typeof record.status !== 'string' || !STATUSES.has(record.status)) return null;
  if (record.status === 'error') {
    if (typeof record.error_code !== 'string' || !ERROR_CODES.has(record.error_code)) return null;
  } else if (record.error_code !== null) return null;
  if (!Number.isSafeInteger(record.elapsed_ms) || record.elapsed_ms < 0 || record.elapsed_ms > MAX_ELAPSED_MS) return null;
  return { ...checked, status: record.status, error_code: record.error_code, elapsed_ms: record.elapsed_ms };
}

export function formatToolLog(record) {
  return TOOL_LOG_PREFIX + JSON.stringify(record);
}

/**
 * Feed decoded stderr chunks; each complete valid TOOL_LOG line is printed as soon as its newline
 * arrives (before the child exits). A line longer than 2 KB is dropped up to its next newline.
 */
export function createToolLogForwarder(print = (line) => console.error(line)) {
  let pending = '';
  let dropping = false;
  const handle = (line) => {
    const record = parseToolLogLine(line.endsWith('\r') ? line.slice(0, -1) : line);
    if (!record) return;
    try {
      print(formatToolLog(record));
    } catch {
      // A broken console never changes the Python result.
    }
  };
  return {
    push(chunk) {
      let text = typeof chunk === 'string' ? chunk : String(chunk ?? '');
      while (text.length > 0) {
        const newline = text.indexOf('\n');
        if (newline === -1) {
          if (!dropping) {
            pending += text;
            if (pending.length > MAX_TOOL_LOG_LINE + 1) {
              pending = '';
              dropping = true;
            }
          }
          return;
        }
        const piece = text.slice(0, newline);
        text = text.slice(newline + 1);
        if (dropping) {
          dropping = false;
          pending = '';
          continue;
        }
        const line = pending + piece;
        pending = '';
        if (line.length <= MAX_TOOL_LOG_LINE + 1) handle(line);
      }
    },
    /** A last line without a newline is still checked once. */
    end() {
      const line = dropping ? '' : pending;
      pending = '';
      dropping = false;
      if (line) handle(line);
    },
  };
}
