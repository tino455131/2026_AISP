"""Offline P15 examples and JSON stdin adapter. No DB/API/key/Bot is used."""
import argparse
from dataclasses import asdict
from datetime import datetime
import json
import math
import sys

from .task_resolution import Member, MemberRoster, ConfirmedTimezone, resolve_task_fields


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('DUPLICATE_KEY')
        value[key] = item
    return value


def _nonfinite(_):
    raise ValueError('INVALID_NUMBER')


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('INVALID_NUMBER')
    return result


def from_payload(value):
    """Local synthetic input only. This adapter is NOT installed as a bot endpoint."""
    keys = {'guild_id', 'members', 'roster_complete', 'settings', 'now', 'owner_reference', 'deadline_text'}
    if not isinstance(value, dict) or set(value) != keys or not isinstance(value['members'], list):
        raise ValueError('INVALID_INPUT')
    roster = MemberRoster(value['guild_id'], tuple(Member(**row) for row in value['members']), value['roster_complete'])
    settings = None if value['settings'] is None else ConfirmedTimezone(**value['settings'])
    if not isinstance(value['now'], str):
        raise ValueError('INVALID_INPUT')
    return resolve_task_fields(value['owner_reference'], value['deadline_text'], roster=roster,
        settings=settings, now=datetime.fromisoformat(value['now'].replace('Z', '+00:00')))


def fixture():
    return {'guild_id': '10', 'members': [
        {'user_id': '31', 'username': 'alice', 'display_name': '小明', 'nickname': '前端'},
        {'user_id': '32', 'username': 'bob', 'display_name': '小華', 'nickname': '後端'},
        {'user_id': '33', 'username': 'charlie', 'display_name': '小明'},
        {'user_id': '34', 'username': 'former', 'display_name': '離隊者', 'membership_state': 'left'},
        {'user_id': '99', 'username': 'bot', 'display_name': 'Bot', 'is_bot': True}],
        'roster_complete': True, 'settings': {'guild_id': '10', 'name': 'Asia/Taipei', 'settings_version': 1},
        'now': '2026-12-09T18:00:00Z', 'owner_reference': '<@31>', 'deadline_text': '2026-12-11 15:00'}


CASES = ('resolved', 'duplicate_owner', 'missing_time', 'ambiguous_date', 'missing_timezone', 'dst_gap', 'dst_fold')


def case_payload(name):
    value = fixture()
    if name == 'duplicate_owner':
        value['owner_reference'] = '小明'
    elif name == 'missing_time':
        value['deadline_text'] = '2026-12-11'                 # a date without a time is never completed
    elif name == 'ambiguous_date':
        value['deadline_text'] = '星期五下午三點'               # natural-language wording is never parsed (the model normalizes)
    elif name == 'missing_timezone':
        value['settings'] = None
    elif name in ('dst_gap', 'dst_fold'):
        value['settings']['name'] = 'America/New_York'
        value['deadline_text'] = '2027-03-14 02:30' if name == 'dst_gap' else '2027-11-07 01:30'
    elif name != 'resolved':
        raise ValueError('INVALID_CASE')
    return value


def walkthrough():
    results = {name: from_payload(case_payload(name)) for name in CASES}
    success = results['resolved']
    local = from_payload({**fixture(), 'deadline_text': '2026-12-11 15:00'})
    week = from_payload({**fixture(), 'deadline_text': '下週五15:00'})        # wording: refused, never a calendar guess
    alias = from_payload({**fixture(), 'owner_reference': '後端'})
    left = from_payload({**fixture(), 'owner_reference': '<@34>'})
    bot = from_payload({**fixture(), 'owner_reference': '<@99>'})
    unknown = from_payload({**fixture(), 'roster_complete': False})
    explicit = from_payload({**case_payload('dst_fold'), 'deadline_text': '2027-11-07T01:30:00-05:00'})
    facts = {
        'exact_mention': success.owner.owner_user_id == '31',
        'unique_nickname': alias.owner.owner_user_id == '32',
        'duplicate_name_needs_choice': results['duplicate_owner'].owner.reason_code == 'OWNER_AMBIGUOUS'
            and {c.user_id for c in results['duplicate_owner'].owner.candidates} == {'31', '33'},
        'structured_local_uses_project_zone': success.deadline.due_at == '2026-12-11T07:00:00.000Z',
        'absolute_local_to_utc': local.deadline.due_at == '2026-12-11T07:00:00.000Z',
        'natural_language_week_is_never_parsed': week.deadline.status == 'needs_clarification' and week.deadline.due_at is None,
        'missing_time_not_guessed': results['missing_time'].deadline.status == 'needs_clarification'
            and results['missing_time'].deadline.due_at is None,
        'natural_language_weekday_is_never_parsed': results['ambiguous_date'].deadline.status == 'needs_clarification'
            and results['ambiguous_date'].deadline.due_at is None,
        'timezone_required': results['missing_timezone'].deadline.reason_code == 'TIMEZONE_REQUIRED',
        'dst_gap_not_shifted': results['dst_gap'].deadline.reason_code == 'NONEXISTENT_LOCAL_TIME',
        'dst_fold_requires_choice': results['dst_fold'].deadline.reason_code == 'AMBIGUOUS_LOCAL_TIME'
            and len(results['dst_fold'].deadline.candidates) == 2 and results['dst_fold'].deadline.due_at is None,
        'explicit_offset_disambiguates': explicit.deadline.due_at == '2027-11-07T06:30:00.000Z',
        'former_member_not_selected': left.owner.reason_code == 'OWNER_NOT_FOUND',
        'bot_not_selected': bot.owner.reason_code == 'OWNER_NOT_FOUND',
        'incomplete_roster_not_trusted': unknown.owner.reason_code == 'ROSTER_UNVERIFIED',
        'repeat_is_deterministic': success == from_payload(fixture()),
    }
    return facts


def main():
    # PowerShell pipes use UTF-8 when configured as documented, regardless of ACP.
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8-sig' if stream is sys.stdin else 'utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--case', choices=CASES)
    group.add_argument('--stdin', action='store_true')
    args = parser.parse_args()
    try:
        if args.stdin:
            raw = sys.stdin.read(64001)
            if len(raw) > 64000:
                raise ValueError('INPUT_TOO_LARGE')
            payload = json.loads(raw, object_pairs_hook=_object, parse_constant=_nonfinite, parse_float=_float)
            value = {'ok': True, 'offline': True, 'result': asdict(from_payload(payload))}
        elif args.case:
            value = {'ok': True, 'offline': True, 'case': args.case,
                     'input': case_payload(args.case), 'result': asdict(from_payload(case_payload(args.case)))}
        else:
            facts = walkthrough()
            value = {'ok': all(facts.values()), 'offline': True, 'checks': facts}
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0 if value['ok'] else 1
    except (ValueError, TypeError, OverflowError, RecursionError, OSError):
        print(json.dumps({'ok': False, 'offline': True, 'error_code': 'INVALID_INPUT'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
