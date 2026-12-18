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


NUM = r'[0-9零〇一二兩两三四五六七八九十]+'
CLOCK = re.compile(rf'(?P<period>凌晨|上午|中午|下午|晚上)?\s*(?P<h>{NUM})'
    rf'(?:(?:[:：])(?P<m>[0-9]{{2}})(?:[:：](?P<s>[0-9]{{2}}))?'
    rf'|[點点時时](?:(?P<minute>{NUM})分)?(?P<half>半)?(?:(?P<second>{NUM})秒)?)')
DAYS = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6}
DIGITS = {'零': 0, '〇': 0, '一': 1, '二': 2, '兩': 2, '两': 2, '三': 3, '四': 4,
          '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _number(value):
    if re.fullmatch(r'[0-9]{1,2}', value):
        return int(value)
    if value in DIGITS:
        return DIGITS[value]
    match = re.fullmatch(r'([一二兩两三四五])?十([一二三四五六七八九])?', value)
    if match:
        return DIGITS.get(match[1], 1) * 10 + DIGITS.get(match[2], 0)
    raise ValueError('UNSUPPORTED_TIME_FORMAT')


def _clock(text):
    match = CLOCK.fullmatch(text)
    if not match:
        raise ValueError('UNSUPPORTED_TIME_FORMAT')
    hour = _number(match['h'])
    if match['m'] is not None:
        if not re.fullmatch(r'[0-9]{1,2}', match['h']):
            raise ValueError('UNSUPPORTED_TIME_FORMAT')
        if not match['period'] and len(match['h']) != 2:
            raise ValueError('AM_PM_REQUIRED' if 1 <= hour <= 12 else 'UNSUPPORTED_TIME_FORMAT')
    minute = int(match['m']) if match['m'] is not None else _number(match['minute']) if match['minute'] else 0
    second = int(match['s']) if match['s'] is not None else _number(match['second']) if match['second'] else 0
    if match['half']:
        if match['minute']:
            raise ValueError('AMBIGUOUS_TIME')
        minute = 30
    if not 0 <= hour <= 23 or not 0 <= minute <= 59 or not 0 <= second <= 59:
        raise ValueError('INVALID_TIME')
    period = match['period']
    if period == '凌晨':
        if hour not in (0, 1, 2, 3, 4, 5, 12):
            raise ValueError('AMBIGUOUS_TIME')
        hour %= 12
    elif period == '上午':
        if hour == 12:
            raise ValueError('AMBIGUOUS_TIME')
        if not 1 <= hour <= 11:
            raise ValueError('INVALID_TIME')
    elif period == '中午':
        if hour != 12:
            raise ValueError('AMBIGUOUS_TIME')
    elif period == '晚上':
        if not (6 <= hour <= 11 or 18 <= hour <= 23):
            raise ValueError('AMBIGUOUS_TIME')
        if hour < 12:
            hour += 12
    elif period == '下午':
        if hour == 0:
            raise ValueError('AMBIGUOUS_TIME')
        if hour < 12:
            hour += 12
    elif match['m'] is None and 1 <= hour <= 12:
        raise ValueError('AM_PM_REQUIRED')
    return hour, minute, second


def _local_parts(text, today):
    # Year is explicit: no hidden current-year or locale-dependent MM/DD inference.
    absolute = re.fullmatch(r'([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})(?:[ T]+(.*))?', text)
    chinese = re.fullmatch(r'([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日(?:\s*(.*))?', text)
    if absolute or chinese:
        match = absolute or chinese
        try:
            day = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            raise ValueError('INVALID_DATE') from None
        return day, (match[4] or '').strip(), 'absolute_local'
    relative = re.fullmatch(r'(今天|明天|後天|后天)\s*(.*)', text)
    if relative:
        offset = {'今天': 0, '明天': 1, '後天': 2, '后天': 2}[relative[1]]
        return today + timedelta(days=offset), relative[2].strip(), 'relative_day'
    week = re.fullmatch(r'(本週|這週|下週|本周|这周|下周)([一二三四五六日天])\s*(.*)', text)
    if week:
        monday = today - timedelta(days=today.weekday())
        offset = 7 if week[1] in ('下週', '下周') else 0
        # A Sunday-first calendar differs by a week in these next-week cases.
        # The team has not confirmed a week-start preference: ask for the date.
        if offset and ((DAYS[week[2]] == 6 and today.weekday() != 6)
                       or (DAYS[week[2]] != 6 and today.weekday() == 6)):
            raise ValueError('AMBIGUOUS_DATE')
        return monday + timedelta(days=offset + DAYS[week[2]]), week[3].strip(), 'calendar_week'
    if re.search(r'星期|禮拜|礼拜|週|周|月底|月末|下個月|下个月', text):
        raise ValueError('AMBIGUOUS_DATE')
    if CLOCK.fullmatch(text):
        raise ValueError('DATE_REQUIRED')
    raise ValueError('UNSUPPORTED_DATE_FORMAT')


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
            day, clock, basis = _local_parts(text, reference.astimezone(zone).date())
            if not clock:
                raise ValueError('TIME_REQUIRED')
            clock = re.sub(r'\s*(?:之前|以前|前)$', '', clock).strip()
            if not clock:
                raise ValueError('TIME_REQUIRED')
            wall = datetime.combine(day, datetime.min.time())
            hour, minute, second = _clock(clock)
            wall = wall.replace(hour=hour, minute=minute, second=second)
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
