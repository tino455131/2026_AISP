"""Offline regression of the Phase 3 ingress of TOOL06/07/08/10 (real SQLite, synthetic data, no network, no model).

    python -m meeting_ai.check_task_ingress

What it exercises (the production ``meeting_ai/task_tools`` package, the real ``TaskBinder`` and real storage):
  * the central opt-in binds ONLY an unbound request: a bound workflow flag, a foreign plan (P46 assignment fast path), a request
    without an explicit source, a DM whose scope is wider than its #channel mention (settings lineage) or no trusted scope keeps
    the SAME context; the implicit leader-DM settings plan coexists with the task tools (one saved plan, the settings tool keeps
    resolving, P44 read modules stay offered);
  * the previous list page is handed to the next turn ONLY after its reply was really sent and is still valid, on the same
    surface/session/actor/sources; a pending reply is skipped, a deleted/invalidated/tampered one or a newer empty page ends
    the hand-over, ordinals never renumber, the cursor continues exactly after the last carried row;
  * refs/cursors never reach the reply text; a TOOL06 change has a truthful localized receipt (title, assignee, local deadline,
    status, paused notice); the tool guidance carries the trusted time;
  * TOOL07 end to end: owner DM preview -> readable owner-only delivery without hash/id (claim re-renders it, its own button
    family) -> native yes (only the owner) -> trusted apply -> the leader reads it with TOOL08; replays are idempotent;
  * the entry points are wired (source checks of the ingress functions).
Exit code 0 only if every fact is true.
"""
import asyncio
import inspect
import json
import re
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import task_ops as ops
from team_storage.common import StorageError, digest
from team_storage.confirmation import act_confirmation, confirmation_controls, inspect_confirmation, resolve_confirmation
from team_storage.tool_plan import PlannedCall, ToolPlan, resolve_plan_step, save_plan
from . import apply_settings, ask_channel, ask_dm
from .ask_channel import _task_state
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_services import MEMBER, OTHER, Auth, Lab, is_error, listing, prog, upd
from .member_context import MemberContext, MemberEntry, MemberPins, member_key
from .settings_runtime import settings_registry
from .task_services import PREVIEW_TEXT, TaskBinder, build_confirmed_progress_runtime
from .tool_context import ToolContext
from .tool_contract import Service, ToolResult
from .tool_extensions import extend_context
from .tools import execute_tool_result, tool_definitions

DM_CHANNEL = '500'


def names_of(context):
    return {d['name'] for d in tool_definitions(context)}


def ack(L, delivery_id, message_id):
    item = L.store.claim_delivery(delivery_id)
    L.store.start_delivery_attempt(item['id'], item['lease_token'])
    L.store.finish_delivery(item['id'], item['lease_token'], message_id=message_id)


class Rig:
    """One synthetic team plus helpers that play a whole channel turn: bind, list, prepare the REAL reply, hand the page over."""
    def __init__(self, root, name, extra=0):
        self.L = Lab(Path(root) / name, {})
        self.ids = {t: self.L.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 4), ('丙', MEMBER, 5))}
        for n in range(extra):
            self.L.seed(f'任務{n:02d}', MEMBER, 10 + n)
        self.n = 0

    def event(self, actor, text='請處理'):
        return 'message:' + self.L.post(actor, text)

    def binder(self, surface=('channel', CHANNEL)):
        return TaskBinder(self.L.store, owner_checker=self.L.owner_check, surface=surface)

    def turn(self, actor=LEADER, *, surface=('channel', CHANNEL)):
        binder = self.binder(surface)
        return binder, binder(self.L.context(actor, event=self.event(actor)), {})

    def reply(self, binder, ctx, *, sent, text='好的'):
        """prepare_reply (real) -> persist the page with the REAL delivery id -> optionally acknowledge it as sent."""
        scope = ctx.execution
        out = self.L.store.prepare_reply({'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': scope.actor_id, 'event_key': scope.event_key,
                                          'bot_user_id': '99', 'question': 'q ' + scope.event_key, 'private': False, 'transport': 'reply'}, text)
        binder.persist(scope, out['delivery_id'])
        if sent:
            self.n += 1
            ack(self.L, out['delivery_id'], str(9000 + self.n))
        return out['delivery_id']

    async def listed(self, *, sent=True, actor=LEADER, **kw):
        binder, ctx = self.turn(actor)
        page = await self.L.call(ctx, 'list_tasks', listing(**kw))
        return binder, ctx, page, self.reply(binder, ctx, sent=sent)

    async def previous(self, actor=LEADER, surface=('channel', CHANNEL), sources=None):
        binder = self.binder(surface)
        ctx = binder(self.L.context(actor, sources=sources, event=self.event(actor)), {})
        ctx = replace(ctx, task_binder=binder)              # as the real ingress does: _task_state reads the handoff through it
        return ctx, await asyncio.to_thread(binder.previous, ctx.execution)


async def walkthrough(root):
    facts = {}
    R = Rig(root, 'main')
    L, ids = R.L, R.ids

    # ------------------------------------------------------------------ central opt-in: unbound only
    binder0 = TaskBinder(L.store, owner_checker=L.owner_check)
    channel = binder0(L.context(LEADER, event=R.event(LEADER)), {})
    offered = names_of(channel)
    facts['unbound_channel_leader_gets_update_and_list_only'] = ({'update_task', 'list_tasks'} <= offered
        and not {'record_task_progress', 'get_task_progress'} & offered and channel.plan is not None)
    facts['tool_guidance_has_semantics_and_trusted_time_only_with_task_tools'] = (
        all(word in binder0.guidance() for word in ('list_tasks', 'update_task', 'assign_task', 'create_task_proposal', '後端可信時間'))
        and 'task_request' not in binder0.guidance()
        and TaskBinder(L.store)(L.context(LEADER, event=R.event(LEADER)), {'task_command': True}) is not None
        and TaskBinder(L.store).guidance() == '')

    plain = L.context(LEADER, event=R.event(LEADER))
    flagged = TaskBinder(L.store)(plain, {'task_command': True})
    foreign_plan = replace(plain, plan=ToolPlan('assign', 'task_assignment_v1', (), digest(plain.execution.binding())),
                           resolve_operation=lambda *a: 0)
    other_plan = TaskBinder(L.store)(foreign_plan, {})
    nosource = L.context(LEADER, sources=(), event=R.event(LEADER))

    async def no_history():
        return []
    bare = ToolContext(no_history)
    facts['bound_foreign_plan_no_source_no_scope_keep_the_same_context'] = (
        flagged is plain and TaskBinder(L.store)(plain, {'settings_reply': True}) is plain and other_plan is foreign_plan
        and TaskBinder(L.store)(nosource, {}) is nosource and TaskBinder(L.store)(bare, {}) is bare)

    dm_member = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))(
        L.context(MEMBER, dm=True, event=R.event(MEMBER, 'dm')), {})
    facts['dm_member_gets_progress_tools_and_list_not_update'] = (
        {'record_task_progress', 'get_task_progress', 'list_tasks'} <= names_of(dm_member) and 'update_task' not in names_of(dm_member))
    base_dm = L.context(MEMBER, dm=True, event=R.event(MEMBER, 'dm'))
    lineage = L.context(MEMBER, dm=True, sources=(L.source, L.source_b), event=R.event(MEMBER, 'dm'))
    facts['dm_without_its_own_channel_mention_gets_no_task_tool_even_with_settings_lineage'] = (
        TaskBinder(L.store, explicit_sources=())(base_dm, {}) is base_dm
        and TaskBinder(L.store, explicit_sources=(L.source,))(lineage, {}) is lineage
        and TaskBinder(L.store, explicit_sources=())(L.context(MEMBER, dm=True, sources=(), event=R.event(MEMBER, 'dm')), {}).allowed_tools
        == L.context(MEMBER, dm=True).allowed_tools)
    ptc = TaskBinder(L.store)(L.context(LEADER, mode='ptc', event=R.event(LEADER)), {})
    facts['ptc_offers_only_the_read_tool'] = {'list_tasks'} <= names_of(ptc) and not {'update_task', 'record_task_progress'} & names_of(ptc)

    # ------------------------------------------------------------------ implicit leader-DM settings plan + P44 coexist
    registry, ready = settings_registry()
    dm = L.context(LEADER, dm=True, event=R.event(LEADER, 'dm'))

    async def draft(invocation, payload):
        return ToolResult('needs_clarification', {'state': 'needs_clarification'})
    plan = save_plan(L.store, dm.execution, 'team_settings_draft', [PlannedCall.from_arguments('draft', 'draft_team_settings', {})])
    settings = replace(dm, registry=registry, allowed_tools=dm.allowed_tools | {'draft_team_settings'},
                       services={**dm.services, 'team_settings_draft': Service(1, 'write', draft, private_control=True)},
                       plan=plan, resolve_operation=partial(resolve_plan_step, L.store))
    asked = {'source_channel_id': CHANNEL, 'delivery': 'private'}
    extended = extend_context(settings, requester=asked)               # what ask_channel.run does first (P44)
    merged = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))(extended, asked)   # ... then the task binder
    listed = await L.call(merged, 'list_tasks', listing(limit=5))
    facts['settings_plan_coexists_with_task_tools'] = (ready and merged.plan is plan and {'draft_team_settings', 'list_tasks', 'record_task_progress'} <= names_of(merged)
        and names_of(extended) <= names_of(merged) and isinstance(merged.resolve_operation(merged.execution, plan, 'draft_team_settings', {}, None), int)
        and listed.status == 'completed')

    # ------------------------------------------------------------------ previous page: only what was really delivered
    binder_a, ctx_a, page_a, did_a = await R.listed(sent=True, limit=2)
    ref_a, cursor_a = page_a.data['items'][0]['ref'], page_a.data.get('next_cursor')
    echoed = binder_a.scrub(f'第一筆 {ref_a}，下一頁 {cursor_a}，標題 {page_a.data["items"][0]["title"]}', ctx_a.task_candidate_pins)
    facts['issued_refs_and_cursors_never_reach_the_reply'] = bool(cursor_a) and ref_a not in echoed and cursor_a not in echoed and page_a.data['items'][0]['title'] in echoed

    ctx_b, prev = await R.previous()
    state = await _task_state(ctx_b, ())
    block = (state or {}).get('previous_list', {})
    facts['sent_page_is_handed_to_the_next_turn_with_ordinals_filters_and_provenance'] = (
        prev is not None and [i['n'] for i in prev['items']] == [1, 2] and [i['ref'] for i in block.get('items', [])][:1] == [ref_a]
        and block.get('cursor') == cursor_a and block.get('filters', {}).get('limit') == 2 and block['filters']['list_scope'] == 'team_tasks'
        and set(prev['history']) == {L.source} and L.source in ctx_b.provenance.snapshot().source_ids)
    follow = await L.call(ctx_b, 'list_tasks', listing(limit=2, cursor=block.get('cursor')))
    facts['next_page_cursor_is_usable'] = follow.status == 'completed' and [i['title'] for i in follow.data['items']] == ['丙']

    _, other_actor = await R.previous(actor=MEMBER)
    _, other_surface = await R.previous(surface=('dm', DM_CHANNEL))
    _, other_sources = await R.previous(sources=(L.source, L.source_b))
    facts['handoff_is_actor_surface_and_source_bound'] = other_actor is None and other_surface is None and other_sources is None

    # a reply that is not sent yet was never seen by the user: it is skipped, the older SENT page stays the truth
    _, _, page_b, did_b = await R.listed(sent=False, limit=1)
    _, prev_pending = await R.previous()
    ack(L, did_b, '9100')
    _, prev_sent = await R.previous()
    facts['pending_reply_is_never_reused_then_used_once_sent'] = (
        [i['n'] for i in prev_pending['items']] == [1, 2] and [i['n'] for i in prev_sent['items']] == [1]
        and prev_sent['items'][0]['ref'] == page_b.data['items'][0]['ref'])

    # a newer EMPTY page replaces (invalidates) the older one
    await R.listed(sent=True, limit=5, status='blocked')
    _, after_empty = await R.previous()
    facts['new_empty_page_invalidates_the_old_one'] = after_empty is None

    # a stale FIRST row is reported as unavailable; the next row keeps its own ordinal
    _, _, page_c, _ = await R.listed(sent=True, limit=3)
    task = L.row('SELECT version FROM tasks WHERE id=?', ids['甲'])
    L.store.update_task(L.team, ids['甲'], LEADER, task['version'], {'description': 'changed after the list'}, event_key='after-list', reason='edit')
    ctx_c, stale = await R.previous()
    state_c = await _task_state(ctx_c, ())
    facts['stale_first_row_is_never_renumbered'] = (
        stale is not None and [i['n'] for i in stale['items']] == [2, 3] and stale['unavailable'] == [1]
        and (state_c or {}).get('previous_list', {}).get('unavailable_positions') == [1])

    # tampered metadata, then an invalidated reply: dead - and NO fallback to an older page
    _, _, _, did_d = await R.listed(sent=True, limit=3)
    with L.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET result_json=replace(result_json,'\"limit\":3','\"limit\":9') WHERE tool_name='task_list_handoff_v1' "
                  "AND idempotency_key=?", ('task-list-handoff:' + did_d,))
    _, tampered = await R.previous()
    _, _, _, did_e = await R.listed(sent=True, limit=3)
    _, fresh = await R.previous()
    with L.store.connection(write=True) as c:
        c.execute('UPDATE artifacts SET invalidated_at=? WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', (L.store.now(), did_e))
    _, invalidated = await R.previous()
    facts['tampered_or_invalidated_reply_ends_the_handoff'] = tampered is None and fresh is not None and invalidated is None

    # a later question that is deleted / a session that expired also ends it; so does the TTL
    _, _, _, did_f = await R.listed(sent=True, limit=3)
    with L.store.connection(write=True) as c:
        c.execute("UPDATE conversation_messages SET deleted_at=? WHERE id=(SELECT in_reply_to_id FROM conversation_messages WHERE delivery_id=?)",
                  (L.store.now(), did_f))
    _, deleted_question = await R.previous()
    old = Rig(root, 'ttl')
    _, _, _, did_g = await old.listed(sent=True, limit=3)
    _, young = await old.previous()
    with old.L.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET created_at='2000-01-01T00:00:00.000Z' WHERE tool_name='task_list_handoff_v1' AND idempotency_key=?",
                  ('task-list-handoff:' + did_g,))
    _, ttl = await old.previous()
    facts['deleted_question_and_expired_page_end_the_handoff'] = deleted_question is None and young is not None and ttl is None

    # equal timestamps: the later saved row wins deterministically
    big = Rig(root, 'order')
    _, _, p1, _ = await big.listed(sent=True, limit=1)
    _, _, p2, _ = await big.listed(sent=True, limit=2)
    with big.L.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET created_at=? WHERE tool_name='task_list_handoff_v1'", (big.L.store.now(),))
    _, tie = await big.previous()
    facts['equal_timestamps_resolve_to_the_later_saved_page'] = tie is not None and [i['n'] for i in tie['items']] == [1, 2]

    # a page longer than the refs carried (8): ALL 9 rows were shown, so the ORIGINAL cursor is kept; page 2 starts at row 10
    wide = Rig(root, 'wide', extra=7)                       # 10 tasks in total
    _, _, p_wide, _ = await wide.listed(sent=True, limit=9)
    ctx_w, carried = await wide.previous()
    cont = await wide.L.call(ctx_w, 'list_tasks', listing(limit=9, cursor=carried['cursor']))
    first_titles = [i['title'] for i in p_wide.data['items']]
    state_w = await _task_state(ctx_w, ())
    facts['long_page_keeps_original_cursor_no_overlap_no_phantom_page'] = (
        len(first_titles) == 9 and len(carried['items']) == 8 and carried['listed'] == 9 and carried['cursor'] == p_wide.data['next_cursor']
        and cont.status == 'completed' and len(cont.data['items']) == 1 and cont.data['items'][0]['title'] not in first_titles
        and 'next_cursor' not in cont.data and 'warning' in (state_w or {}).get('previous_list', {}))
    full = Rig(root, 'full', extra=2)                       # 5 tasks: one page shows everything, there is no next page
    _, _, p_full, _ = await full.listed(sent=True, limit=20)
    _, carried_full = await full.previous()
    facts['complete_page_hands_over_no_cursor'] = carried_full is not None and carried_full['cursor'] is None and 'next_cursor' not in p_full.data

    # an OWNER-scoped page continues across REAL turns: the backend pins the owner to the verified cursor (this request, exact scope);
    # the model sends owner_ref null + the cursor, although the u-refs are reshuffled between the turns
    O = Rig(root, 'owner')
    ids_o = {**O.ids, **{t: O.L.seed(t, OTHER, d) for t, d in (('丁', 6), ('戊', 7))}}

    def with_members(binder, *pairs):
        base = O.L.context(LEADER, event=O.event(LEADER))
        pins = MemberPins()
        pins.bind(member_key(base.execution), MemberContext(tuple(MemberEntry(r, u, 'n' + r, 'N' + r, None, 'member') for r, u in pairs),
                                                           True, LEADER))
        return replace(binder(replace(base, member_pins=pins), {}), task_binder=binder)
    ids_of = lambda page: [i['task_id'] for i in page.data.get('items', [])]               # noqa: E731
    b1 = O.binder()
    c1 = with_members(b1, ('u1', OTHER), ('u2', MEMBER))
    o1 = await O.L.call(c1, 'list_tasks', listing(owner_ref='u1', limit=1))
    O.reply(b1, c1, sent=True)
    b2 = O.binder()
    c2 = with_members(b2, ('u1', MEMBER), ('u2', OTHER))                 # the SAME refs now name other members
    await asyncio.to_thread(b2.previous, c2.execution)
    block = ((await _task_state(c2, ())) or {}).get('previous_list', {})
    cursor = block.get('cursor')
    follow = lambda ctx, **kw: O.L.call(ctx, 'list_tasks', listing(limit=1, **kw))           # noqa: E731
    p2 = await follow(c2, owner_ref=None, cursor=cursor)
    p2_ref = await follow(c2, owner_ref='u2', cursor=cursor)                                # an explicit ref that still names the owner
    refused = [await follow(c2, owner_ref='u1', cursor=cursor)]                               # a ref that now names someone else
    refused += [await follow(c2, owner_ref=None, cursor=cursor, **change)
                for change in ({'statuses': ['blocked']}, {'sort_by': 'due_desc'}, {'due_after': O.L.iso(0)}, {'list_scope': 'my_tasks'})]
    refused.append(await follow(with_members(O.binder(), ('u1', OTHER)), owner_ref=None, cursor=cursor))   # no trusted previous page here
    everyone = await O.L.call(c2, 'list_tasks', listing(owner_ref=None, cursor=None, limit=20))
    facts['owner_scoped_page_continues_with_owner_ref_null_across_turns_and_reshuffled_refs'] = bool(
        ids_of(o1) == [ids_o['乙']] and cursor and cursor == o1.data.get('next_cursor') and block.get('owner_scoped') is True
        and ids_of(p2) == [ids_o['丁']] and ids_of(p2_ref) == [ids_o['丁']] and 'next_cursor' in p2.data)
    facts['owner_continuation_is_not_retargeted_spoofed_changed_or_inherited'] = bool(
        all(is_error(r, 'INVALID_ARGUMENT') for r in refused) and len(refused) == 6
        and ids_of(everyone) == [ids_o[t] for t in ('甲', '乙', '丙', '丁', '戊')])
    facts['owner_never_reaches_the_model_in_the_handoff'] = bool(
        set(block.get('filters', {})) == {'list_scope', 'statuses', 'due_after', 'due_before', 'overdue', 'sort_by', 'limit'}
        and f'<@{OTHER}>' not in json.dumps(block, ensure_ascii=False) and 'warning' not in block)

    # a DM page is handed over inside its own DM session only
    dm_binder = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))
    dm_ctx = dm_binder(L.context(MEMBER, dm=True, event=R.event(MEMBER, 'dm')), {})
    dm_page = await L.call(dm_ctx, 'list_tasks', listing(list_scope=None, limit=1))
    saved = L.store.prepare_dm_reply(dm_ctx.execution, {'dm_channel_id': DM_CHANNEL, 'event_key': dm_ctx.execution.event_key, 'question': '我的任務',
                                                         'bot_user_id': '99'}, '好的', snapshot=dm_ctx.provenance.snapshot(),
                                     session_source_ids=dm_ctx.execution.source_ids)
    dm_binder.persist(dm_ctx.execution, saved['delivery_id'])
    ack(L, saved['delivery_id'], '9200')
    again = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))
    again_ctx = again(L.context(MEMBER, dm=True, event=R.event(MEMBER, 'dm')), {})
    dm_prev = await asyncio.to_thread(again.previous, again_ctx.execution)
    channel_prev = await asyncio.to_thread(TaskBinder(L.store, surface=('channel', CHANNEL)).previous, L.context(MEMBER, event=R.event(MEMBER)).execution)
    facts['dm_page_stays_in_its_dm_session'] = (dm_page.status == 'completed' and dm_prev is not None and dm_prev['items'][0]['n'] == 1
                                               and channel_prev is None)

    # ------------------------------------------------------------------ TOOL06 receipt
    second_binder, second = R.turn(LEADER)
    refs = await L.refs(second)
    due = L.iso(9)
    changed = await L.call(second, 'update_task', upd('change_deadline', refs['乙'], due_at=due))
    receipt = second_binder.receipt(changed)
    with L.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET activation_state='awaiting_leader_decision',version=version+1 WHERE id=?", (ids['乙'],))
    paused = second_binder.receipt(changed)
    when = (receipt or '').split('截止時間改為 ')[-1].split('。')[0]       # P51: 'YYYY/MM/DD HH:MM' (+ ' UTC' only for the fallback)
    facts['update_receipt_is_truthful_localized_chinese'] = (
        changed.status == 'completed' and '「乙」' in receipt and f'<@{OTHER}>' in receipt and '進行中' in receipt and '截止時間改為' in receipt
        and re.fullmatch(r'\d{4}/\d\d/\d\d \d\d:\d\d( UTC)?', when) and 'Asia/Taipei' not in receipt and 'not_started' not in receipt
        and '+08:00' not in receipt and '暫停' not in receipt
        # the task moved on after the commit (newer version, now paused): the receipt shows NO data of that newer row
        and '暫停' not in paused and '「乙」' not in paused and f'<@{OTHER}>' not in paused and paused == '已調整任務截止時間。')

    # ------------------------------------------------------------------ a task CHANGE that may be committed is never a retryable failure
    async def attempt(actor, raiser=None):
        binder, ctx = R.turn(actor)
        target = (await L.refs(ctx))['丙']
        original = ops.update_task_checked
        if raiser is not None:
            def fake(*args, **kwargs):
                raise raiser
            ops.update_task_checked = fake
        try:
            result = await L.call(ctx, 'update_task', upd('cancel', target))
        finally:
            ops.update_task_checked = original
        return binder, result
    timed_out, r_timeout = await attempt(LEADER, TimeoutError())
    crashed, r_crash = await attempt(LEADER, RuntimeError('after commit?'))
    rolled_back, r_conflict = await attempt(LEADER, StorageError('VERSION_CONFLICT'))
    refused, r_role = await attempt(MEMBER)
    facts['maybe_committed_change_is_flagged_certain_refusals_are_not'] = (
        r_timeout.status == 'error' and timed_out.may_have_written() and r_crash.status == 'error' and crashed.may_have_written()
        and r_conflict.error_code == 'VERSION_CONFLICT' and not rolled_back.may_have_written()
        and r_role.status == 'error' and not refused.may_have_written() and second_binder.may_have_written()
        and L.row('SELECT status FROM tasks WHERE id=?', ids['丙'])['status'] != 'cancelled')

    # ------------------------------------------------------------------ TOOL07 end to end
    owner_binder = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))
    owner = owner_binder(L.context(MEMBER, dm=True, event='message:' + L.world.snowflake()), {})
    refs = await L.refs(owner)
    preview = await L.call(owner, 'record_task_progress', prog(refs['甲'], '完成一半', eta=L.iso(6)))
    facts['owner_dm_preview_is_awaiting_confirmation_with_backend_text'] = (
        preview.status == 'awaiting_confirmation' and len(owner_binder.previews) == 1 and owner_binder.receipt(preview) == PREVIEW_TEXT
        and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)
    pending_id = owner_binder.previews[0]
    queued = L.store.queue_confirmation_preview(owner.execution, pending_id, snapshot=owner.provenance.snapshot())
    content = L.row('SELECT content FROM artifacts WHERE id=?', queued['artifact_id'])['content']
    item = L.store.claim_delivery(queued['delivery_id'])            # re-evaluates the authority: the readable text must re-render
    controls = confirmation_controls(L.store, item['id'], item['lease_token'])
    L.store.start_delivery_attempt(item['id'], item['lease_token'])
    L.store.finish_delivery(item['id'], item['lease_token'], message_id='8001')
    pending_row = L.row('SELECT payload_digest FROM pending_actions WHERE id=?', pending_id)
    facts['preview_is_human_readable_owner_only_without_hash_or_uuid'] = (
        content.startswith('📝 **待確認：共享進度**\n\n工作：甲\n頻道：<#') and '\n期限：' in content and '\n狀態：' in content
        and '\n**要分享的內容**\n完成一半\n' in content and '誰能看到' not in content and '分享對象' not in content
        and '\n草稿版本：' in content and content.endswith('\n\n請核對以上內容，再按「確認此版本」。')
        and json.loads(L.row("SELECT result_json FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND idempotency_key=?",
                             'workflow-delivery:' + queued['delivery_id'])['result_json']).get('preview_format') == 6
        and '"shared_text"' not in content and pending_row['payload_digest'] not in content and pending_id not in content
        and queued['artifact_id'] not in content and '摘要' not in content
        and controls['can_confirm'] and controls['kind'] == 'progress_share'
        and L.row('SELECT visibility FROM resources WHERE id=?', queued['artifact_id'])['visibility'] == 'owner_only')
    # P51 (real DB): the ETA is shown as team local time in the zone pinned in the authority record; claim already re-rendered it
    from team_storage.time_display import DisplayClock
    eta_raw = json.loads(L.row('SELECT immutable_payload FROM pending_actions WHERE id=?', pending_id)['immutable_payload'])['data']['estimated_completion_at']
    fixed = json.loads(L.row("SELECT result_json FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND idempotency_key=?",
                             'workflow-delivery:' + queued['delivery_id'])['result_json'])
    from datetime import datetime
    from zoneinfo import ZoneInfo
    # independent conversion (stdlib only, not the formatter under test) of the stored UTC ETA into the pinned zone
    want_eta = (datetime.fromisoformat(eta_raw.replace('Z', '+00:00')).astimezone(ZoneInfo(fixed['display_zone'])).strftime('%Y/%m/%d %H:%M')
                if fixed.get('display_zone') else None)
    facts['progress_eta_is_localized_and_its_zone_is_pinned_in_the_authority_record'] = (
        want_eta and DisplayClock.pinned(fixed['display_zone']).format(eta_raw) == want_eta and f'預估完成：{want_eta}\n' in content
        and re.fullmatch(r'\d{4}/\d\d/\d\d \d\d:\d\d', want_eta) and eta_raw not in content and 'T' not in want_eta)

    base = {'guild_id': GUILD, 'actor_id': MEMBER, 'artifact_id': queued['artifact_id'], 'message_id': '8001'}
    meta = inspect_confirmation(L.store, base)
    yes = {**base, 'binding': meta['binding'], 'authorized_source_ids': [s['id'] for s in meta['sources']], 'event_id': '9001', 'action': 'yes'}
    try:
        act_confirmation(L.store, {**yes, 'actor_id': LEADER})
        leader_blocked = False
    except StorageError:
        leader_blocked = True
    confirmed = act_confirmation(L.store, yes)
    facts['only_the_owner_confirms_and_nothing_is_applied_yet'] = (
        meta['kind'] == 'progress_share' and leader_blocked and confirmed['state'] == 'confirmed'
        and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)

    before = L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲'])
    resolved = {**resolve_confirmation(L.store, base), 'guild_id': GUILD}
    applier, args = build_confirmed_progress_runtime(L.store, resolved, MEMBER, Auth())
    applied = await execute_tool_result('record_task_progress', json.dumps(args), applier)
    again_applied = await execute_tool_result('record_task_progress', json.dumps(args), applier)
    after = L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲'])
    facts['trusted_apply_records_once_and_replays'] = (
        applied.status == 'completed' and again_applied.status == 'completed' and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 1
        and after['version'] == before['version'] + 1 and after['due_at'] == before['due_at']
        and resolve_confirmation(L.store, base)['state'] == 'applied' and inspect_confirmation(L.store, base)['state'] == 'applied')

    leader = TaskBinder(L.store, surface=('dm', DM_CHANNEL), explicit_sources=(L.source,))(
        L.context(LEADER, dm=True, event='message:' + L.world.snowflake()), {})
    leader_refs = await L.refs(leader)
    read = await L.call(leader, 'get_task_progress', {'task_ref': leader_refs['甲']})
    facts['leader_reads_the_confirmed_progress_with_tool08'] = read.status == 'completed' and '完成一半' in json.dumps(read.data, ensure_ascii=False)

    # ------------------------------------------------------------------ wiring of the real entry points
    run_source = inspect.getsource(ask_channel.run)
    facts['ingress_functions_are_wired'] = (
        'task_binder' in run_source and 'persist' not in run_source
        and 'TaskBinder(' in inspect.getsource(ask_channel._answer_request_body) and 'binder.persist' in inspect.getsource(ask_channel._answer_request_body)
        and 'TaskBinder(' in inspect.getsource(ask_dm._answer_dm) and 'binder.persist' in inspect.getsource(ask_dm._answer_dm)
        and 'queue_confirmation_preview' in inspect.getsource(ask_dm._answer_dm) and 'progress_preview=single' in inspect.getsource(ask_dm._answer_dm)
        and inspect.getsource(ask_channel._answer_request_body).count('TASK_CHANGE_UNCONFIRMED') == 2
        and inspect.getsource(ask_channel._answer_request_body).index('STALE_JOB') < inspect.getsource(ask_channel._answer_request_body).index('if changed:')
        and 'resolve_confirmation' in inspect.getsource(apply_settings.apply_from_confirmation)
        and 'build_confirmed_progress_runtime' in inspect.getsource(apply_settings.apply_from_confirmation))
    return facts


def main():
    with TemporaryDirectory(prefix='task-ingress-') as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps(facts, ensure_ascii=False, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
