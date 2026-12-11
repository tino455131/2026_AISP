"""Content-free source authorization contract shared by trusted Python adapters.

Grants are point-in-time observations, never reusable model arguments or ACL overrides.
The Node delivery adapter implements the same decision/error/result shape.
"""
from dataclasses import dataclass
from enum import StrEnum
from .common import identity


class Decision(StrEnum):
    ALLOW = 'allow'
    DENY = 'deny'
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class SourceRef:
    guild_id: str
    channel_id: str
    source_id: str

    def __post_init__(self):
        guild, channel = str(self.guild_id), str(self.channel_id)
        if any(not s.isascii() or not s.isdecimal() or int(s) <= 0 for s in (guild,channel)):
            raise ValueError('Invalid source identity')
        if self.source_id != identity(identity('guild',guild),'channel',channel):
            raise ValueError('Source identity is not guild-bound')
        object.__setattr__(self,'guild_id',guild)
        object.__setattr__(self,'channel_id',channel)

    @classmethod
    def channel(cls,guild_id,channel_id):
        guild,channel = str(guild_id),str(channel_id)
        return cls(guild,channel,identity(identity('guild',guild),'channel',channel))


@dataclass(frozen=True)
class SourceAccessResult:
    decision: str
    error_code: str | None = None
    authorized_source_ids: tuple[str,...] = ()

    def __post_init__(self):
        if (isinstance(self.authorized_source_ids,(str,bytes))
                or any(not isinstance(s,str) or not s for s in self.authorized_source_ids)):
            raise ValueError('Invalid authorized source set')
        object.__setattr__(self,'authorized_source_ids',tuple(sorted(set(self.authorized_source_ids))))
        if self.decision not in {d.value for d in Decision}:
            raise ValueError('Invalid access decision')
        if self.decision == Decision.ALLOW:
            if self.error_code is not None or not self.authorized_source_ids:
                raise ValueError('Allow requires a complete source set')
        elif self.authorized_source_ids or not self.error_code:
            raise ValueError('Denied/unknown results cannot disclose partial source sets')
        elif (self.decision == Decision.UNKNOWN and self.error_code != 'PERMISSION_UNVERIFIED') or (
                self.decision == Decision.DENY and self.error_code not in {'ACCESS_DENIED_USER','SOURCE_UNAVAILABLE_BOT','INVALID_EVIDENCE'}):
            raise ValueError('Decision/error mismatch')

    def require(self,expected_source_ids):
        from .common import StorageError
        if self.decision != Decision.ALLOW:
            raise StorageError(self.error_code)
        if set(expected_source_ids) != set(self.authorized_source_ids):
            raise StorageError('PERMISSION_UNVERIFIED')
