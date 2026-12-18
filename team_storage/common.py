"""Shared identities, timestamps and domain errors; no storage or network side effects."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import uuid
from enum import StrEnum


class ErrorCode(StrEnum):
    """Shared execution-boundary codes; domain APIs may define additional codes."""
    INVALID_ARGUMENT = 'INVALID_ARGUMENT'
    ROLE_REQUIRED = 'ROLE_REQUIRED'
    VERSION_CONFLICT = 'VERSION_CONFLICT'
    STALE_JOB = 'STALE_JOB'
    INVALID_EVIDENCE = 'INVALID_EVIDENCE'
    CONFIRMATION_REQUIRED = 'CONFIRMATION_REQUIRED'
    SETTINGS_DRAFT_STALE = 'SETTINGS_DRAFT_STALE'
    TOOL_NOT_AVAILABLE = 'TOOL_NOT_AVAILABLE'
    ACCESS_DENIED_USER = 'ACCESS_DENIED_USER'
    SOURCE_UNAVAILABLE_BOT = 'SOURCE_UNAVAILABLE_BOT'
    PERMISSION_UNVERIFIED = 'PERMISSION_UNVERIFIED'
    PTC_UNSUPPORTED = 'PTC_UNSUPPORTED'
    PTC_UNVERIFIED = 'PTC_UNVERIFIED'
    PTC_PROTOCOL_ERROR = 'PTC_PROTOCOL_ERROR'

def utc(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        try: value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError as exc: raise StorageError('INVALID_ARGUMENT','Invalid timestamp') from exc
    if not isinstance(value,datetime) or value.tzinfo is None:
        raise StorageError('INVALID_ARGUMENT','Timezone-aware timestamp required')
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')

def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()

def identity(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, canonical(list(parts))))

class StorageError(ValueError):
    def __init__(self, code, message='Storage operation refused'):
        self.error_code = code
        super().__init__(message)


async def settle(*awaitables):
    """Run INDEPENDENT checks concurrently; return every outcome in argument order (a raised ``Exception`` comes back as
    the object, so the caller applies its own failure priority). Nothing is left running: if the caller is cancelled or
    timed out, every child is cancelled and awaited before this raises, and cancellation is never swallowed."""
    tasks = [asyncio.ensure_future(item) for item in awaitables]
    if not tasks:
        return []
    try:
        await asyncio.wait(tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    outcomes = []
    for task in tasks:
        problem = task.exception()          # a child that was cancelled from outside raises CancelledError here
        if problem is not None and not isinstance(problem, Exception):
            raise problem
        outcomes.append(problem if problem is not None else task.result())
    return outcomes
