"""Content-free tool usage events: one "TOOL_LOG {json}" line on stderr per phase.

Only trusted backend metadata is written: a fresh call ID, the canonical Discord event
key, the registered tool name, the context mode, the result status/error code and the
elapsed time. Never arguments, result data, prompts, user text, names or exception text.
stdout is untouched so the "RESULT {json}" protocol stays intact. A logging failure never
changes tool execution. Set TOOL_USAGE_LOG=0 to turn the lines off.
"""
from datetime import datetime, timezone
import asyncio
import json
import os
import re
import sys
import time
import uuid

from team_storage.common import ErrorCode

PREFIX = 'TOOL_LOG '
VERSION = 1
UNREGISTERED = '<unregistered>'
UNCLASSIFIED = 'UNCLASSIFIED'
STATUSES = frozenset({'completed', 'awaiting_confirmation', 'needs_clarification', 'queued', 'error',
                      'returned', 'cancelled'})
ERROR_CODES = frozenset({str(c) for c in ErrorCode} | {'UPSTREAM_UNAVAILABLE', 'TIMED_OUT', UNCLASSIFIED})
MODES = frozenset({'direct', 'ptc'})
_NAME = re.compile(r'[a-z][a-z0-9_]{0,63}')
_EVENT = re.compile(r'(message|interaction):[1-9][0-9]{0,19}')
_OFF = frozenset({'0', 'false', 'off', 'no'})


def enabled():
    try:
        return os.environ.get('TOOL_USAGE_LOG', '').strip().lower() not in _OFF
    except Exception:
        return True


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _write(record):
    try:
        if not enabled():
            return
        line = PREFIX + json.dumps(record, ensure_ascii=True, separators=(',', ':'), allow_nan=False) + '\n'
        stream = sys.stderr
        if stream is None:
            return
        stream.write(line)
        stream.flush()
    except Exception:
        pass  # a broken or closed sink must never affect the tool call


def error_code_of(exc):
    """Allowlisted code for an exception; never its message."""
    if isinstance(exc, TimeoutError):
        return 'TIMED_OUT'
    try:
        code = str(getattr(exc, 'error_code', None) or '')
    except Exception:
        return UNCLASSIFIED
    return code if code in ERROR_CODES else UNCLASSIFIED


class ToolCallLog:
    """One actual tool invocation attempt: one started event, at most one finished event."""

    def __init__(self, name, context, registered):
        self.call_id = str(uuid.uuid4())
        self.tool = name if registered and isinstance(name, str) and _NAME.fullmatch(name) else UNREGISTERED
        key = getattr(getattr(context, 'execution', None), 'event_key', None)
        self.event_key = key if isinstance(key, str) and _EVENT.fullmatch(key) else None
        mode = getattr(context, 'mode', None)
        self.context_mode = mode if isinstance(mode, str) and mode in MODES else None
        self._started = time.monotonic()
        self._finished = False

    def _record(self, phase):
        return {'v': VERSION, 'phase': phase, 'ts': _utc_now(), 'call_id': self.call_id,
                'event_key': self.event_key, 'tool': self.tool, 'context_mode': self.context_mode}

    def started(self):
        try:
            _write(self._record('started'))
        except Exception:
            pass

    def finished(self, status, error_code=None):
        if self._finished:
            return
        self._finished = True
        try:
            status = status if isinstance(status, str) and status in STATUSES else 'returned'
            code = None
            if status == 'error':
                code = error_code if isinstance(error_code, str) and error_code in ERROR_CODES else UNCLASSIFIED
            record = self._record('finished')
            record.update(status=status, error_code=code,
                          elapsed_ms=max(0, int(round((time.monotonic() - self._started) * 1000))))
            _write(record)
        except Exception:
            pass

    def failed(self, exc):
        """Record an exception leaving the boundary; the caller still re-raises it."""
        if isinstance(exc, Exception) and not isinstance(exc, asyncio.CancelledError):
            self.finished('error', error_code_of(exc))
        else:
            self.finished('cancelled')


class _NoLog:
    def started(self):
        pass

    def finished(self, status, error_code=None):
        pass

    def failed(self, exc):
        pass


def begin(name, context, registered):
    """Start one call log after the execution lock is held. Never raises."""
    try:
        call = ToolCallLog(name, context, registered)
    except Exception:
        return _NoLog()
    call.started()
    return call
