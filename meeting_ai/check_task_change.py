"""Offline integration walkthrough of P53: leader-reviewed change of an EXISTING task.

    python -m meeting_ai.check_task_change

Real SQLite (a temporary DB), the real trusted binder / services / P45 state / P06 evidence capture of an ARCHIVED synthetic
command, the real reply preparation + outbox lease/ACK and the real storage decision module (``team_storage.task_change``).
Only Discord is simulated (a fake live-ACL authorizer; the Node click transport is covered by voice_bot/test/task_change.test.js).
All data is synthetic; no network, no secrets, no real DB. No model is called and no wording is parsed: the typed tool arguments
are given directly. Exit code 0 only if every fact is true.
"""
import asyncio
import json
import sqlite3
import sys
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlite_api import SQLiteStore
from team_storage import task_change as tc, task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, utc
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import bind_operation, user_scope, validate_scope
from . import ask_channel
from .ask_channel import _task_state
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER, World
from .evidence import capture_observed_message, observe_result_resources
from .task_contract import UpdateTaskArgs
from .task_services import CHANGE_BIND_FAILED_TEXT, CHANGE_REFUSED_TEXT, CHANGE_TOOL, TaskBinder
from .tool_context import PrivateAudience, ToolContext
from .tools import execute_tool_result

BOT, MEMBER, OTHER, THIRD = '99', '31', '32', '33'


class Rig:
    """One synthetic team driven only through the real store / runtime APIs."""

    def __init__(self, root, name):
        self.world = World(Path(root) / name)
        self.world.archive = SQLiteStore(self.world.store.path)
        self.store, self.team, self.source = self.world.store, self.world.team, self.world.source
        self.n = 0

    # ---- plumbing
    async def auth(self, requested):
        return SourceAccessResult('allow', None, tuple(requested))

    async def owner_check(self, owner, sources):
        return SourceAccessResult('allow', None, tuple(sources))

    def post(self, actor, text):
        mid = self.world.snowflake()
        self.world.archive.save_message(int(mid), int(GUILD), int(CHANNEL), int(actor), f'<@{BOT}> {text}', self.store.now())
        return mid

    def context(self, actor, event, *, dm=False):
        scope = user_scope(self.store, guild_id=GUILD, actor_id=actor, event_key=event, source_ids=(self.source,))
        trace = ProvenanceTracker(scope.team_id)
        if dm:
            trace.observe_private(actor)

        async def history():
            return []
        return ToolContext(history, execution=scope, provenance=trace, mode='direct', authorize_sources=self.auth,
                           bind_operation=partial(bind_operation, self.store), check_execution=partial(validate_scope, self.store),
                           observe_resources=partial(observe_result_resources, self.store),
                           capture_message=partial(capture_observed_message, self.store),
                           private_audience=PrivateAudience(scope, trace) if dm else None)

    def seed(self, title, owner, days):
        due = utc(self.world.clock() + timedelta(days=days))
        return self.store.assign_task(self.team, LEADER, title, title, owner, due, source_ids=(self.source,),
                                      assignment_event_key='seed-' + title, owner_source_access='allow')['id']

    def iso(self, days):
        return utc(self.world.clock() + timedelta(days=days))

    def rows(self, sql, *args):
        return self.world.rows(sql, *args)

    def task(self, task_id):
        return self.rows('SELECT * FROM tasks WHERE id=?', task_id)[0]

    def count(self, sql, *args):
        return self.rows(sql, *args)[0]['n']

    def ledger(self, tool):
        return self.count('SELECT count(*) AS n FROM operation_requests WHERE tool_name=?', tool)

    # ---- one request turn
    async def turn(self, actor, say, *, event=None, dm=False):
        mid = event or self.post(actor, say)
        binder = TaskBinder(self.store, owner_checker=self.owner_check, surface=('channel', CHANNEL))
        ctx = binder(self.context(actor, 'message:' + mid, dm=dm), {})
        ctx = replace(ctx, task_binder=binder)
        state = await _task_state(ctx, ())
        refs = {i['title']: i['ref'] for i in ((state or {}).get('task_candidates') or {}).get('items', [])}
        return binder, ctx, refs, mid

    async def propose(self, actor, say, title, action, *, owner=None, due=None, event=None, ref=None):
        binder, ctx, refs, mid = await self.turn(actor, say, event=event)
        handler = binder.change_handler(ctx)
        if ref is None and title in self.ids:       # a closed task is not in the P45 block: the listing's keyed ref is the same HMAC ref
            ref = refs.get(title) or ops.task_ref(self.store, ctx.execution, self.ids[title], self.task(self.ids[title])['version'])
        args = UpdateTaskArgs(action=action, task_ref=ref or 'zz', new_owner_mention=owner, due_at=due)
        return binder, ctx, await handler(args), mid

    def request(self, ctx, mid):
        scope = ctx.execution
        return {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': scope.actor_id, 'event_key': scope.event_key, 'bot_user_id': BOT,
                'question': 'q ' + scope.event_key, 'private': False, 'transport': 'reply', 'message_id': mid}

    def prepare(self, binder, ctx, text, mid):
        """The reply exactly as ask_channel prepares it: the trusted bind callback rides in the SAME transaction."""
        bind = binder.change_binder(ctx.execution, CHANNEL, text)
        return self.store.prepare_reply(self.request(ctx, mid), text, provenance=ctx.provenance.snapshot(), **({'bind': bind} if bind else {}))

    def deliver(self, binder, ctx, text, mid, *, sent=True):
        """prepare_reply (real, atomic bind) -> the FIRST outbox claim (controls) -> ACK like the outbox: -> the facts of that delivery."""
        proposal, scope, controls, provider = binder.change, ctx.execution, None, None
        out = self.prepare(binder, ctx, text, mid)
        if sent:
            self.n += 1
            provider = str(9000 + self.n)
            item = self.store.claim_delivery(out['delivery_id'])
            controls = tc.change_controls(self.store, item['id'], item['lease_token'])
            self.store.start_delivery_attempt(item['id'], item['lease_token'])
            self.store.finish_delivery(item['id'], item['lease_token'], message_id=provider)
        return {'proposal': proposal, 'delivery': out['delivery_id'], 'provider': provider, 'controls': controls, 'text': text, 'mid': mid,
                'binder': binder, 'ctx': ctx}

    async def staged(self, actor, say, title, action, **kw):
        binder, ctx, text, mid = await self.propose(actor, say, title, action, **kw)
        return self.deliver(binder, ctx, text, mid)

    # ---- the click (storage side of the Node handler)
    def look(self, actor, p, *, message=None, channel=CHANNEL):
        return tc.inspect_change(self.store, {'guild_id': GUILD, 'actor_id': actor, 'proposal_id': p['proposal'],
                                              'message_id': message or p['provider'], 'channel_id': channel})

    def act(self, actor, p, action, seen, *, sources=None, owner_access=None, checked=None):
        ids = sorted(s['id'] for s in seen['sources'])
        self.n += 1
        return tc.act_change(self.store, {'guild_id': GUILD, 'actor_id': actor, 'proposal_id': p['proposal'], 'message_id': p['provider'],
                                          'channel_id': CHANNEL, 'event_id': str(7000 + self.n), 'action': action, 'binding': seen['binding'],
                                          'authorized_source_ids': ids if sources is None else sources, 'owner_access': owner_access,
                                          'owner_checked_source_ids': (ids if owner_access else []) if checked is None else checked})


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except StorageError as exc:
        return str(exc.error_code)
    except sqlite3.IntegrityError:
        return 'INTEGRITY'
    return None


async def walkthrough(root):
    facts = {}
    R = Rig(root, 'main')
    R.ids = ids = {t: R.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 4), ('丙', MEMBER, 5), ('丁', MEMBER, 6), ('戊', OTHER, 7))}
    base = {t: R.count('SELECT count(*) AS n FROM task_changes WHERE task_id=?', i) for t, i in ids.items()}
    grew = lambda t: R.count('SELECT count(*) AS n FROM task_changes WHERE task_id=?', ids[t]) - base[t]  # noqa: E731

    # ------------------------------------------------------------------ exposure
    binder, ctx, refs, _ = await R.turn(MEMBER, '提議')
    local = ask_channel._local_tools(ctx, {'user_id': MEMBER, 'username': ''}, 'q', None, None, False)
    tool = local.get(CHANGE_TOOL)
    facts['tool_is_a_first_only_write_strict_native_function'] = (
        tool is not None and tool.first_only and tool.effect == 'write' and tool.definition['strict'] is True and tool.definition['name'] == CHANGE_TOOL)
    dm_binder, dm_ctx, _, _ = await R.turn(MEMBER, '私訊', dm=True)
    bare = ask_channel._local_tools(replace(ctx, task_binder=None), {'user_id': MEMBER, 'username': ''}, 'q', None, None, False)
    facts['not_offered_in_a_dm_or_without_the_task_binder'] = (
        dm_binder.change_handler(dm_ctx) is None and CHANGE_TOOL not in bare and TaskBinder(R.store).change_handler(ctx) is None)

    # ------------------------------------------------------------------ member proposes: stage + preview, the task is untouched
    before = R.task(ids['甲'])
    p = await R.staged(MEMBER, '這項可能要取消', '甲', 'cancel')
    stage = R.rows('SELECT * FROM operation_requests WHERE tool_name=?', tc.STAGE_TOOL)
    record = json.loads(stage[0]['result_json'])
    facts['proposal_writes_only_the_sealed_stage_and_preview_never_the_task'] = (
        len(stage) == 1 and R.task(ids['甲']) == before and grew('甲') == 0 and R.ledger(tc.DECISION_TOOL) == 0 and R.ledger(tc.PREVIEW_TOOL) == 1)
    facts['preview_shows_old_new_task_proposer_and_expiry_in_team_local_time'] = (
        p['text'] == tc.preview_text(record) and '「甲」' in p['text'] and f'<@{MEMBER}>' in p['text'] and '已取消' in p['text']
        and '尚未修改任務' in p['text'] and record['display_zone'] == 'Asia/Taipei' and 'UTC' not in p['text'] and p['text'].count('2026/') >= 3)
    facts['stage_seals_leader_epoch_task_version_sources_and_evidence'] = (
        record['leader_id'] == LEADER and record['epoch'] == R.rows('SELECT version FROM teams WHERE id=?', R.team)[0]['version']
        and record['task_version'] == before['version'] and record['source_ids'] == [R.source] and bool(record['evidence_id'])
        and record['expires_at'] > record['created_at'] and stage[0]['request_digest'].startswith('hmac-sha256:'))
    facts['buttons_only_for_the_sealed_acked_reply'] = (
        p['controls'] is not None and p['controls']['kind'] == 'task_change' and p['controls']['proposal_id'] == p['proposal'])
    b0, c0, _, m0 = await R.turn(LEADER, '一般問答')
    out0 = R.store.prepare_reply(R.request(c0, m0), '一般回答', provenance=c0.provenance.snapshot())
    item0 = R.store.claim_delivery(out0['delivery_id'])
    facts['an_ordinary_reply_gets_no_buttons'] = tc.change_controls(R.store, item0['id'], item0['lease_token']) is None
    _, _, again, _ = await R.propose(MEMBER, 'x', '甲', 'cancel', event=p['mid'])
    _, _, other, _ = await R.propose(MEMBER, 'x', '甲', 'change_deadline', due=R.iso(9), event=p['mid'])
    facts['stage_is_idempotent_per_event_and_other_values_conflict'] = again == p['text'] and other == CHANGE_REFUSED_TEXT and R.ledger(tc.STAGE_TOOL) == 1

    # ------------------------------------------------------------------ who may propose, which values
    leader_refs = (await R.turn(LEADER, 'l'))[2]
    _, _, foreign, _ = await R.propose(MEMBER, '改別人的', None, 'cancel', ref=leader_refs['乙'])
    _, _, junk, _ = await R.propose(MEMBER, '亂 ref', None, 'cancel', ref='tffffffffffff')
    facts['member_cannot_propose_another_members_task_and_a_forged_ref_stages_nothing'] = foreign is None and junk is None and R.ledger(tc.STAGE_TOOL) == 1
    refused = [(await R.propose(MEMBER, 's', '丙', 'change_deadline', due=R.iso(-1)))[2],
               (await R.propose(MEMBER, 's', '丙', 'cancel', due=R.iso(2)))[2],
               (await R.propose(MEMBER, '改派 <@98>', '丙', 'reassign', owner='<@98>'))[2],
               (await R.propose(MEMBER, '只是討論', '丙', 'reassign', owner=f'<@{THIRD}>'))[2]]
    facts['invalid_values_never_stage_a_proposal'] = refused == [CHANGE_REFUSED_TEXT] * 4 and R.ledger(tc.STAGE_TOOL) == 1

    # ------------------------------------------------------------------ the delivered preview is the only binding
    b2, c2, t2, m2 = await R.propose(MEMBER, '尚未送出', '丙', 'cancel')
    unsent = R.deliver(b2, c2, t2, m2, sent=False)
    facts['an_unsent_preview_cannot_be_decided'] = code(R.look, LEADER, {**unsent, 'provider': '9999'}) == 'INVALID_EVIDENCE'
    facts['the_very_first_outbox_claim_already_sees_the_controls'] = p['controls'] is not None and p['controls']['proposal_id'] == p['proposal']

    def tables():
        return tuple(R.count(f'SELECT count(*) AS n FROM {t}') for t in ('deliveries', 'artifacts', 'conversation_messages', 'delivery_attempts'))
    previews = R.ledger(tc.PREVIEW_TOOL)
    replay = R.prepare(p['binder'], p['ctx'], p['text'], p['mid'])
    facts['replaying_the_reply_is_idempotent_and_keeps_the_single_seal'] = (
        replay['delivery_id'] == p['delivery'] and R.ledger(tc.PREVIEW_TOOL) == previews and R.ledger(tc.STAGE_TOOL) == 2)
    b3, c3, t3, m3 = await R.propose(MEMBER, '原子綁定', '丙', 'cancel')
    marks, hook = tables(), b3.change_binder(c3.execution, CHANNEL, t3)
    refusal = code(R.store.prepare_reply, R.request(c3, m3), t3 + ' ', provenance=c3.provenance.snapshot(), bind=hook)
    facts['a_refused_binding_rolls_back_the_whole_reply_and_its_outbox_row'] = (
        refusal == 'INVALID_EVIDENCE' and b3.change_refused and tables() == marks and R.ledger(tc.PREVIEW_TOOL) == previews
        and R.count('SELECT count(*) AS n FROM deliveries WHERE dedupe_key=?', 'answer:' + c3.execution.event_key) == 0)
    honest = R.store.prepare_reply(R.request(c3, m3), CHANGE_BIND_FAILED_TEXT, provenance=c3.provenance.snapshot())
    item3 = R.store.claim_delivery(honest['delivery_id'])
    facts['after_a_refusal_the_honest_text_is_sent_without_any_controls'] = (
        '沒有提出變更提案' in CHANGE_BIND_FAILED_TEXT and tc.change_controls(R.store, item3['id'], item3['lease_token']) is None
        and R.rows('SELECT content FROM artifacts WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', honest['delivery_id'])[0]['content']
        == CHANGE_BIND_FAILED_TEXT)
    seen = R.look(LEADER, p)
    facts['leader_sees_an_open_decision_with_the_exact_sources_and_a_binding'] = (
        seen['state'] == 'open' and [s['id'] for s in seen['sources']] == [R.source] and seen['sources'][0]['channel_id'] == CHANNEL
        and seen['owner_check'] is None and isinstance(seen['binding'], str))
    facts['another_message_channel_or_id_is_never_the_preview'] = (
        code(R.look, LEADER, p, message='123') == 'INVALID_EVIDENCE' and code(R.look, LEADER, p, channel='701') == 'INVALID_EVIDENCE'
        and code(R.look, LEADER, {'proposal': 'not-an-id', 'provider': p['provider']}) == 'INVALID_EVIDENCE')
    nl = R.look(THIRD, p)
    facts['a_non_leader_learns_nothing_and_cannot_act_not_even_the_proposer'] = (
        nl['state'] == 'not_leader' and '甲' not in nl['message'] and code(R.act, THIRD, p, 'yes', seen) == 'ROLE_REQUIRED'
        and code(R.act, MEMBER, p, 'yes', seen) == 'ROLE_REQUIRED' and R.ledger(tc.DECISION_TOOL) == 0 and R.task(ids['甲']) == before)
    facts['source_set_must_equal_the_sealed_lineage_exactly'] = (
        code(R.act, LEADER, p, 'yes', seen, sources=[]) == 'ACCESS_DENIED_USER'
        and code(R.act, LEADER, p, 'yes', seen, sources=[R.source, 'extra']) == 'ACCESS_DENIED_USER'
        and R.ledger(tc.DECISION_TOOL) == 0 and R.task(ids['甲']) == before)
    facts['wrong_binding_or_action_changes_nothing'] = (
        code(R.act, LEADER, p, 'yes', {**seen, 'binding': 'hmac-sha256:00'}) == 'INVALID_EVIDENCE'
        and code(R.act, LEADER, p, 'maybe', seen) == 'INVALID_ARGUMENT' and R.ledger(tc.DECISION_TOOL) == 0)

    # ------------------------------------------------------------------ approve: the shared TOOL06 core, one decision
    done = R.act(LEADER, p, 'yes', seen)
    after = R.task(ids['甲'])
    logged = R.rows('SELECT actor_id,reason,command_event_key FROM task_changes WHERE task_id=? ORDER BY changed_at DESC,rowid DESC LIMIT 1', ids['甲'])[0]
    facts['approval_applies_through_the_tool06_core_with_cas_and_audit'] = (
        done['state'] == 'applied' and after['status'] == 'cancelled' and after['version'] == before['version'] + 1 and grew('甲') == 1
        and logged['actor_id'] == LEADER and logged['reason'] == 'change_approved:cancel' and logged['command_event_key'] == 'task-change:' + p['proposal']
        and '已核准並套用' in done['message'] and '「甲」' in done['message'] and R.ledger(tc.DECISION_TOOL) == 1)
    state_of = lambda: (R.task(ids['甲']), grew('甲'), R.ledger(tc.DECISION_TOOL), R.ledger(tc.PREVIEW_TOOL), R.ledger(tc.STAGE_TOOL))  # noqa: E731
    frozen = state_of()
    repeats = [R.act(LEADER, p, 'yes', seen), R.act(LEADER, p, 'no', seen), R.look(LEADER, p)]
    facts['first_click_gets_the_facts_repeats_get_a_generic_receipt_and_no_side_effects'] = (
        '「甲」' in done['message'] and all(x == {'state': 'applied', 'message': tc.RECEIPT_TEXT['applied']} for x in repeats)
        and all('甲' not in x['message'] for x in repeats) and state_of() == frozen)
    outsiders = [R.look(THIRD, p), R.look(MEMBER, p)]
    facts['a_non_leader_after_the_decision_learns_nothing_and_cannot_act'] = (
        all(o == {'state': 'not_leader', 'message': tc.ROLE_TEXT['not_leader']} for o in outsiders)
        and code(R.act, THIRD, p, 'yes', seen) == 'ROLE_REQUIRED' and code(R.act, MEMBER, p, 'no', seen) == 'ROLE_REQUIRED' and state_of() == frozen)
    facts['a_repeat_without_the_fresh_source_proof_gets_nothing'] = code(R.act, LEADER, p, 'yes', seen, sources=[]) == 'ACCESS_DENIED_USER' and state_of() == frozen

    def second_decision():
        with R.store.connection(write=True) as c:
            tc._put(R.store, c, R.team, tc.DECISION_PREFIX + p['proposal'], tc.DECISION_TOOL, LEADER, {'state': 'rejected'}, ids['甲'])
    facts['one_decision_per_proposal_is_a_database_guarantee'] = code(second_decision) == 'INTEGRITY' and R.ledger(tc.DECISION_TOOL) == 1

    # ------------------------------------------------------------------ reject = no change
    r = await R.staged(MEMBER, '丙也許要取消', '丙', 'cancel')
    seen_r = R.look(LEADER, r)
    rejected = R.act(LEADER, r, 'no', seen_r)
    facts['reject_changes_nothing_and_is_terminal'] = (
        r['controls'] is not None and rejected['state'] == 'rejected' and R.task(ids['丙'])['status'] != 'cancelled' and grew('丙') == 0
        and R.act(LEADER, r, 'yes', seen_r)['state'] == 'rejected' and R.task(ids['丙'])['status'] != 'cancelled' and grew('丙') == 0)

    # ------------------------------------------------------------------ reassign: owner id from the proposer's command + live owner check
    n_decisions = R.ledger(tc.DECISION_TOOL)
    g = await R.staged(MEMBER, f'丁也許可以請 <@{THIRD}> 接手', '丁', 'reassign', owner=f'<@{THIRD}>')
    seen_g = R.look(LEADER, g)
    facts['reassign_needs_the_live_owner_check_over_exactly_the_sealed_sources'] = (
        seen_g['owner_check'] == THIRD and code(R.act, LEADER, g, 'yes', seen_g) == 'INVALID_EVIDENCE'
        and code(R.act, LEADER, g, 'yes', seen_g, owner_access='allow', checked=[]) == 'INVALID_EVIDENCE'
        and code(R.act, LEADER, g, 'yes', seen_g, owner_access='maybe') == 'INVALID_EVIDENCE'
        and R.task(ids['丁'])['owner_user_id'] == MEMBER and R.ledger(tc.DECISION_TOOL) == n_decisions)
    moved = R.act(LEADER, g, 'yes', seen_g, owner_access='allow')
    facts['approved_reassign_moves_the_owner_and_stays_active'] = (
        moved['state'] == 'applied' and R.task(ids['丁'])['owner_user_id'] == THIRD and R.task(ids['丁'])['activation_state'] == 'active'
        and f'<@{THIRD}>' in moved['message'])
    d = await R.staged(LEADER, f'戊 改給 <@{MEMBER}>', '戊', 'reassign', owner=f'<@{MEMBER}>')
    paused = R.act(LEADER, d, 'yes', R.look(LEADER, d), owner_access='deny')
    facts['an_owner_without_access_pauses_the_task_like_the_direct_command'] = (
        paused['state'] == 'applied' and R.task(ids['戊'])['owner_user_id'] == MEMBER and R.task(ids['戊'])['activation_state'] != 'active'
        and '暫停' in paused['message'])

    # ------------------------------------------------------------------ stale task / history / expiry
    due = R.iso(12)
    h = await R.staged(LEADER, '乙的期限也許延後', '乙', 'change_deadline', due=due)
    seen_h = R.look(LEADER, h)
    R.store.update_task(R.team, ids['乙'], LEADER, R.task(ids['乙'])['version'], {'description': 'edited after the proposal'},
                        event_key='direct-edit', reason='edit')
    stale_act = R.act(LEADER, h, 'yes', seen_h)
    facts['a_task_change_after_staging_makes_the_proposal_stale_without_a_write'] = (
        stale_act['state'] == 'stale' and R.task(ids['乙'])['due_at'] != due and R.look(LEADER, h)['state'] == 'stale'
        and R.act(LEADER, h, 'yes', seen_h)['state'] == 'stale')
    k = await R.staged(LEADER, '重開需要新期限', '甲', 'reopen', due=R.iso(15))
    seen_k = R.look(LEADER, k)
    R.world.bump_history()
    facts['a_source_history_change_stales_the_proposal'] = (
        R.look(LEADER, k)['state'] == 'stale' and R.act(LEADER, k, 'yes', seen_k)['state'] == 'stale' and R.task(ids['甲'])['status'] == 'cancelled')
    x = await R.staged(LEADER, '取消乙', '乙', 'cancel')
    seen_x = R.look(LEADER, x)
    R.world.clock.advance(hours=7)
    expired = R.act(LEADER, x, 'yes', seen_x)
    facts['an_expired_proposal_is_terminal_and_never_applies'] = (
        expired['state'] == 'expired' and R.task(ids['乙'])['status'] != 'cancelled' and R.look(LEADER, x)['state'] == 'expired')

    due_before = R.task(ids['戊'])['due_at']
    soon = await R.staged(LEADER, '戊期限提前', '戊', 'change_deadline', due=R.iso(2 / 24))
    seen_s = R.look(LEADER, soon)
    R.world.clock.advance(hours=3)                                   # the proposed deadline passes; the proposal itself has not expired
    passed = R.act(LEADER, soon, 'yes', seen_s)
    facts['a_proposed_deadline_that_passed_before_approval_is_stale_and_never_applied'] = (
        passed['state'] == 'stale' and R.task(ids['戊'])['due_at'] == due_before and R.look(LEADER, soon)['state'] == 'stale')

    # ------------------------------------------------------------------ tamper
    t = await R.staged(LEADER, '丁也許取消', '丁', 'cancel')
    with R.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET result_json=replace(result_json,'cancel','reopen') WHERE idempotency_key=?", (tc.STAGE_PREFIX + t['proposal'],))
    facts['a_tampered_stage_fails_closed'] = code(R.look, LEADER, t) == 'INVALID_EVIDENCE'
    s2 = await R.staged(LEADER, '丙改期限', '丙', 'change_deadline', due=R.iso(20))
    with R.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET result_json=replace(result_json,'\"channel_id\":\"700\"','\"channel_id\":\"701\"') WHERE idempotency_key=?",
                  (tc.PREVIEW_PREFIX + s2['proposal'],))
    facts['a_tampered_preview_binding_fails_closed'] = code(R.look, LEADER, s2) == 'INVALID_EVIDENCE'

    # ------------------------------------------------------------------ the direct leader command stays immediate
    binder_d, ctx_d, refs_d, _ = await R.turn(LEADER, '直接取消')
    staged_before = R.ledger(tc.STAGE_TOOL)
    direct = await execute_tool_result('update_task', json.dumps({'action': 'cancel', 'task_ref': refs_d['丙'], 'new_owner_mention': None, 'due_at': None}), ctx_d)
    facts['direct_leader_update_task_is_still_immediate_without_confirmation'] = (
        direct.status == 'completed' and R.task(ids['丙'])['status'] == 'cancelled' and R.ledger(tc.STAGE_TOOL) == staged_before)

    # ------------------------------------------------------------------ leadership epoch
    R2 = Rig(root, 'epoch')
    R2.ids = {'甲': R2.seed('甲', MEMBER, 3), '乙': R2.seed('乙', OTHER, 4)}
    e3 = await R2.staged(LEADER, '取消乙', '乙', 'cancel')
    seen_e3 = R2.look(LEADER, e3)
    first = R2.act(LEADER, e3, 'yes', seen_e3)                       # decided BEFORE the transfer
    e2 = await R2.staged(MEMBER, '轉移前的提案', '甲', 'cancel')    # still open at the transfer
    seen_e = R2.look(LEADER, e2)
    frozen2 = lambda: (R2.task(R2.ids['乙']), R2.task(R2.ids['甲']), R2.ledger(tc.DECISION_TOOL),  # noqa: E731
                       R2.count('SELECT count(*) AS n FROM task_changes'))
    mark2 = frozen2()
    R2.store.configure_team(GUILD, OTHER)
    gone = [R2.look(LEADER, e3), R2.look(OTHER, e3)]
    facts['after_a_decision_a_demoted_or_new_leader_learns_nothing_and_nothing_happens'] = (
        '「乙」' in first['message'] and all(g == {'state': 'stale_leader', 'message': tc.ROLE_TEXT['stale_leader']} for g in gone)
        and code(R2.act, LEADER, e3, 'yes', seen_e3) == 'ROLE_REQUIRED' and code(R2.act, OTHER, e3, 'no', seen_e3) == 'ROLE_REQUIRED'
        and frozen2() == mark2)
    facts['a_leader_transfer_kills_the_proposal_for_the_old_and_the_new_leader'] = (
        R2.look(LEADER, e2)['state'] == 'stale_leader' and R2.look(OTHER, e2)['state'] == 'stale_leader'
        and code(R2.act, LEADER, e2, 'yes', seen_e) == 'ROLE_REQUIRED' and code(R2.act, OTHER, e2, 'yes', seen_e) == 'ROLE_REQUIRED'
        and R2.task(R2.ids['甲'])['status'] != 'cancelled' and frozen2() == mark2)
    return facts


def main():
    with TemporaryDirectory(prefix='task-change-') as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps(facts, ensure_ascii=False, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
