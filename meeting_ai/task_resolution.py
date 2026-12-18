"""Pure field resolution, not task intent, membership authorization or a model tool.

The trusted caller supplies a complete roster, a confirmed settings projection and
an aware reference instant. No clock, DB, network or environment is consulted.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import re
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise ValueError('INVALID_CONTEXT')
    return value


def _text(value, limit=200):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('INVALID_INPUT')
    return unicodedata.normalize('NFC', value).strip()


def _instant(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('INVALID_REFERENCE_TIME')
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise ValueError('INVALID_REFERENCE_TIME') from None


def _utc(value):
    return _instant(value).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


@lru_cache(maxsize=1)
def _zone_names():
    # Exact IANA keys also prevent case-insensitive filesystem aliasing on Windows.
    return frozenset(available_timezones()) - {'localtime', 'posixrules', 'Factory'}


@dataclass(frozen=True)
class Member:
    user_id: str
    username: str
    display_name: str
    nickname: str | None = None
    membership_state: str = 'active'
    is_bot: bool = False

    def __post_init__(self):
        _id(self.user_id)
        if not _text(self.username) or not _text(self.display_name):
            raise ValueError('INVALID_CONTEXT')
        if self.nickname is not None:
            _text(self.nickname)
        if self.membership_state not in ('active', 'left') or type(self.is_bot) is not bool:
            raise ValueError('INVALID_CONTEXT')


@dataclass(frozen=True)
class MemberRoster:
    guild_id: str
    members: tuple[Member, ...]
    complete: bool

    def __post_init__(self):
        _id(self.guild_id)
        if not isinstance(self.members, (tuple, list)) or len(self.members) > 10000:
            raise ValueError('INVALID_CONTEXT')
        if any(not isinstance(m, Member) for m in self.members) or type(self.complete) is not bool:
            raise ValueError('INVALID_CONTEXT')
        if len({m.user_id for m in self.members}) != len(self.members):
            raise ValueError('INVALID_CONTEXT')
        object.__setattr__(self, 'members', tuple(self.members))


@dataclass(frozen=True)
class ConfirmedTimezone:
    """Backend projection of a confirmed settings row; this object is NOT proof.

    Never accept it as a model tool argument or as authorization for a task write.
    The production adapter must obtain it from the current confirmed DB version.
    """
    guild_id: str
    name: str
    settings_version: int

    def __post_init__(self):
        _id(self.guild_id)
        if not _text(self.name, 128) or type(self.settings_version) is not int or self.settings_version < 1:
            raise ValueError('INVALID_CONTEXT')


@dataclass(frozen=True)
class OwnerChoice:
    user_id: str
    display_name: str


@dataclass(frozen=True)
class OwnerResolution:
    status: str
    reason_code: str | None = None
    owner_user_id: str | None = None
    candidates: tuple[OwnerChoice, ...] = ()
    more_candidates: bool = False


MENTION = re.compile(r'<@!?([1-9][0-9]*)>')


def owner_lookup(reference: str):
    """What ``resolve_owner`` needs to know about the guild for this reference (the SAME rules, one definition):
    ``None``  - nothing (empty or @everyone/@here: decided before any member is looked at);
    ``<id>``  - exactly that one member (a strict ``<@id>`` mention matches by ID only, never by alias);
    ``'*'``   - the whole roster (name, bare number or alias: uniqueness can only be proven over everybody)."""
    reference = _text(reference)
    if not reference or reference.casefold() in ('@everyone', '@here'):
        return None
    mention = MENTION.fullmatch(reference)
    return mention[1] if mention else '*'


def resolve_owner(reference: str, roster: MemberRoster) -> OwnerResolution:
    """Exact mention/ID or exact casefolded alias; never fuzzy-match or rank users."""
    reference = _text(reference)
    if not isinstance(roster, MemberRoster):
        raise ValueError('INVALID_CONTEXT')
    if not roster.complete:
        return OwnerResolution('needs_clarification', 'ROSTER_UNVERIFIED')
    if not reference:
        return OwnerResolution('needs_clarification', 'OWNER_REQUIRED')
    if reference.casefold() in ('@everyone', '@here'):
        return OwnerResolution('needs_clarification', 'OWNER_NOT_SINGLE_USER')
    eligible = [m for m in roster.members if m.membership_state == 'active' and not m.is_bot]
    mention = MENTION.fullmatch(reference)
    numeric = reference.removeprefix('@')
    user_id = mention[1] if mention else numeric if re.fullmatch(r'[0-9]+', numeric) else None
    if mention:
        matches = [m for m in eligible if m.user_id == user_id]
    elif user_id:
        matches = [m for m in eligible if m.user_id == user_id or numeric in {
            _text(alias) for alias in (m.username, m.display_name, m.nickname) if alias is not None
        }]
    else:
        name = reference.removeprefix('@').casefold()
        if not name:
            return OwnerResolution('needs_clarification', 'OWNER_REQUIRED')
        matches = [m for m in eligible if name in {
            _text(alias).casefold() for alias in (m.username, m.display_name, m.nickname) if alias is not None
        }]
    alias_only = user_id is not None and not mention and all(m.user_id != user_id for m in matches)
    if len(matches) == 1 and not alias_only:
        return OwnerResolution('resolved', owner_user_id=matches[0].user_id)
    if not matches:
        return OwnerResolution('needs_clarification', 'OWNER_NOT_FOUND')
    matches.sort(key=lambda m: int(m.user_id))
    return OwnerResolution('needs_clarification', 'OWNER_AMBIGUOUS', candidates=tuple(
        OwnerChoice(m.user_id, m.display_name) for m in matches[:10]), more_candidates=len(matches) > 10)


@dataclass(frozen=True)
class DeadlineChoice:
    due_at: str
    local_due_at: str


@dataclass(frozen=True)
class DeadlineResolution:
    status: str
    reason_code: str | None = None
    due_at: str | None = None
    local_due_at: str | None = None
    timezone: str | None = None
    settings_version: int | None = None
    reference_at: str | None = None
    basis: str | None = None
    candidates: tuple[DeadlineChoice, ...] = ()


# The live bot never parses natural-language dates: the model's normalized local value (``YYYY-MM-DD HH:MM[:SS]`` in the
# confirmed project zone, or an RFC 3339 instant with an offset) is the ONLY accepted deadline form. This is a schema
# check of a structured value, not a language gate.
LOCAL_STRUCTURED = re.compile(r'([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?')


def _local_wall(text):
    """Structured local wall time -> naive datetime, else ValueError with a stable code."""
    match = LOCAL_STRUCTURED.fullmatch(text)
    if not match:
        raise ValueError('UNSUPPORTED_DATE_FORMAT')
    try:
        return datetime(int(match[1]), int(match[2]), int(match[3]), int(match[4]), int(match[5]), int(match[6] or 0))
    except ValueError:
        raise ValueError('INVALID_DATE') from None


def resolve_deadline(text: str, *, settings: ConfirmedTimezone | None, now: datetime) -> DeadlineResolution:
    """Resolve documented date/time forms; DST gaps/folds never pick a silent default."""
    text = _text(text)
    reference = _instant(now)
    if settings is not None and not isinstance(settings, ConfirmedTimezone):
        raise ValueError('INVALID_CONTEXT')
    metadata = {'reference_at': _utc(reference)}
    if settings is None:
        return DeadlineResolution('needs_clarification', 'TIMEZONE_REQUIRED', **metadata)
    metadata.update(timezone=settings.name, settings_version=settings.settings_version)
    try:
        if settings.name not in _zone_names():
            raise ValueError('UNKNOWN_ZONE')
        zone = ZoneInfo(settings.name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return DeadlineResolution('needs_clarification', 'TIMEZONE_INVALID', **metadata)
    if not text:
        return DeadlineResolution('needs_clarification', 'DEADLINE_REQUIRED', **metadata)
    # Explicit ISO offsets identify an instant, independent of the project zone.
    # Always display the converted project local time as well; never strip its offset.
    aware = re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', text)
    try:
        if aware:
            if text.endswith('-00:00'):
                raise ValueError('UNKNOWN_OFFSET')
            instant = datetime.fromisoformat(text.replace('Z', '+00:00')).astimezone(timezone.utc)
            basis = 'explicit_offset'
        else:
            wall, basis = _local_wall(text), 'absolute_local'
            instants = set()
            for fold in (0, 1):
                candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                    instants.add(candidate)
            if not instants:
                raise ValueError('NONEXISTENT_LOCAL_TIME')
            if len(instants) > 1:
                future = sorted(i for i in instants if i > reference)
                if not future:
                    raise ValueError('DEADLINE_NOT_FUTURE')
                return DeadlineResolution('needs_clarification', 'AMBIGUOUS_LOCAL_TIME', basis=basis,
                    candidates=tuple(DeadlineChoice(_utc(i), i.astimezone(zone).isoformat(timespec='seconds'))
                                     for i in future), **metadata)
            instant = next(iter(instants))
        if instant <= reference:
            raise ValueError('DEADLINE_NOT_FUTURE')
        return DeadlineResolution('resolved', due_at=_utc(instant),
            local_due_at=instant.astimezone(zone).isoformat(timespec='seconds'), basis=basis, **metadata)
    except (ValueError, OverflowError) as exc:
        known = {'INVALID_DATE', 'INVALID_TIME', 'TIME_REQUIRED', 'AM_PM_REQUIRED', 'AMBIGUOUS_TIME',
            'DATE_REQUIRED', 'AMBIGUOUS_DATE', 'UNSUPPORTED_DATE_FORMAT', 'UNSUPPORTED_TIME_FORMAT',
            'NONEXISTENT_LOCAL_TIME', 'DEADLINE_NOT_FUTURE', 'UNKNOWN_OFFSET'}
        code = str(exc) if str(exc) in known else 'INVALID_DEADLINE'
        return DeadlineResolution('needs_clarification', code, **metadata)


@dataclass(frozen=True)
class TaskFieldResolution:
    status: str
    owner: OwnerResolution
    deadline: DeadlineResolution
    guild_id: str


def resolve_task_fields(owner_reference: str, deadline_text: str, *, roster: MemberRoster,
                        settings: ConfirmedTimezone | None, now: datetime) -> TaskFieldResolution:
    """Partial field resolution only. A resolved result never authorizes assign_task."""
    if not isinstance(roster, MemberRoster) or (settings is not None and (
            not isinstance(settings, ConfirmedTimezone) or settings.guild_id != roster.guild_id)):
        raise ValueError('INVALID_CONTEXT')
    owner = resolve_owner(owner_reference, roster)
    deadline = resolve_deadline(deadline_text, settings=settings, now=now)
    status = 'resolved' if owner.status == deadline.status == 'resolved' else 'needs_clarification'
    return TaskFieldResolution(status, owner, deadline, roster.guild_id)
