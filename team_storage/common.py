"""Shared identities, timestamps and domain errors; no storage or network side effects."""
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
