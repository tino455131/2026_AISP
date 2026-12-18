"""Offline walkthrough of P55: the current leader OR the active owner marks an EXISTING task completed through TOOL06.

    python -m meeting_ai.check_task_complete

Real SQLite (a temporary DB), the production ``meeting_ai/task_tools`` loader, the real trusted binder / services / P45 state /
P06 evidence capture of an ARCHIVED synthetic command and the real executor (``execute_tool_result``). Only Discord is simulated
(a fake live-ACL authorizer). All data is synthetic; no network, no secrets, no real DB. No model is called and no wording is
parsed: the typed tool arguments are given directly, so the very same typed call stands for "whatever sentence the model
understood" (the meaning of a sentence is the model's job and is never checked here). Exit code 0 only if every fact is true.
"""
import asyncio
import json
import re
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import task_change as tc, task_ops as ops
from team_storage.common import StorageError
from team_storage.evidence import HistorySnapshot
from . import ask_channel
from .check_task_change import Rig as ProposalRig
from .check_task_reference import Chat, ref_of
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_services import MEMBER, OTHER, THIRD, Auth, Lab, captured, is_error, upd
from .meeting_tools.contract import CHANGE_ACTIONS
from .task_contract import TOOL_POLICY, ChangeProposalArgs, UpdateTaskArgs
from .task_services import CHANGE_DESCRIPTION, CHANGE_TOOL, TASK_TOOL_GUIDE, TaskBinder, task_tool_registry
from .tools import execute_tool_result, tool_definitions

FOUR = {'reassign', 'change_deadline', 'cancel', 'reopen'}


def attempt(fn, *args, **kwargs):
    """-> (error code | None, return value | None) of one storage call."""
    try:
        return None, fn(*args, **kwargs)
    except StorageError as exc:
        return str(exc.error_code), None


class RaceAuth(Auth):
    """Live ACL that lets ONE racing write land exactly while the next grant is being taken."""
    def __init__(self):
        super().__init__()
        self.armed, self.fired = None, False

    async def __call__(self, requested):
        if self.armed is not None:
            fire, self.armed = self.armed, None
            fire()
            self.fired = True
        return await super().__call__(requested)


class Rig:
    """One synthetic team driven only through the real store / binder / executor."""

    def __init__(self, root, name):
        self.L = Lab(Path(root) / name, {})
        self.ids = {}

    def seed(self, rows):
        self.ids.update({title: self.L.seed(title, owner, days) for title, owner, days in rows})

    def task(self, title):
        return self.L.row('SELECT * FROM tasks WHERE id=?', self.ids[title])

    def version(self, title):
        return self.task(title)['version']

    def frozen(self):
        rows = self.L.world.rows('SELECT id,status,version,owner_user_id,due_at,activation_state FROM tasks ORDER BY id')
        return rows, tuple(self.L.row(f'SELECT count(*) AS n FROM {t}')['n'] for t in ('task_changes', 'progress_updates', 'inquiries'))

    def turn(self, actor, say=None, *, event=None, auth=None, sources=None, channel=CHANNEL):
        """One public channel request: the actor's command is archived and becomes THIS event; the REAL binder offers the tools."""
        event = event or 'message:' + self.L.post(actor, say or '完成', channel)
        binder = TaskBinder(self.L.store, owner_checker=self.L.owner_check, surface=('channel', CHANNEL))
        return binder, binder(self.L.context(actor, event=event, auth=auth, sources=sources), {})

    async def target(self, ctx, title):
        """The ref the backend shows (P45) or, for a closed task, the keyed ref of its current version (what the listing issues)."""
        try:
            shown = await self.L.refs(ctx)
        except Exception:
            shown = {}
        return shown.get(title) or ops.task_ref(self.L.store, ctx.execution, self.ids[title], self.version(title))

    async def act(self, actor, say, title, action='complete', *, event=None, auth=None, sources=None, channel=CHANNEL, **extra):
        binder, ctx = self.turn(actor, say, event=event, auth=auth, sources=sources, channel=channel)
        ref = await self.target(ctx, title)
        return binder, ctx, await self.L.call(ctx, 'update_task', upd(action, ref, **extra))

    async def direct(self, actor, title, action, *, sources=None, observe=(), allowed=None, version=None, **kw):
        """The shared storage transaction called directly with a really captured command (the generic-API bypass probes)."""
        L = self.L
        ctx, scope, snap, ref = await captured(L, actor, '直接呼叫儲存層', sources=sources)
        if observe:
            for source in observe:
                ctx.provenance.observe(HistorySnapshot(L.team, source, L.world.history_version(source), ()))
            snap = ctx.provenance.snapshot()
        return attempt(ops.update_task_checked, L.store, scope, task_id=self.ids[title], expected_version=version or self.version(title),
                       action=action, evidence_id=ref.id, provenance=snap, allowed_source_ids=set(allowed or {L.source}), **kw)


async def walkthrough(root):
    facts = {}
    R = Rig(root, 'main')
    L, ids = R.L, R.ids
    R.seed((('甲', MEMBER, 3), ('乙', OTHER, 4), ('丙', MEMBER, 5), ('丁', MEMBER, 6), ('戊', OTHER, 7), ('己', MEMBER, 8), ('庚', OTHER, 2),
            ('辛', MEMBER, 9), ('壬', OTHER, 10), ('癸', MEMBER, 11), ('子', MEMBER, 12), ('丑', OTHER, 13), ('寅', MEMBER, 14)))
    tag = L.seed_activity(ids['甲'])
    draft = L.store.draft_action(L.team, MEMBER, 'progress_share', {'status': 'in_progress', 'shared_text': 'x', 'blockers': None,
                                 'estimated_completion_at': None}, sources=(L.source,), destinations=(('dm', LEADER),),
                                 task_id=ids['甲'], base_version=R.version('甲'))

    # ------------------------------------------------------------------ exposure: complete is a direct TOOL06 action only
    binder0, ctx0 = R.turn(LEADER, '看看')
    await L.refs(ctx0)
    local = ask_channel._local_tools(replace(ctx0, task_binder=binder0), {'user_id': LEADER, 'username': ''}, 'q', None, None, False)
    tool = local.get(CHANGE_TOOL)
    params = (tool.definition.get('parameters') or {}) if tool is not None else {}
    update_def = next((d for d in tool_definitions(ctx0) if d['name'] == 'update_task'), None)
    schema = lambda model: set(model.model_json_schema()['properties']['action']['enum'])  # noqa: E731
    facts['update_task_schema_adds_complete_while_the_proposal_schema_keeps_the_four_actions'] = (
        schema(UpdateTaskArgs) == FOUR | {'complete'} and schema(ChangeProposalArgs) == FOUR and update_def is not None
        and '"complete"' in json.dumps(update_def) and set(params.get('properties', {}).get('action', {}).get('enum', ())) == FOUR)
    try:
        ChangeProposalArgs.model_validate_json(json.dumps(upd('complete', 'zz')))
        validated = True
    except ValueError:
        validated = False
    handler = binder0.change_handler(replace(ctx0, task_binder=binder0))
    stages = L.row('SELECT count(*) AS n FROM operation_requests WHERE tool_name=?', tc.STAGE_TOOL)['n']
    refused = None
    try:
        await handler(UpdateTaskArgs(action='complete', task_ref=await R.target(ctx0, '乙'), new_owner_mention=None, due_at=None))
    except StorageError as exc:
        refused = str(exc.error_code)
    _, scope_s, snap_s, ref_s = await captured(L, LEADER, '階段')
    staged_code, _ = attempt(tc.stage_change, L.store, scope_s, task_id=ids['乙'], expected_version=R.version('乙'), action='complete',
                             evidence_id=ref_s.id, provenance=snap_s, allowed_source_ids={L.source})
    facts['complete_is_never_proposable_for_p53_or_the_meeting_lane'] = (
        not validated and handler is not None and refused == 'TOOL_NOT_AVAILABLE' and staged_code == 'INVALID_ARGUMENT'
        and 'complete' not in tc.ACTIONS and 'complete' not in CHANGE_ACTIONS
        and L.row('SELECT count(*) AS n FROM operation_requests WHERE tool_name=?', tc.STAGE_TOOL)['n'] == stages)

    # ------------------------------------------------------------------ the leader completes any authorized open task
    before = R.task('甲')
    owner_calls = len(L.owner_calls)
    auth = Auth()
    binder_a, ctx_a, res_a = await R.act(LEADER, '目前影片已完成', '甲', auth=auth)
    event_a = ctx_a.execution.event_key
    after = R.task('甲')
    change = L.row('SELECT * FROM task_changes WHERE task_id=? AND new_version=?', ids['甲'], after['version'])
    op = L.row('SELECT * FROM operation_requests WHERE idempotency_key=?', 'update:tool-update:' + event_a)
    detail = json.loads(op['result_json']) if op and op['result_json'] else {}
    cited = L.row('SELECT count(*) AS n FROM resource_evidence WHERE resource_id=?', change['id'])['n'] if change else 0
    command = L.row('SELECT message_id FROM source_refs WHERE id=?', detail.get('evidence_id'))
    facts['leader_completes_an_open_task_directly_and_changes_nothing_else'] = (
        res_a.status == 'completed' and res_a.data['action'] == 'complete' and res_a.data['status'] == 'completed'
        and res_a.data['closed_by'] == 'leader' and after['status'] == 'completed' and bool(after['completed_at'])
        and after['version'] == before['version'] + 1
        and all(after[k] == before[k] for k in ('title', 'owner_user_id', 'due_at', 'activation_state', 'activation_reason')))
    facts['live_grant_covers_the_task_sources_and_no_owner_check_is_made'] = ((L.source,) in auth.log and len(L.owner_calls) == owner_calls)
    facts['audit_rows_carry_the_real_actor_role_original_command_and_evidence'] = (
        change is not None and change['actor_id'] == LEADER and change['reason'] == 'tool_update:complete:leader'
        and change['command_event_key'] == 'tool-update:' + event_a and change['old_version'] == before['version']
        and json.loads(change['after_json'])['status'] == 'completed' and cited >= 1
        and op is not None and op['actor_id'] == LEADER and op['tool_name'] == 'update_task' and op['state'] == 'completed'
        and op['result_resource_id'] == ids['甲'] and detail.get('action') == 'complete' and detail.get('role') == 'leader'
        and detail.get('task_version') == after['version'] and command is not None and event_a == 'message:' + command['message_id'])
    inquiry = L.row('SELECT state,reply_received_at FROM inquiries WHERE id=?', 'inq-' + tag)
    facts['completion_stops_jobs_deliveries_inquiries_and_drafts_without_a_fake_reply_or_progress'] = (
        L.row('SELECT state FROM scheduled_jobs WHERE id=?', 'job-' + tag)['state'] == 'cancelled'
        and L.row('SELECT processing_state,hold_reason FROM deliveries WHERE id=?', 'del-' + tag) == {'processing_state': 'stopped', 'hold_reason': 'stale'}
        and inquiry['state'] == 'closed' and inquiry['reply_received_at'] is None
        and L.row('SELECT state FROM pending_actions WHERE id=?', draft['id'])['state'] == 'superseded'
        and L.row('SELECT count(*) AS n FROM progress_updates WHERE task_id=?', ids['甲'])['n'] == 0
        and L.row("SELECT count(*) AS n FROM scheduled_jobs WHERE task_id=? AND state IN ('queued','retry_pending')", ids['甲'])['n'] == 0)
    receipt = binder_a.receipt(res_a) or ''
    facts['receipt_is_the_exact_factual_chinese_text_naming_the_verified_leader'] = (
        receipt.startswith('已將任務「甲」標記為完成。\n') and f'負責人：<@{MEMBER}>；狀態：已完成；截止時間：' in receipt
        and f'結案者：<@{LEADER}>（組長）；完成時間：' in receipt and '暫停' not in receipt and 'Asia/Taipei' not in receipt
        and re.search(r'完成時間：\d{4}/\d\d/\d\d \d\d:\d\d( UTC)?。', receipt) is not None and 'complete' not in receipt)

    # ------------------------------------------------------------------ the active owner completes ONLY their own task
    auth_o = Auth()
    binder_b, ctx_b, res_b = await R.act(MEMBER, '丙已完成', '丙', auth=auth_o)
    event_b = ctx_b.execution.event_key
    after_b = R.task('丙')
    change_b = L.row('SELECT * FROM task_changes WHERE task_id=? AND new_version=?', ids['丙'], after_b['version'])
    op_b = L.row('SELECT actor_id,result_json FROM operation_requests WHERE idempotency_key=?', 'update:tool-update:' + event_b)
    receipt_b = binder_b.receipt(res_b) or ''
    facts['active_owner_completes_their_own_task_with_the_owner_role_and_no_owner_check'] = (
        res_b.status == 'completed' and res_b.data['closed_by'] == 'owner' and after_b['status'] == 'completed'
        and change_b is not None and change_b['actor_id'] == MEMBER and change_b['reason'] == 'tool_update:complete:owner'
        and op_b is not None and op_b['actor_id'] == MEMBER and json.loads(op_b['result_json'])['role'] == 'owner'
        and (L.source,) in auth_o.log and len(L.owner_calls) == owner_calls
        and f'結案者：<@{MEMBER}>（負責人）；完成時間：' in receipt_b and '「丙」標記為完成' in receipt_b)
    frozen = R.frozen()
    _, ctx_lead = R.turn(LEADER, '看乙')
    leader_ref = (await L.refs(ctx_lead))['乙']                       # a ref the LEADER was shown for a task OTHER owns
    _, ctx_c = R.turn(MEMBER, '乙完成了')
    await L.refs(ctx_c)
    res_c = await L.call(ctx_c, 'update_task', upd('complete', leader_ref))
    code_other, _ = await R.direct(MEMBER, '乙', 'complete')
    facts['an_owner_can_not_complete_another_members_task'] = (
        res_c.status == 'needs_clarification' and code_other == 'ROLE_REQUIRED' and R.frozen() == frozen)
    denied = []
    for action, extra, say in (('cancel', {}, '丁 取消'), ('change_deadline', {'due_at': L.iso(20)}, '丁 期限'),
                               ('reassign', {'new_owner_mention': f'<@{THIRD}>'}, f'丁 改給 <@{THIRD}>'), ('reopen', {'due_at': L.iso(20)}, '丁 重開')):
        denied.append((await R.act(MEMBER, say, '丁', action, **extra))[2])
    facts['every_other_action_stays_leader_only_for_the_owner'] = (all(is_error(r, 'ROLE_REQUIRED') for r in denied) and R.task('丁')['status'] == 'in_progress')

    # ------------------------------------------------------------------ blocked, overdue, closed, paused
    with L.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='blocked',version=version+1 WHERE id=?", (ids['己'],))
    frozen = R.frozen()
    deny, unknown = Auth(), Auth()
    deny.deny, unknown.unknown = {L.source}, {L.source}
    _, _, r_deny = await R.act(MEMBER, '己完成', '己', auth=deny)
    _, _, r_unknown = await R.act(MEMBER, '己完成', '己', auth=unknown)
    facts['a_revoked_or_unverified_live_acl_blocks_completion'] = (r_deny.status == 'error' and r_unknown.status == 'error' and R.frozen() == frozen)
    _, _, r_blocked = await R.act(MEMBER, '己已完成', '己')
    facts['a_blocked_task_can_be_completed_by_its_owner'] = (r_blocked.status == 'completed' and R.task('己')['status'] == 'completed')

    frozen = R.frozen()
    _, _, r_again = await R.act(LEADER, '甲再完成', '甲')
    facts['an_already_completed_task_is_refused_without_a_write'] = (is_error(r_again, 'INVALID_ARGUMENT') and R.frozen() == frozen)
    _, ctx_x = R.turn(LEADER, '取消壬')
    r_cancel = await L.call(ctx_x, 'update_task', upd('cancel', await R.target(ctx_x, '壬')))
    frozen = R.frozen()
    _, _, r_on_cancelled = await R.act(LEADER, '壬完成', '壬')
    facts['a_cancelled_task_is_never_completed'] = (r_cancel.status == 'completed' and is_error(r_on_cancelled, 'INVALID_ARGUMENT')
                                                    and R.task('壬')['status'] == 'cancelled' and R.frozen() == frozen)

    with L.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET activation_state='awaiting_leader_decision',activation_reason='PERMISSION_UNVERIFIED',version=version+1 "
                  "WHERE id=?", (ids['丁'],))
    frozen = R.frozen()
    _, _, r_owner_paused = await R.act(MEMBER, '丁完成', '丁')
    owner_refused = is_error(r_owner_paused, 'INVALID_ARGUMENT') and R.frozen() == frozen
    binder_p, _, r_leader_paused = await R.act(LEADER, '丁已完成', '丁')
    paused = R.task('丁')
    receipt_p = binder_p.receipt(r_leader_paused) or ''
    facts['a_paused_assignment_blocks_the_owner_but_the_leader_may_close_it_without_reviving_it'] = (
        owner_refused and r_leader_paused.status == 'completed' and paused['status'] == 'completed'
        and paused['activation_state'] == 'awaiting_leader_decision' and '暫停' not in receipt_p and '「丁」標記為完成' in receipt_p)

    # ------------------------------------------------------------------ the lineage never grows
    frozen = R.frozen()
    both = (L.source, L.source_b)
    _, _, r_expand = await R.act(LEADER, '辛已完成', '辛', sources=both, channel='701')
    code_observed, _ = await R.direct(LEADER, '辛', 'complete', sources=both, observe=(L.source_b,), allowed=set(both))
    facts['completion_never_extends_the_lineage_by_the_command_or_any_observed_source'] = (
        is_error(r_expand, 'ACCESS_DENIED_USER') and code_observed == 'ACCESS_DENIED_USER' and R.frozen() == frozen
        and L.task_sources(ids['辛']) == {L.source})
    code_ok, out_ok = await R.direct(MEMBER, '辛', 'complete')
    facts['the_shared_storage_transaction_completes_for_the_owner_when_everything_is_covered'] = (
        code_ok is None and out_ok['replayed'] is False and out_ok['role'] == 'owner' and R.task('辛')['status'] == 'completed'
        and L.task_sources(ids['辛']) == {L.source})

    # ------------------------------------------------------------------ stale ref / version, evidence, races
    _, ctx_s = R.turn(OTHER, '戊完成')
    old_version = R.version('戊')
    old_ref = ops.task_ref(L.store, ctx_s.execution, ids['戊'], old_version)
    L.store.update_task(L.team, ids['戊'], LEADER, old_version, {'description': 'edited after the ref'}, event_key='p55-bump', reason='edit')
    frozen = R.frozen()
    _, ctx_s2 = R.turn(OTHER, '戊完成')
    await L.refs(ctx_s2)
    r_stale = await L.call(ctx_s2, 'update_task', upd('complete', old_ref))
    code_cas, _ = await R.direct(OTHER, '戊', 'complete', version=old_version)
    facts['a_stale_ref_or_version_never_completes'] = (r_stale.status == 'needs_clarification' and code_cas == 'VERSION_CONFLICT'
                                                       and R.frozen() == frozen)
    race = RaceAuth()
    _, ctx_r = R.turn(MEMBER, '子完成', auth=race)
    ref_r = await R.target(ctx_r, '子')
    race.armed = lambda: L.store.update_task(L.team, ids['子'], LEADER, R.version('子'), {'status': 'cancelled'}, event_key='p55-race', reason='race')
    r_race = await L.call(ctx_r, 'update_task', upd('complete', ref_r))
    facts['a_task_cancelled_while_the_live_acl_is_taken_is_never_completed'] = (
        race.fired and r_race.status == 'error' and R.task('子')['status'] == 'cancelled'
        and L.row("SELECT count(*) AS n FROM task_changes WHERE task_id=? AND reason LIKE 'tool_update:complete%'", ids['子'])['n'] == 0)

    # ------------------------------------------------------------------ same event: replay is idempotent and re-proves everything
    frozen = R.frozen()
    _, _, r_replay = await R.act(LEADER, None, '甲', event=event_a)
    facts['a_fresh_request_replay_returns_the_recorded_result_without_a_second_write'] = (
        r_replay.status == 'completed' and r_replay.data['version'] == after['version'] and r_replay.data['closed_by'] == 'leader'
        and R.frozen() == frozen and L.row('SELECT count(*) AS n FROM operation_requests WHERE idempotency_key=?', 'update:tool-update:' + event_a)['n'] == 1)
    _, _, r_other_task = await R.act(LEADER, None, '子', event=event_a)
    _, _, r_other_action = await R.act(LEADER, None, '甲', 'cancel', event=event_a)
    facts['a_replay_never_crosses_task_or_action'] = (is_error(r_other_task, 'VERSION_CONFLICT') and is_error(r_other_action, 'VERSION_CONFLICT')
                                                      and R.frozen() == frozen)
    version_b = R.version('丙')
    scopes = {actor: L.scope(actor, (L.source,), event=event_b) for actor in (MEMBER, LEADER, THIRD)}

    def replay(actor, allowed=None):
        return attempt(ops.update_task_checked, L.store, scopes[actor], task_id=ids['丙'], expected_version=version_b, action='complete',
                       evidence_id='unused', provenance=None, allowed_source_ids={L.source} if allowed is None else allowed)
    good_code, good = replay(MEMBER)
    acl_code, _ = replay(MEMBER, set())
    leader_code, _ = replay(LEADER)
    stranger_code, _ = replay(THIRD)
    with L.store.connection(write=True) as c:
        c.execute("UPDATE team_members SET membership_state='left',left_at=? WHERE team_id=? AND user_id=?", (L.store.now(), L.team, MEMBER))
    left_code, _ = replay(MEMBER)
    with L.store.connection(write=True) as c:
        c.execute("UPDATE team_members SET membership_state='active',left_at=NULL WHERE team_id=? AND user_id=?", (L.team, MEMBER))
    facts['a_replay_re_proves_the_current_role_membership_and_live_grant'] = (
        good_code is None and good['replayed'] is True and good['role'] == 'owner' and acl_code == 'ACCESS_DENIED_USER'
        and leader_code == 'VERSION_CONFLICT' and stranger_code == 'ROLE_REQUIRED' and left_code == 'ROLE_REQUIRED')

    # ------------------------------------------------------------------ nothing else rides along
    frozen = R.frozen()
    _, _, r_due = await R.act(OTHER, '丑完成', '丑', due_at=L.iso(5))
    _, _, r_mention = await R.act(OTHER, f'丑完成 <@{THIRD}>', '丑', new_owner_mention=f'<@{THIRD}>')
    _, ctx_e = R.turn(OTHER, '丑完成')
    r_extra = await L.call(ctx_e, 'update_task', {**upd('complete', await R.target(ctx_e, '丑')), 'status': 'completed'})
    shapes = [(await R.direct(OTHER, '丑', 'complete', **kw))[0] for kw in
              ({'owner_user_id': THIRD}, {'due_at': L.iso(5)}, {'owner_access': 'allow'}, {'owner_checked_sources': (L.source,)})]
    facts['completion_accepts_no_other_value_or_argument'] = (
        is_error(r_due, 'INVALID_ARGUMENT') and is_error(r_mention, 'INVALID_ARGUMENT') and r_extra.status == 'error'
        and shapes == ['INVALID_ARGUMENT'] * 4 and R.frozen() == frozen)

    # ------------------------------------------------------------------ generic APIs are not relaxed
    frozen, version = R.frozen(), R.version('寅')
    generic = [attempt(L.store.update_task, L.team, ids['寅'], actor, version, {'status': 'completed'}, event_key='p55-generic-' + actor,
                       reason='generic')[0] for actor in (MEMBER, LEADER, OTHER)]
    owner_edits = [(await R.direct(MEMBER, '寅', action, **kw))[0] for action, kw in (
        ('cancel', {}), ('change_deadline', {'due_at': L.iso(30)}),
        ('reassign', {'owner_user_id': THIRD, 'owner_access': 'allow', 'owner_checked_sources': (L.source,)}), ('reopen', {'due_at': L.iso(30)}))]
    stranger = (await R.direct(OTHER, '寅', 'complete'))[0]
    unknown_action = (await R.direct(LEADER, '寅', 'archive'))[0]
    facts['generic_store_update_and_every_other_checked_action_stay_leader_only'] = (
        generic == ['ROLE_REQUIRED'] * 3 and owner_edits == ['ROLE_REQUIRED'] * 4 and stranger == 'ROLE_REQUIRED'
        and unknown_action == 'INVALID_ARGUMENT' and R.frozen() == frozen)

    # ------------------------------------------------------------------ P53 and TOOL07 stay as they were
    P = ProposalRig(root, 'p53')
    P.ids = {t: P.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 4))}
    proposal = await P.staged(MEMBER, '這項可能要取消', '甲', 'cancel')
    seen = P.look(LEADER, proposal)
    _, ctx_p, refs_p, _ = await P.turn(MEMBER, '甲已完成')
    done = await execute_tool_result('update_task', json.dumps(upd('complete', refs_p['甲'])), ctx_p)
    looked, acted = P.look(LEADER, proposal), P.act(LEADER, proposal, 'yes', seen)
    facts['a_pending_p53_proposal_is_stale_once_the_task_is_completed'] = (
        done.status == 'completed' and looked['state'] == 'stale' and acted['state'] == 'stale' and P.task(P.ids['甲'])['status'] == 'completed')
    dm_binder = TaskBinder(L.store, surface=('dm', '500'), explicit_sources=(L.source,))
    dm_ctx = dm_binder(L.context(MEMBER, dm=True, event='message:' + L.post(MEMBER, '私訊')), {})
    names = {d['name'] for d in tool_definitions(dm_ctx)}
    facts['the_private_tool07_flow_and_the_tool_modes_are_unchanged'] = (
        'update_task' not in names and {'record_task_progress', 'get_task_progress', 'list_tasks'} <= names
        and TOOL_POLICY['update_task'][2] == frozenset({'direct'}) and TOOL_POLICY['record_task_progress'][2] == frozenset({'direct'}))
    description = task_tool_registry('meeting_ai.task_tools')[0].tools['update_task'].description
    facts['module_description_guidance_and_proposal_prompts_describe_complete_and_the_leader_only_rest'] = (
        'complete' in description and '負責人' in description and '只有現任組長' in description
        and 'complete' in TASK_TOOL_GUIDE and '負責人' in TASK_TOOL_GUIDE and 'complete' in binder0.guidance()
        and 'update_task' in CHANGE_DESCRIPTION and 'complete' in CHANGE_DESCRIPTION)

    # ------------------------------------------------------------------ overdue is still open work
    L.world.clock.advance(days=4)
    _, _, r_over = await R.act(OTHER, '庚已完成', '庚')
    facts['an_overdue_open_task_can_still_be_completed'] = (
        r_over.status == 'completed' and R.task('庚')['status'] == 'completed' and R.task('庚')['due_at'] < L.store.now())

    # ------------------------------------------------------------------ evidence is the actor's own, current command
    frozen = R.frozen()
    _, _, r_ghost = await R.act(MEMBER, None, '癸', event='message:' + L.world.snowflake())
    foreign = L.post(OTHER, '癸完成')
    _, _, r_foreign = await R.act(MEMBER, None, '癸', event='message:' + foreign)
    _, scope3, snap3, ref3 = await captured(L, MEMBER, '癸 完成')
    L.world.archive.update_message(int(ref3.message_id), int(GUILD), '改成別的內容', L.store.now())
    code_edit, _ = attempt(ops.update_task_checked, L.store, scope3, task_id=ids['癸'], expected_version=R.version('癸'), action='complete',
                           evidence_id=ref3.id, provenance=snap3, allowed_source_ids={L.source})
    _, scope4, snap4, ref4 = await captured(L, MEMBER, '癸 完成')
    L.world.bump_history()
    code_history, _ = attempt(ops.update_task_checked, L.store, scope4, task_id=ids['癸'], expected_version=R.version('癸'), action='complete',
                              evidence_id=ref4.id, provenance=snap4, allowed_source_ids={L.source})
    facts['only_the_actors_own_current_archived_command_can_complete'] = (
        is_error(r_ghost, 'INVALID_EVIDENCE') and is_error(r_foreign, 'INVALID_EVIDENCE') and code_edit == 'INVALID_EVIDENCE'
        and code_history == 'HISTORY_CHANGED' and R.frozen() == frozen)

    # ------------------------------------------------------------------ the CURRENT leader, not the former one
    name = 'real_answer_request_with_a_scripted_model_completes_and_replies_with_the_grounded_receipt'
    try:
        chat = Chat(Path(root) / 'chat')
        with chat.patches():
            tid = chat.seed('影片拍攝', '32', 3)
            question = '目前影片已完成'
            chat.plan[question] = ('update_task', lambda s: {**ref_of('影片拍攝')(s), 'action': 'complete', 'new_owner_mention': None, 'due_at': None})
            answer = await chat.say(question)
            row = chat.w.rows('SELECT status,completed_at FROM tasks WHERE id=?', tid)[0]
            facts[name] = (row['status'] == 'completed' and bool(row['completed_at']) and '已將任務「影片拍攝」標記為完成' in answer.text
                           and f'結案者：<@{LEADER}>（組長）' in answer.text and '<@32>' in answer.text and len(chat.tasks()) == 1)
    except Exception as exc:
        print(f'{name}: {type(exc).__name__}: {exc}', file=sys.stderr)
        facts[name] = False

    name = 'after_a_leader_transfer_only_the_new_leader_can_complete_any_task'
    try:
        T = Rig(root, 'transfer')
        T.seed((('甲', MEMBER, 3), ('乙', OTHER, 4)))
        T.L.store.configure_team(GUILD, OTHER)
        frozen = T.frozen()
        _, _, r_old = await T.act(LEADER, '甲完成', '甲')
        code_old, _ = await T.direct(LEADER, '甲', 'complete')
        unchanged = T.frozen() == frozen
        _, _, r_new = await T.act(OTHER, '甲已完成', '甲')
        change_t = T.L.row('SELECT actor_id,reason FROM task_changes WHERE task_id=? AND new_version=?', T.ids['甲'], T.version('甲'))
        facts[name] = (r_old.status != 'completed' and code_old == 'ROLE_REQUIRED' and unchanged and r_new.status == 'completed'
                       and r_new.data['closed_by'] == 'leader' and change_t == {'actor_id': OTHER, 'reason': 'tool_update:complete:leader'})
    except Exception as exc:                      # a crash here must not hide every other fact
        print(f'{name}: {type(exc).__name__}: {exc}', file=sys.stderr)
        facts[name] = False
    return facts


def main():
    with TemporaryDirectory(prefix='task-complete-', ignore_cleanup_errors=True) as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps(facts, ensure_ascii=False, indent=2))
    return 0 if facts and all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
