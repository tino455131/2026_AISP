"""P40 / TOOL12 offline walkthrough: the formal leader's read-only "what are our CURRENT settings" DM answer.

Runs the REAL ``answer_dm`` -> ``ask_question`` -> structured ``settings_help(mode=current)`` -> dedicated registry + read service ->
the teammate's REAL empty-argument ``get_team_setting`` module -> storage read -> private outbox (claim / content / begin) on temp
databases with a scripted stub model (one call per turn, no network, no keys, no Discord). Prints only boolean facts.
"""
import argparse, asyncio, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import StorageError, TeamStore
from team_storage.settings_glossary import ORDER
from team_storage import settings_query as sq
from team_storage.access_policy import SourceAccessResult
from team_storage.settings_presentation import LABELS
from team_storage.task_resolution import parse_instant, read_settings_proof
from team_storage.time_display import DisplayClock
from . import ask_channel, ask_dm, settings_help, settings_query_runtime as rt
from .check_context_builder import _Responses, _router, _no_history
from .check_task_resolution_runtime import CHANNEL, DM_CHANNEL, EXAMPLE_SETTINGS, GUILD, LEADER, World
from .check_team_settings import acknowledge
from .settings_contract import SettingsPatch
from .settings_query_tools.get_team_setting import TOOL as MODULE
from .tool_context import ToolContext
from .tools import DEFAULT_REGISTRY, execute_tool_result

BOT, OTHER = '99', '31'
_EVENT = [1000]


def request(text, *, member=LEADER, event=None, **extra):
    if event is None:
        _EVENT[0] += 1
        event = str(_EVENT[0])
    return {'guild_id': GUILD, 'member_id': member, 'dm_channel_id': DM_CHANNEL, 'bot_user_id': BOT,
            'event_key': 'message:' + event, 'question': text, **extra}


def picks(*fields, mode='current', question_numbers=()):
    return _router(('general', '', {'help': {'mode': mode, 'fields': list(fields), 'question_numbers': list(question_numbers)}}))


async def parser(text, baseline):
    return SettingsPatch.model_validate({'timezone': 'Asia/Taipei'}), {'model_id': 'fake-no-network', 'parser_version': 'p40'}


async def draft_run(question, context, requester):
    outcome = await execute_tool_result('draft_team_settings', '{}', context)
    return {'ok': outcome.status != 'error', 'text': 'MODEL_CLAIM', 'used_channel_history': False,
            **({'error_code': outcome.error_code} if outcome.status == 'error' else {})}


def acl(deny=()):
    async def check(db, guild, member, bounded, requested, *, permission_client=None):
        requested = tuple(requested)
        if not requested or not set(requested) <= set(bounded) or set(requested) & set(deny):
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        return SourceAccessResult('allow', None, requested)
    return mock.patch.object(ask_dm, 'check_source_set', check)


def rows(store, sql, *args):
    with store.connection() as c:
        return [dict(r) for r in c.execute(sql, args)]


def count(store, table):
    return rows(store, f'SELECT count(*) AS n FROM {table}')[0]['n']


def artifact(store, delivery_id):
    return rows(store, 'SELECT a.* FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE d.id=?', delivery_id)[0]


def sources(store, delivery_id):
    return [r['source_id'] for r in rows(store, 'SELECT source_id FROM resource_sources WHERE resource_id=?', artifact(store, delivery_id)['id'])]


def proof(store, delivery_id):
    return json.loads(rows(store, "SELECT result_json FROM operation_requests WHERE idempotency_key=?", 'workflow-delivery:' + delivery_id)[0]['result_json'])


async def ask(path, run, text='current?', *, member=LEADER, **extra):
    return await ask_dm.answer_dm(str(path), request(text, member=member, **extra), runner=run, settings_parser=parser)


def schedule_future(world, days=1):
    """A real (low-level) confirmed version that only becomes effective LATER."""
    current = world.rows('SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'timezone': 'UTC'}, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    return world.store.apply_settings(world.team, LEADER, event['id'], effective_at=datetime.now(timezone.utc) + timedelta(days=days))


async def walkthrough(root):
    root = Path(root)
    facts = {}
    # ------------------------------------------------------------------ registry / module contract
    registry = rt.query_registry()
    facts['dedicated_registry_holds_only_the_teammate_module'] = (
        registry is not None and set(registry.tools) - set(DEFAULT_REGISTRY.tools) == {'get_team_setting'}
        and registry.tools['get_team_setting'].effect == 'read' and registry.tools['get_team_setting'].requires == (('team_settings_read', 1),)
        and MODULE.tool.requires == (('team_settings_read', 1),) and 'get_team_setting' not in DEFAULT_REGISTRY.tools)
    facts['missing_module_fails_closed'] = rt.query_registry('meeting_ai.no_such_query_package') is None
    facts['unknown_field_key_never_validates'] = (settings_help.normalize({'mode': 'current', 'fields': ['nope'], 'question_numbers': []}) is None
                                                  and _raises(lambda: sq.normalize_fields(['nope'])))

    # ------------------------------------------------------------------ main world: defaults (many unset / disabled values)
    w = World(root / 'main')
    R = TeamStore(w.store.path)                      # real clock: the DM ingress and the outbox share it
    before = {t: count(R, t) for t in ('team_settings', 'pending_actions', 'confirmation_events', 'conversation_messages', 'conversation_sessions')}
    run, seen = picks()
    with mock.patch.object(rt, 'invoke_tool', wraps=rt.invoke_tool) as module_call, mock.patch.object(sq, 'read_current', wraps=sq.read_current) as read_spy:
        out = await ask(w.store.path, run)
    row = rows(R, 'SELECT * FROM team_settings WHERE version=1')[0]
    a = artifact(R, out['delivery_id'])
    text = a['content']
    facts['leader_dm_full_answer_one_model_call_real_module'] = (
        out.get('ok') is True and len(seen.inputs) == 1 and module_call.call_count == 1 and module_call.call_args.args[:2] == ('get_team_setting', '{}')
        and all(LABELS[k] in text for k in LABELS) and read_spy.call_count == 1)
    facts['answer_is_backend_text_with_local_time_and_zone'] = (
        DisplayClock.pinned('Asia/Taipei').format(row['effective_at']) in text and '台北時間' in text and '版本 1' in text
        and a['model_id'] == sq.MODEL and a['purpose'] == 'query_answer' and a['destination_id'] == LEADER)
    facts['no_internal_names_or_raw_json'] = not any(k in text for k in LABELS.keys()) and '{' not in text and 'null' not in text.lower()
    facts['unset_disabled_and_mode_are_explicit'] = all(s in text for s in (
        '未設定（目前不追問，不需要間隔）', '未設定（目前僅依事件通知，不需要固定彙報）', '不依事件通知', '有指定事件時通知',
        '未設定（未選此通知情況，不啟用）')) and '不追問' in text
    facts['read_only_no_settings_or_draft_writes'] = (
        {t: count(R, t) for t in before if t not in ('conversation_messages', 'conversation_sessions')}
        == {t: v for t, v in before.items() if t not in ('conversation_messages', 'conversation_sessions')})
    facts['answer_never_enters_dm_memory'] = (count(R, 'conversation_messages') == before['conversation_messages']
                                              and count(R, 'conversation_sessions') == before['conversation_sessions'])
    claim = R.claim_delivery(out['delivery_id'])
    facts['outbox_claims_private_source_free_owner_only'] = (
        claim is not None and claim['delivery_authority'] == 'private_chat' and claim['sources'] == [] and claim['visibility'] == 'owner_only'
        and claim['private_owner_user_id'] == LEADER and R.delivery_content(claim['id'], claim['lease_token']) == text
        and R.delivery_question(claim['id'], claim['lease_token']) is None)
    R.start_delivery_attempt(claim['id'], claim['lease_token']); R.finish_delivery(claim['id'], claim['lease_token'], message_id='9001')
    facts['proof_pins_leader_epoch_version_and_fields'] = (
        proof(R, out['delivery_id'])['kind'] == 'settings_query' and proof(R, out['delivery_id'])['leader'] == LEADER
        and proof(R, out['delivery_id'])['version'] == 1 and proof(R, out['delivery_id'])['epoch'] == 1
        and proof(R, out['delivery_id'])['fields'] == list(ORDER))
    again = await ask_dm.answer_dm(str(w.store.path), request('current?', event=str(_EVENT[0])), runner=picks()[0], settings_parser=parser)
    facts['same_event_retry_returns_same_delivery_without_new_rows'] = (
        again.get('delivery_id') == out['delivery_id'] and len(rows(R, 'SELECT id FROM deliveries WHERE id=?', out['delivery_id'])) == 1
        and len(rows(R, "SELECT id FROM artifacts WHERE id=?", a['id'])) == 1)
    # a follow-up turn: neither the question nor the answer is available to the model
    follow_run, follow_seen = _router(('general', 'ok'))
    await ask(w.store.path, follow_run, 'and then?')
    sent = json.loads(follow_seen.inputs[0]['input'][0]['content'])
    facts['followup_has_no_query_memory'] = 'conversation_context' not in sent and not any(label in json.dumps(sent, ensure_ascii=False) for label in LABELS.values())

    # ------------------------------------------------------------------ selected fields
    run, seen = picks('timezone', 'daily_summary_time', 'timezone')
    sel = await ask(w.store.path, run)
    stext = artifact(R, sel['delivery_id'])['content']
    facts['selected_fields_only_deduped_in_catalog_order'] = (
        LABELS['timezone'] in stext and LABELS['daily_summary_time'] in stext and stext.count(LABELS['timezone']) == 1
        and not any(LABELS[k] in stext for k in LABELS if k not in ('timezone', 'daily_summary_time'))
        and proof(R, sel['delivery_id'])['fields'] == ['timezone', 'daily_summary_time'])
    run, _ = picks(question_numbers=(1,))
    numbered = await ask(w.store.path, run)
    facts['question_numbers_never_become_a_values_query'] = artifact(R, numbered['delivery_id'])['model_id'] != sq.MODEL

    # ------------------------------------------------------------------ non-leader / channel / unavailable module: no read at all
    run, _ = picks()
    with mock.patch.object(sq, 'read_current', wraps=sq.read_current) as spy:
        member = await ask(w.store.path, run, member=OTHER)
        client = SimpleNamespace(responses=_Responses([('general', '', {'help': {'mode': 'current'}})]))
        channel = await ask_channel.ask_question(client, 'offline', 'current?', ToolContext(_no_history), requester={'user_id': LEADER})
    facts['non_leader_dm_gets_limitation_and_no_read'] = (
        member.get('ok') is True and artifact(R, member['delivery_id'])['content'] == settings_help.CURRENT_LIMITATION
        and artifact(R, member['delivery_id'])['model_id'] != sq.MODEL and spy.call_count == 0)
    facts['channel_gets_limitation_and_no_read'] = channel['text'] == settings_help.CURRENT_LIMITATION and spy.call_count == 0
    run, _ = picks()
    with mock.patch.object(rt, 'query_registry', return_value=None), mock.patch.object(sq, 'read_current', wraps=sq.read_current) as spy:
        off = await ask(w.store.path, run)
    facts['unavailable_module_fails_closed_to_limitation'] = artifact(R, off['delivery_id'])['content'] == settings_help.CURRENT_LIMITATION and spy.call_count == 0

    # ------------------------------------------------------------------ richer values: modes, events, thresholds
    with mock.patch.dict(EXAMPLE_SETTINGS, {'remind_before_minutes': [1440, 60], 'max_followups': 2, 'followup_interval_minutes': 240,
                                            'leader_report_mode': 'both', 'leader_report_events': ['blocked', 'no_response'],
                                            'no_response_report_after_minutes': 120, 'leader_report_schedule': {'kind': 'daily', 'time': '09:00'}}):
        rich = World(root / 'rich')
    run, _ = picks()
    rout = await ask(rich.store.path, run)
    rtext = artifact(TeamStore(rich.store.path), rout['delivery_id'])['content']
    facts['rich_values_modes_events_and_thresholds'] = all(s in rtext for s in (
        '指定事件通知與固定時間彙報', '遇到阻礙', '負責人未回覆', '每天 09:00', '2 小時', '4 小時', '2 次', '未設定（未選此通知情況，不啟用）'))

    # ------------------------------------------------------------------ no settings / future-effective version
    empty = World(root / 'empty', settings=None)
    run, _ = picks()
    nout = await ask(empty.store.path, run)
    facts['no_confirmed_settings_is_said_plainly'] = artifact(TeamStore(empty.store.path), nout['delivery_id'])['content'] == sq.STATUS_TEXT['none']
    future = World(root / 'future')
    schedule_future(future)
    FR = TeamStore(future.store.path)
    now = parse_instant(FR.now())
    with FR.connection() as c:
        legacy = read_settings_proof(c, FR, future.team, now, now=now)
        opted = read_settings_proof(c, FR, future.team, now, now=now, allow_future=True)
    facts['legacy_callers_stay_fail_closed_only_the_query_opts_in'] = legacy == 'SETTINGS_TRANSITION_PENDING' and getattr(opted, 'version', None) == 1
    run, _ = picks()
    fout = await ask(future.store.path, run)
    ftext = artifact(FR, fout['delivery_id'])['content']
    facts['effective_version_shown_even_with_newer_scheduled'] = '版本 1' in ftext and sq.SCHEDULED_NOTE in ftext and 'UTC' not in ftext.split('\n')[0]
    facts['scheduled_version_answer_is_claimable'] = FR.claim_delivery(fout['delivery_id']) is not None

    # ------------------------------------------------------------------ queued answer goes stale (handover / version / role)
    for name, change in (
            ('handover', lambda s, world: s.configure_team(GUILD, OTHER)),
            ('version', lambda s, world: schedule_effective_now(world)),
            ('left', lambda s, world: _leave(s, world, LEADER))):
        sw = World(root / ('stale-' + name))
        S = TeamStore(sw.store.path)
        run, _ = picks()
        queued = await ask(sw.store.path, run)
        change(S, sw)
        facts[f'queued_answer_stops_after_{name}'] = (S.claim_delivery(queued['delivery_id']) is None
            and rows(S, 'SELECT processing_state FROM deliveries WHERE id=?', queued['delivery_id'])[0]['processing_state'] in ('stopped', 'paused'))
    sw = World(root / 'stale-claimed')
    S = TeamStore(sw.store.path)
    run, _ = picks()
    queued = await ask(sw.store.path, run)
    held = S.claim_delivery(queued['delivery_id'])
    S.configure_team(GUILD, OTHER)
    facts['claimed_answer_is_rechecked_at_content_and_begin'] = (
        _raises(lambda: S.delivery_content(held['id'], held['lease_token'])) and _raises(lambda: S.start_delivery_attempt(held['id'], held['lease_token'])))
    facts['new_leader_never_gets_the_old_answer'] = (
        not rows(S, "SELECT 1 FROM deliveries WHERE id=? AND state='sent'", queued['delivery_id']) and S.claim_delivery(queued['delivery_id']) is None)
    run, _ = picks()
    new = await ask(sw.store.path, run, member=OTHER)                # the NEW leader asks for themselves: allowed, version/epoch re-derived
    facts['new_leader_can_ask_own_current_answer'] = proof(S, new['delivery_id'])['leader'] == OTHER and proof(S, new['delivery_id'])['epoch'] == 2

    # ------------------------------------------------------------------ mid-draft and Reply: allowed, never bound, focus kept
    dw = World(root / 'draft')
    D = TeamStore(dw.store.path)
    first = await ask_dm.answer_dm(str(dw.store.path), request('partial'), runner=draft_run, settings_parser=parser)
    acknowledge(D, first['delivery_id'], '8001'); acknowledge(D, first['workflow_delivery_ids'][0], '8002')
    pending = rows(D, "SELECT id,state,version,payload_digest FROM pending_actions WHERE kind='team_settings'")
    snap = {t: count(D, t) for t in ('team_settings', 'pending_actions', 'confirmation_events')}
    run, seen = picks('timezone')
    mid = await ask(dw.store.path, run)
    mtext = artifact(D, mid['delivery_id'])['content']
    facts['mid_draft_query_answers_formal_values'] = (
        mid.get('ok') is True and 'workflow_delivery_ids' not in mid and LABELS['timezone'] in mtext and len(seen.inputs) == 1
        and artifact(D, mid['delivery_id'])['model_id'] == sq.MODEL)
    run, _ = picks()
    replied = await ask(dw.store.path, run, reply_to_message_id='8002')
    facts['reply_to_draft_preview_is_not_rejected_and_not_bound'] = (
        replied.get('ok') is True and artifact(D, replied['delivery_id'])['model_id'] == sq.MODEL
        and sources(D, replied['delivery_id']) == [] and 'workflow_delivery_ids' not in replied)
    facts['draft_and_settings_untouched_by_query'] = (
        rows(D, "SELECT id,state,version,payload_digest FROM pending_actions WHERE kind='team_settings'") == pending
        and {t: count(D, t) for t in snap} == snap)
    probe_run, probe = _router(('general', 'ok'))
    await ask(dw.store.path, probe_run, 'carry on')
    hint = json.loads(probe.inputs[0]['input'][0]['content'])['requester']['conversation_focus']
    facts['draft_focus_preserved_after_queries'] = hint.get('state') == 'active'

    # ------------------------------------------------------------------ restricted source lineage
    lw = World(root / 'lineage', settings_source=True)
    L = TeamStore(lw.store.path)
    run, _ = picks()
    with acl():
        allowed = await ask(lw.store.path, run)
    atext = artifact(L, allowed['delivery_id'])['content']
    lclaim = L.claim_delivery(allowed['delivery_id'])
    facts['lineage_values_only_with_live_grant_and_bound_to_reply'] = (
        LABELS['timezone'] in atext and sources(L, allowed['delivery_id']) == [lw.source]
        and lclaim is not None and lclaim['delivery_authority'] == 'project' and [s['id'] for s in lclaim['sources']] == [lw.source])
    # A leader DM carries the settings' own lineage in its trusted scope (existing settings gate: prepare_inputs -> user_scope), and the
    # shared tool boundary live-checks every scope source BEFORE any module/service runs. A denied grant therefore fails the whole turn
    # early: no model text, no delivery, no artifact, no value. (Authorization is NOT weakened for the query.)
    run, seen = picks()
    totals = {t: count(L, t) for t in ('deliveries', 'artifacts', 'conversation_messages')}
    with acl(deny={lw.source}), mock.patch.object(sq, 'read_current', wraps=sq.read_current) as spy:
        denied = await ask(lw.store.path, run)
    facts['lineage_denied_fails_early_without_delivery_or_values'] = (
        denied.get('ok') is False and denied.get('error_code') == 'ACCESS_DENIED_USER' and 'delivery_id' not in denied and 'text' not in denied
        and spy.call_count == 0 and {t: count(L, t) for t in totals} == totals)
    # The withheld branch is unreachable through that gate in this fixture, so prove it directly on the real service + real reply
    # transaction: a scope WITHOUT lineage (no live grant provable) must queue the handover-style text with no sources.
    scope = rt_scope(L, '3001')
    pin = {}
    service = rt.team_settings_service(L, scope, list(ORDER), lambda bounded: _deny_checker, pin)
    direct = await service.handler(SimpleNamespace(execution=scope), {})
    facts['service_withholds_when_grant_cannot_be_proven'] = (
        direct.data['mode'] == 'withheld' and pin['mode'] == 'withheld' and pin['lineage'] == [lw.source]
        and not any(LABELS[k] in direct.data['text'] for k in LABELS) and '特定頻道' in direct.data['text'])
    withheld = L.prepare_dm_reply(scope, request('x', event='3001'), 'ignored', snapshot=_owner_trace(scope).snapshot(),
                                  reply_source_ids=(), settings_query=dict(pin))
    wclaim = L.claim_delivery(withheld['delivery_id'])
    facts['withheld_answer_is_queued_source_free_and_verified'] = (
        sources(L, withheld['delivery_id']) == [] and proof(L, withheld['delivery_id'])['mode'] == 'withheld'
        and wclaim is not None and wclaim['delivery_authority'] == 'private_chat'
        and artifact(L, withheld['delivery_id'])['content'] == direct.data['text'])
    scope = rt_scope(L, '3002')
    pin = {}
    service = rt.team_settings_service(L, scope, list(ORDER), lambda bounded: _allow_checker, pin)
    proven = await service.handler(SimpleNamespace(execution=scope), {})
    facts['service_returns_values_only_after_a_live_grant'] = proven.data['mode'] == 'values' and pin['lineage'] == [lw.source]

    # ------------------------------------------------------------------ narrow selections never disclose unselected fields
    run, _ = picks('followup_interval_minutes')
    n1 = artifact(R, (await ask(w.store.path, run))['delivery_id'])['content']
    facts['narrow_followup_interval_hides_followup_count_and_zone'] = (
        LABELS['followup_interval_minutes'] + '：未設定' in n1 and '不追問' not in n1 and LABELS['max_followups'] not in n1
        and '起生效' not in n1 and '台北時間' not in n1 and LABELS['timezone'] not in n1 and n1.startswith('團隊目前生效的偏好（版本 1）：'))
    run, _ = picks('followup_interval_minutes', 'max_followups')
    n2 = artifact(R, (await ask(w.store.path, run))['delivery_id'])['content']
    facts['controlling_field_selected_keeps_explicit_note'] = '未設定（目前不追問，不需要間隔）' in n2 and '不追問' in n2
    run, _ = picks('leader_report_schedule', 'no_response_report_after_minutes', 'contact_failed_after_minutes')
    n3 = artifact(R, (await ask(w.store.path, run))['delivery_id'])['content']
    facts['narrow_thresholds_and_schedule_hide_mode_and_events'] = (
        n3.count('：未設定') == 3 and '事件' not in n3 and '依事件' not in n3 and '未選此通知情況' not in n3 and '固定時間' not in n3
        and LABELS['leader_report_mode'] not in n3 and LABELS['leader_report_events'] not in n3)
    run, _ = picks('no_response_report_after_minutes', 'leader_report_events')
    n4 = artifact(R, (await ask(w.store.path, run))['delivery_id'])['content']
    facts['events_selected_explains_threshold_but_not_mode'] = '未選此通知情況' in n4 and LABELS['leader_report_mode'] not in n4 and '固定時間' not in n4
    run, _ = picks('timezone')
    n5 = artifact(R, (await ask(w.store.path, run))['delivery_id'])['content']
    facts['timezone_selected_adds_zone_and_effective_time'] = '起生效' in n5 and '台北時間' in n5 and LABELS['timezone'] in n5
    rrun, _ = picks('no_response_report_after_minutes')
    rn = artifact(TeamStore(rich.store.path), (await ask(rich.store.path, rrun))['delivery_id'])['content']
    facts['narrow_threshold_in_rich_world_shows_value_only'] = '2 小時' in rn and '未啟用' not in rn and '固定時間' not in rn and '指定事件' not in rn
    return facts


async def _deny_checker(requested):
    return SourceAccessResult('deny', 'ACCESS_DENIED_USER')


async def _allow_checker(requested):
    return SourceAccessResult('allow', None, tuple(requested))


def rt_scope(store, event):
    from team_storage.tool_operations import user_scope
    return user_scope(store, guild_id=GUILD, actor_id=LEADER, event_key='message:' + event, source_ids=())


def _owner_trace(scope):
    from team_storage.evidence import ProvenanceTracker
    trace = ProvenanceTracker(scope.team_id)
    trace.observe_private(scope.actor_id)
    return trace


def schedule_effective_now(world):
    """A newer version that is ALREADY effective but has no native proof: the previous answer can no longer be proven current."""
    current = world.rows('SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'timezone': 'UTC'}, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    world.store.apply_settings(world.team, LEADER, event['id'])


def _leave(store, world, user):
    with store.connection(write=True) as c:
        c.execute("UPDATE team_members SET membership_state='left',left_at=? WHERE team_id=? AND user_id=?", (store.now(), world.team, user))


def _raises(call):
    try:
        call()
    except (StorageError, ValueError):
        return True
    return False


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    with TemporaryDirectory(prefix='settings-query-') as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps({'ok': all(facts.values()), 'checks': facts})); return 0 if all(facts.values()) else 1


if __name__ == '__main__': raise SystemExit(main())
