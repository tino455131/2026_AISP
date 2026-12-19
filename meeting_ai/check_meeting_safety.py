"""Offline integration checks for the P27 review findings (replay, in-flight epoch/meeting pins, unconfirmed outcomes, sealed ledger).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_meeting_safety

Same real path and fixtures as ``check_text_meeting`` (real ``_answer_request``, ``meetings`` / ``operation_requests`` tables, real
``authorize_sources`` over boolean probes); the only "language understanding" is the SCRIPTED model's native tool choice. Nothing
here reads or judges wording. No network, no key. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from team_storage import TeamStore, meetings
from team_storage.common import StorageError, digest
from . import ask_channel, meeting_runtime
from .check_task_foundation import BOT
from .check_task_semantic import why
from .check_text_meeting import (Access, GUILD, LEADER, MEMBER, END, START, TEXT, MeetingRig, real_acl, scope_for, turn)

CHANGED = TEXT['changed'].format(place='頻道')


async def saved_qa_reply_never_lets_a_later_model_pick_mutate_a_meeting(r):
    q = await turn(r, 'q', [])                                  # a plain QA answer is saved for this event
    r.plan['q'] = [START]
    r.names = []
    await r.answer(q.req)                                       # the same event again, the model would now pick start
    direct = meetings.control(r.store, scope_for(r, q.mid), 'start', message_id=q.mid, source_kind='text_channel')
    return why('start_text_meeting' not in r.names and not r.meetings() and not r.ledger()
               and direct['outcome'] == 'answered' and direct['replayed'] is False, r.names, direct['outcome'])


async def saved_meeting_receipt_replays_before_any_model_call_and_never_becomes_a_task(r):
    s = await turn(r, 'a', [START])
    calls = r.creates
    r.plan['a'] = [('assign_task', '{}')]                       # a model that would now turn the same event into a task
    again = await r.answer(s.req)
    ok_replay = (r.creates == calls and again.get('text') == s.text and len(r.meetings()) == 1 and len(r.ledger()) == 1
                 and all(v == 0 for v in r.side_effects().values()))
    with real_acl(r, Access(user=False)):
        revoked = await r.answer(s.req)                         # a revoked caller gets nothing of the saved receipt
    with real_acl(r, Access(bot=None)):
        unknown = await r.answer(s.req)
    other = await r.answer({**s.req, 'member_id': MEMBER})      # another actor never reads the leader's receipt
    ok_denied = (revoked.get('error_code') == 'ACCESS_DENIED_USER' and 'text' not in revoked
                 and unknown.get('error_code') == 'PERMISSION_UNVERIFIED' and not other.get('ok') and s.text not in str(other)
                 and r.creates == calls and len(r.meetings()) == 1 and len(r.ledger()) == 1)
    return why(ok_replay and ok_denied, again.get('text'), revoked, unknown, other)


async def replayed_noop_receipt_also_needs_no_model(r):
    e = await turn(r, 'e', [END])                               # nothing live: a recorded no-op
    calls = r.creates
    r.plan['e'] = [START]
    again = await r.answer(e.req)
    return why(e.text == TEXT['none_active'].format(place='頻道') and r.creates == calls and again.get('text') == e.text and not r.meetings()
               and len(r.ledger()) == 1, e.text, again.get('text'))


async def leader_epoch_change_in_flight_denies_and_writes_nothing(r):
    real = r.create

    async def flip(**kw):
        if not getattr(flip, 'done', False):
            flip.done = True
            r.store.configure_team(GUILD, MEMBER)               # version += 2 while the model is thinking: A -> B -> A
            r.store.configure_team(GUILD, LEADER)
        return await real(**kw)
    r.create = flip
    s = await turn(r, 'a', [START])
    return why(s.result.get('ok') is True and s.text == CHANGED and not r.meetings() and not r.ledger(), s.result)


async def meeting_swapped_during_the_model_is_never_closed_by_an_older_pin(r):
    a = await turn(r, 'a', [START])
    a_end, b_start = r.message(LEADER, 'x'), r.message(LEADER, 'y')
    end_mid = r.message(LEADER, f'<@{BOT}> end')                # our request's own event: newer than b_start, pinned to A
    real = r.create

    async def swap(**kw):
        if not getattr(swap, 'done', False):
            swap.done = True                                    # A ends and B starts (its start id precedes our end) meanwhile
            meetings.control(r.store, scope_for(r, a_end), 'end', message_id=a_end, source_kind='text_channel')
            meetings.control(r.store, scope_for(r, b_start), 'start', message_id=b_start, source_kind='text_channel')
        return await real(**kw)
    r.create = swap
    e = await turn(r, 'end', [END], mid=end_mid, post=False)
    rows = sorted(r.meetings(), key=lambda m: int(m['start_message_id']))     # same-millisecond starts: order numerically, not by UUID
    return why(e.text == CHANGED and len(rows) == 2 and rows[1]['state'] == 'active' and rows[1]['start_message_id'] == b_start
               and rows[1]['version'] == 1 and rows[0]['state'] == 'ended' and a.mid == rows[0]['start_message_id']
               and len(r.ledger()) == 3,                        # start A, end A, start B; our own end left no record
               e.text, [(m['state'], m['version']) for m in rows], len(r.ledger()))


async def older_start_after_a_recorded_noop_end_stays_stale(r):
    old_start = r.message(LEADER, 'older start')
    e = await turn(r, 'e', [END])                               # no live meeting: recorded no-op
    late = meetings.control(r.store, scope_for(r, old_start), 'start', message_id=old_start, source_kind='text_channel')
    return why(e.text == TEXT['none_active'].format(place='頻道') and late['outcome'] == 'stale' and not r.meetings(), late['outcome'])


async def duplicate_noop_controls_record_exactly_one_operation(r):
    e = r.message(LEADER, 'end')
    scope = scope_for(r, e)
    got = await asyncio.gather(*[asyncio.to_thread(meetings.control, r.store, scope, 'end', message_id=e, source_kind='text_channel')
                                 for _ in range(6)])
    return why({g['outcome'] for g in got} == {'none_active'} and len(r.ledger()) == 1 and not r.meetings(), [g['outcome'] for g in got])


async def failure_after_the_commit_is_unconfirmed_never_a_retry(r):
    def broken(*a, **k):
        raise StorageError('HISTORY_CHANGED')

    def crash(*a, **k):
        raise RuntimeError('boom')
    seen = []
    with mock.patch.object(TeamStore, 'prepare_reply', broken):
        seen.append((await turn(r, 'a', [START], ack=False)).result)
    with mock.patch.object(TeamStore, 'prepare_reply', crash):
        seen.append((await turn(r, 'b', [END], ack=False)).result)
    saved = r.meetings()
    ok = all(x.get('ok') is False and x.get('error_code') == ask_channel.MEETING_OUTCOME_UNCONFIRMED for x in seen)
    with mock.patch.object(TeamStore, 'prepare_reply', broken):          # the receipt is replayed: still unconfirmed, still no model
        third = await turn(r, 'c', [START], ack=False)
        calls = r.creates
        again = await r.answer(third.req)
    node = (Path(__file__).resolve().parents[1] / 'voice_bot' / 'src' / 'mention_chat.js').read_text(encoding='utf-8')
    return why(ok and len(saved) == 1 and saved[0]['state'] == 'ended' and again.get('error_code') == ask_channel.MEETING_OUTCOME_UNCONFIRMED
               and third.result.get('error_code') == ask_channel.MEETING_OUTCOME_UNCONFIRMED
               and 'MEETING_OUTCOME_UNCONFIRMED:' in node and r.creates == calls, seen, again)


async def typed_refusal_before_the_write_keeps_its_own_code(r):
    with real_acl(r, Access(user=False)):
        s = await turn(r, 'a', [START])
    return why(s.result.get('error_code') == 'ACCESS_DENIED_USER' and not r.meetings() and not r.ledger(), s.result)


async def ledger_seal_is_keyed_and_a_forged_receipt_never_replays(r):
    s = await turn(r, 'a', [START])
    row = r.ledger()[0]
    body = {k: v for k, v in json.loads(row['result_json']).items() if k != 'seal'}
    body['outcome'] = 'ended'
    forged = json.dumps({**body, 'seal': digest(body)})            # a plain (unkeyed) digest is not a valid seal
    with r.store.connection(write=True) as c:
        c.execute('UPDATE operation_requests SET result_json=? WHERE id=?', (forged, row['id']))
    again = await r.answer(s.req)
    return why(again.get('ok') is False and again.get('error_code') == 'VERSION_CONFLICT', again)


async def future_inputs_need_both_boundaries_intact_but_a_live_meeting_is_never_trapped(r):
    from team_storage.access_policy import SourceAccessResult
    s = await turn(r, 'a', [START])
    with r.store.connection(write=True) as c:                      # the START message is edited while the meeting is live
        c.execute('UPDATE messages SET edited_at=? WHERE message_id=?', (r.store.now(), int(s.mid)))
    e = await turn(r, 'b', [END])
    grant = SourceAccessResult('allow', None, (r.world.source,))
    meeting_id = r.meetings()[0]['id']
    try:
        meetings.meeting_inputs(r.store, scope_for(r, r.world.snowflake()), grant, meeting_id)
        refused = None
    except StorageError as exc:
        refused = str(exc.error_code)
    return why('已結束' in e.text and r.meetings()[0]['state'] == 'ended' and refused == 'INVALID_EVIDENCE', e.text, refused)


def static_contract_pins_are_mandatory_and_signature_is_unchanged():
    import inspect
    params = set(inspect.signature(meetings.control).parameters)
    try:
        meeting_runtime.MeetingControl(None, None, None, message_id='1', source_kind='text_channel', pins=None)
        mandatory = False
    except StorageError:
        mandatory = True
    return why(params == {'store', 'scope', 'action', 'message_id', 'source_kind', 'parent_channel_id'} and mandatory, params, mandatory)


SCENARIOS = (
    ('saved_qa_reply_blocks_meeting_mutation', saved_qa_reply_never_lets_a_later_model_pick_mutate_a_meeting),
    ('saved_meeting_receipt_replays_before_model_and_never_becomes_a_task', saved_meeting_receipt_replays_before_any_model_call_and_never_becomes_a_task),
    ('saved_noop_receipt_replays_without_model', replayed_noop_receipt_also_needs_no_model),
    ('leader_epoch_change_in_flight_writes_nothing', leader_epoch_change_in_flight_denies_and_writes_nothing),
    ('meeting_swapped_in_flight_is_not_closed', meeting_swapped_during_the_model_is_never_closed_by_an_older_pin),
    ('older_start_after_noop_end_is_stale', older_start_after_a_recorded_noop_end_stays_stale),
    ('duplicate_noop_controls_one_operation', duplicate_noop_controls_record_exactly_one_operation),
    ('failure_after_commit_is_unconfirmed', failure_after_the_commit_is_unconfirmed_never_a_retry),
    ('typed_refusal_keeps_its_code', typed_refusal_before_the_write_keeps_its_own_code),
    ('ledger_seal_is_keyed', ledger_seal_is_keyed_and_a_forged_receipt_never_replays),
    ('future_inputs_validate_boundaries_live_meeting_not_trapped', future_inputs_need_both_boundaries_intact_but_a_live_meeting_is_never_trapped),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('static_pins_mandatory_signature_unchanged', static_contract_pins_are_mandatory_and_signature_is_unchanged())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True, default=str)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
