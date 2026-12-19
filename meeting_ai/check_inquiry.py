"""P21 regression: the progress-inquiry cycle (``team_storage.inquiries``) and the DM ``acknowledge_inquiry`` / Reply-only report path.

Synthetic temp databases only: no network, keys, Discord or live data, and NO model: the tool adapter is driven with structured
arguments exactly as the model would send them (the model alone decides intent; nothing here reads language). Reminders go through
the REAL P22 scheduler with a handler that does what P23 will do (``ensure_open_inquiry`` + one synthetic queued delivery); a
"send" is simulated by marking the delivery sent and calling the same ``note_inquiry_sent`` that ``finish_delivery`` calls (the
production outbox needs signed delivery authority, which P23 owns). Live DM / signed delivery are P23."""
import asyncio
import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from team_storage import TeamStore, inquiries
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from . import ask_channel, ask_dm, task_dm_lookup as D
from .check_scheduler import M, OTHER, OWNER, assign, at, edit, jobs, new_world, record, rows, run
from .check_task_cross_channel import DM, seed, text_of
from .check_task_dm_resolution import Model, report
from .check_task_resolution_runtime import DM_CHANNEL, LEADER, FakeAuthorizer, GUILD
from .check_task_services import BOT, MEMBER, Lab
from .task_dm_lookup import (INQUIRY_ACKED, INQUIRY_MANY, INQUIRY_NONE, INQUIRY_STALE, NEED_TARGET, AckArgs, ReportArgs,
                             _Adapter, progress_tools)

ACK = json.dumps({'reply_kind': 'acknowledged'})


class Reminder:
    """The P23-shaped handler: ensure the open inquiry, then insert ONE queued task_notice DM delivery bound to job + inquiry."""

    def __init__(self, world):
        self.world, self.made = world, []

    def __call__(self, store, c, fire):
        found = inquiries.ensure_open_inquiry(c, fire.job, task=fire.task, settings=fire.settings)
        tag, now = uuid.uuid4().hex[:10], store.now()
        store.resource(c, 'art-' + tag, fire.job['team_id'], 'artifact', sources=(self.world.source,))
        store.insert(c, 'artifacts', id='art-' + tag, team_id=fire.job['team_id'], purpose='task_notice', task_id=fire.task['id'],
                     content='synthetic', destination_kind='dm', destination_id=fire.job['owner_user_id'], content_digest='d' + tag)
        store.insert(c, 'deliveries', id='del-' + tag, team_id=fire.job['team_id'], artifact_id='art-' + tag, job_id=fire.job['id'],
                     inquiry_id=found['inquiry']['id'], state='queued', available_at=now, provider_nonce='n' + tag,
                     dedupe_key='del-' + tag, created_at=now, transport_kind='dm')
        self.made.append(('del-' + tag, found))


def extra_delivery(world, task, inquiry_id, job_id, destination, transport):
    """A further synthetic delivery of the same job/inquiry to another recipient / transport (never sent by itself)."""
    tag, now, store = uuid.uuid4().hex[:10], world.store.now(), world.store
    with store.connection(write=True) as c:
        store.resource(c, 'art-' + tag, world.team, 'artifact', sources=(world.source,))
        store.insert(c, 'artifacts', id='art-' + tag, team_id=world.team, purpose='task_notice', task_id=task, content='synthetic',
                     destination_kind='dm', destination_id=destination, content_digest='d' + tag)
        store.insert(c, 'deliveries', id='del-' + tag, team_id=world.team, artifact_id='art-' + tag, job_id=job_id, inquiry_id=inquiry_id,
                     state='queued', available_at=now, provider_nonce='n' + tag, dedupe_key='del-' + tag, created_at=now,
                     transport_kind=transport)
    return 'del-' + tag


def mark_sent(world, delivery_id, message_id):
    """Discord accepted it: the same receipt hook ``finish_delivery`` runs. -> True when the no_response clock started."""
    with world.store.connection(write=True) as c:
        now = world.store.now()
        c.execute("UPDATE deliveries SET state='sent',provider_message_id=?,sent_at=?,processing_state='stopped' WHERE id=?",
                  (message_id, now, delivery_id))
        return inquiries.note_inquiry_sent(c, c.execute('SELECT * FROM deliveries WHERE id=?', (delivery_id,)).fetchone(), now)


def inquiry_rows(world, task):
    return rows(world, 'SELECT * FROM inquiries WHERE task_id=? ORDER BY rowid', task)


def reminded(world, name, hours=2, owner=OWNER):
    """A task, its reminder fired through the scheduler -> (task, handler)."""
    due = world.clock() + timedelta(hours=hours)
    task = assign(world, name, due, owner)
    world.store.replan_scheduled_jobs()
    at(world, due - M(59))
    handler = Reminder(world)
    run(world, handler)
    return task, handler, due


def request(message_id, member=OWNER):
    return {'guild_id': GUILD, 'member_id': member, 'dm_channel_id': DM_CHANNEL, 'event_key': 'message:1', 'bot_user_id': '99',
            'question': 'x', **({'inquiry_reply_message_id': message_id} if message_id else {})}


def adapter(world, actor=OWNER, *, reply=None, decision='allow'):
    binder = SimpleNamespace(store=world.store, lazy=lambda bounded: FakeAuthorizer(decision), inquiry_reply=reply, observed=set(), issued=set())
    context = SimpleNamespace(execution=world.scope(actor))
    return _Adapter(binder, context)


def call(a, arguments=ACK):
    return asyncio.run(a.acknowledge(AckArgs, arguments))


def helper_checks(root):
    facts = {}
    w = new_world(root, 'helper', [120, 60])
    due = w.clock() + M(90)                                  # the 120 offset is already missed: one combined job now, 60 later
    t = assign(w, 'helper', due)
    w.store.replan_scheduled_jobs()
    first, second = jobs(w, t)
    # concurrent writers (two workers) racing for the same task's open inquiry: exactly one row
    def attempt(job):
        with w.store.connection(write=True) as c:
            return inquiries.ensure_open_inquiry(c, job)['inquiry']['id']
    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(attempt, (first, second)))
    facts['concurrent_workers_share_one_open_inquiry'] = len(set(ids)) == 1 and len(inquiry_rows(w, t)) == 1
    inquiry = inquiry_rows(w, t)[0]
    facts['inquiry_starts_unsent_and_unanswered'] = (inquiry['state'] == 'awaiting_reply' and inquiry['sent_at'] is None
                                                     and inquiry['reply_received_at'] is None and inquiry['followup_count'] == 0
                                                     and inquiry['owner_id'] == OWNER)
    # sent_at / reply / count survive the next offset's ensure
    with w.store.connection(write=True) as c:
        c.execute("UPDATE inquiries SET sent_at='2026-12-09T11:00:00.000Z',reply_received_at='2026-12-09T11:05:00.000Z',"
                  "followup_count=2,state='reply_received' WHERE id=?", (inquiry['id'],))
        again = inquiries.ensure_open_inquiry(c, second)
    kept = inquiry_rows(w, t)[0]
    facts['next_offset_keeps_first_sent_reply_and_count'] = (not again['created'] and kept['sent_at'] == '2026-12-09T11:00:00.000Z'
        and kept['reply_received_at'] == '2026-12-09T11:05:00.000Z' and kept['followup_count'] == 2 and kept['state'] == 'reply_received'
        and again['binding'] == {'inquiry_id': inquiry['id'], 'job_id': second['id'], 'task_id': t, 'owner_id': OWNER,
                                 'task_version': second['task_version'], 'settings_version': second['settings_version'],
                                 'offsets_json': second['offsets_json']})
    # a job that no longer matches reality is refused (the scheduler turns STALE_JOB into a stale job), a non-reminder is invalid
    edit(w, t, {'title': 'renamed'}, 'k-title')
    try:
        with w.store.connection(write=True) as c:
            inquiries.ensure_open_inquiry(c, second)
        stale = False
    except StorageError as exc:
        stale = str(exc.error_code) == 'STALE_JOB'
    try:
        with w.store.connection(write=True) as c:
            inquiries.ensure_open_inquiry(c, {**second, 'kind': 'followup'})
        bad = False
    except StorageError as exc:
        bad = str(exc.error_code) == 'INVALID_ARGUMENT'
    facts['stale_or_foreign_job_never_creates_an_inquiry'] = stale and bad and len(inquiry_rows(w, t)) == 1
    return facts


def lifecycle_checks(root):
    facts = {}
    w = new_world(root, 'cycle', [60])
    t, handler, due = reminded(w, 'cycle')
    delivery, found = handler.made[0]
    inquiry = found['inquiry']
    facts['handler_binds_job_inquiry_and_delivery'] = (found['created'] and len(handler.made) == 1 and rows(
        w, 'SELECT inquiry_id,job_id FROM deliveries WHERE id=?', delivery) == [{'inquiry_id': inquiry['id'], 'job_id': jobs(w, t)[0]['id']}]
        and inquiry_rows(w, t)[0]['sent_at'] is None)
    # who may start no_response: only a DM task_notice the bot sent to the inquiry's owner
    job_id = jobs(w, t)[0]['id']
    wrong_user = mark_sent(w, extra_delivery(w, t, inquiry['id'], job_id, OTHER, 'dm'), '9001')
    facts['delivery_to_another_member_never_starts_no_response'] = wrong_user is False and inquiry_rows(w, t)[0]['sent_at'] is None
    wrong_transport = mark_sent(w, extra_delivery(w, t, inquiry['id'], job_id, OWNER, 'channel'), '9002')
    facts['channel_transport_never_starts_no_response'] = wrong_transport is False and inquiry_rows(w, t)[0]['sent_at'] is None
    started = mark_sent(w, delivery, '9003')
    stamp = inquiry_rows(w, t)[0]['sent_at']
    w.clock.advance(minutes=5)
    again = mark_sent(w, delivery, '9003')
    facts['owner_dm_receipt_starts_no_response_once_and_never_resets'] = (
        started is True and stamp is not None and again is False and inquiry_rows(w, t)[0]['sent_at'] == stamp)
    # Discord Reply binding: exact id of that sent reminder, that recipient only; everything else is "not an inquiry reply"
    bound = inquiries.reminder_reply(w.store, request('9003'))
    facts['reply_to_the_acked_reminder_resolves_exact_ids'] = bound == {'delivery_id': delivery, 'inquiry_id': inquiry['id'], 'task_id': t}
    facts['other_member_unknown_and_missing_reply_ids_resolve_to_nothing'] = (
        inquiries.reminder_reply(w.store, request('9003', OTHER)) is None and inquiries.reminder_reply(w.store, request('9999')) is None
        and inquiries.reminder_reply(w.store, request(None)) is None)
    # recording a reply is not progress and stops no_response; unrelated members/states are refused
    before = rows(w, 'SELECT count(*) AS n FROM progress_updates')[0]['n'], rows(w, 'SELECT version FROM tasks WHERE id=?', t)[0]['version']
    scope = w.scope(OWNER)
    done = inquiries.record_reply(w.store, scope, inquiry_id=inquiry['id'])
    row = inquiry_rows(w, t)[0]
    facts['reply_stops_no_response_without_progress_or_task_change'] = (
        done['first'] is True and row['state'] == 'reply_received' and row['reply_received_at'] is not None and row['sent_at'] == stamp
        and (rows(w, 'SELECT count(*) AS n FROM progress_updates')[0]['n'], rows(w, 'SELECT version FROM tasks WHERE id=?', t)[0]['version']) == before)
    again_reply = inquiries.record_reply(w.store, w.scope(OWNER), inquiry_id=inquiry['id'])
    facts['second_reply_is_idempotent_and_keeps_the_first_time'] = (
        again_reply['first'] is False and inquiry_rows(w, t)[0]['reply_received_at'] == row['reply_received_at'])
    try:
        inquiries.record_reply(w.store, w.scope(OTHER), inquiry_id=inquiry['id'])
        crossed = False
    except StorageError as exc:
        crossed = str(exc.error_code) == 'ROLE_REQUIRED'
    facts['another_member_can_never_answer_it'] = crossed and inquiry_rows(w, t)[0]['state'] == 'reply_received'
    # only real confirmed progress closes the cycle; the next reminder then opens a NEW inquiry
    record(w, t)
    closed = inquiry_rows(w, t)[0]
    facts['confirmed_progress_closes_the_cycle'] = closed['state'] == 'closed' and closed['reply_received_at'] is not None
    try:
        inquiries.record_reply(w.store, w.scope(OWNER), inquiry_id=inquiry['id'])
        late = False
    except StorageError as exc:
        late = str(exc.error_code) == 'VERSION_CONFLICT'
    facts['a_closed_inquiry_cannot_be_answered'] = late
    # reassigning the task ends the old owner's cycle: a reply to its old reminder binds nothing usable
    t2, handler2, _ = reminded(w, 'cycle2')
    mark_sent(w, handler2.made[0][0], '9100')
    edit(w, t2, {'owner_user_id': OTHER}, 'k-owner')
    facts['owner_change_closes_the_old_owners_inquiry'] = inquiry_rows(w, t2)[0]['state'] == 'closed' and not inquiries.open_candidates(
        w.store, w.scope(OWNER))
    return facts


def adapter_checks(root):
    facts = {}
    w = new_world(root, 'adapter', [60])
    t1, h1, _ = reminded(w, 'one')
    # nothing delivered yet: no no_response clock and nothing to answer
    facts['unsent_inquiry_cannot_be_acknowledged'] = call(adapter(w)) == {'ok': True, 'text': INQUIRY_NONE, 'used_channel_history': False}
    mark_sent(w, h1.made[0][0], '9201')
    # unrelated chat: the model simply does not call the tool, so nothing changes (and the backend never reads text)
    facts['no_tool_call_leaves_the_inquiry_untouched'] = inquiry_rows(w, t1)[0]['state'] == 'awaiting_reply'
    # a denied live check hides the inquiry completely (no record, no name)
    hidden = call(adapter(w, decision='deny'))
    facts['denied_source_hides_the_inquiry_and_records_nothing'] = hidden['text'] == INQUIRY_NONE and inquiry_rows(w, t1)[0]['state'] == 'awaiting_reply'
    # a single authorized current inquiry may be targeted without a Reply: recorded at once, missing progress requested
    reply = call(adapter(w))
    row = inquiry_rows(w, t1)[0]
    facts['single_inquiry_ack_is_recorded_immediately_and_asks_for_progress'] = (
        reply['text'] == INQUIRY_ACKED and row['state'] == 'reply_received' and row['reply_received_at'] is not None
        and rows(w, 'SELECT count(*) AS n FROM progress_updates')[0]['n'] == 0)
    # two open inquiries: only a verified Reply binding selects one; otherwise nothing is guessed or recorded
    t2, h2, _ = reminded(w, 'two')
    mark_sent(w, h2.made[0][0], '9202')
    many = call(adapter(w))
    facts['several_inquiries_without_a_binding_are_never_guessed'] = (
        many['text'] == INQUIRY_MANY and inquiry_rows(w, t2)[0]['state'] == 'awaiting_reply')
    bound = inquiries.reminder_reply(w.store, request('9202'))
    ok = call(adapter(w, reply=bound))
    facts['reply_binding_selects_exactly_the_replied_inquiry'] = (
        ok['text'] == INQUIRY_ACKED and inquiry_rows(w, t2)[0]['state'] == 'reply_received')
    stale = call(adapter(w, reply={'inquiry_id': 'gone', 'task_id': t1, 'delivery_id': 'x'}))
    facts['a_stale_or_unknown_binding_records_nothing'] = stale['text'] == INQUIRY_STALE
    other = call(adapter(w, OTHER))
    facts['another_member_sees_no_inquiry_of_this_owner'] = other['text'] == INQUIRY_NONE
    # Reply-only report (e.g. only "80%了", no task name): the bound / single inquiry's task is the target, nothing else
    t3, h3, _ = reminded(w, 'three')
    mark_sent(w, h3.made[0][0], '9203')
    pick = lambda a, **kw: asyncio.run(a._pick('report', SimpleNamespace(title_query=kw.get('title'), ordinal=kw.get('ordinal'))))
    bound3 = inquiries.reminder_reply(w.store, request('9203'))
    kind, picked = pick(adapter(w, reply=bound3))
    facts['reply_only_progress_targets_the_bound_task_without_a_name'] = (
        kind == 'one' and picked[0]['task_id'] == t3 and picked[0]['owner'] == OWNER)
    facts['report_without_target_and_without_inquiry_still_asks_which_task'] = pick(adapter(w, OTHER)) == NEED_TARGET
    facts['report_without_target_and_several_inquiries_is_never_guessed'] = pick(adapter(w)) == INQUIRY_MANY
    # the receipt a successful preview leaves (what ``_execute`` calls): the matching, delivered inquiry only
    receipt = inquiries.record_reply(w.store, w.scope(OWNER), task_id=t3, expected_task_version=picked[0]['version'], optional=True)
    none = inquiries.record_reply(w.store, w.scope(OWNER), task_id=t3, expected_task_version=picked[0]['version'] + 5, optional=True)
    facts['preview_receipt_is_recorded_before_confirmation_for_the_right_task_only'] = (
        receipt is not None and receipt['task_id'] == t3 and none is None and inquiry_rows(w, t3)[0]['state'] == 'reply_received'
        and rows(w, 'SELECT count(*) AS n FROM progress_updates')[0]['n'] == 0)
    names = set(progress_tools(SimpleNamespace(store=w.store, lazy=None, inquiry_reply=None), SimpleNamespace(execution=w.scope(OWNER))))
    facts['acknowledge_inquiry_is_offered_beside_the_progress_adapters'] = {'acknowledge_inquiry', 'task_progress_report', 'task_progress_lookup'} <= names
    facts['report_args_unchanged_for_other_callers'] = ReportArgs.model_fields.keys() >= {'title_query', 'ordinal', 'progress_status', 'shared_text'}
    return facts


def plant(L, task, message_id):
    """A reminder already SENT to MEMBER (job -> real ``ensure_open_inquiry`` -> sent task_notice DM -> receipt hook)."""
    tag, store, now = uuid.uuid4().hex[:10], L.store, L.store.now()
    t = L.row('SELECT version,due_at FROM tasks WHERE id=?', task)
    settings = L.row('SELECT MAX(version) AS v FROM team_settings')['v']
    with store.connection(write=True) as c:
        store.insert(c, 'scheduled_jobs', id='job-' + tag, team_id=L.team, kind='reminder', task_id=task, settings_version=settings,
                     task_version=t['version'], scheduled_at=now, state='completed', dedupe_key='job-' + tag, owner_user_id=MEMBER,
                     due_at=t['due_at'], offsets_json='[60]', expires_at=t['due_at'], dispatched_at=now)
        found = inquiries.ensure_open_inquiry(c, c.execute('SELECT * FROM scheduled_jobs WHERE id=?', ('job-' + tag,)).fetchone())
        store.resource(c, 'art-' + tag, L.team, 'artifact', sources=(L.source,))
        store.insert(c, 'artifacts', id='art-' + tag, team_id=L.team, purpose='task_notice', task_id=task, content='synthetic',
                     destination_kind='dm', destination_id=MEMBER, content_digest='d' + tag)
        store.insert(c, 'deliveries', id='del-' + tag, team_id=L.team, artifact_id='art-' + tag, job_id='job-' + tag,
                     inquiry_id=found['inquiry']['id'], state='sent', available_at=now, provider_nonce='n' + tag, dedupe_key='del-' + tag,
                     created_at=now, transport_kind='dm', provider_message_id=message_id, sent_at=now, processing_state='stopped')
        inquiries.note_inquiry_sent(c, c.execute('SELECT * FROM deliveries WHERE id=?', ('del-' + tag,)).fetchone(), now)
    return found['inquiry']['id']


class Dm:
    """The PRODUCTION DM path (answer_dm -> run -> native tool loop -> real TaskBinder tools -> real TOOL07 preview) on a temp DB;
    only the OpenAI client (scripted: it only picks a tool and structured arguments), the Discord live ACL and the outbox receipt are fakes."""

    def __init__(self, root, name):
        self.L = Lab(Path(root) / name, {})
        self.M, self.deny, self.checks, self.n = Model(), {}, [], 0

    def patches(self):
        L, M, deny, checks = self.L, self.M, self.deny, self.checks

        async def check(db, guild, member, bounded, requested, *, permission_client=None):
            requested = tuple(requested)
            checks.append((tuple(bounded), requested, member))
            if not requested or not set(requested) <= set(bounded):
                return SourceAccessResult('deny', 'INVALID_EVIDENCE')
            if set(requested) & deny.get(member, set()):
                return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
            return SourceAccessResult('allow', None, requested)

        class Client:
            def __init__(self, **kw):
                self.responses = SimpleNamespace(create=M.create)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False
        stack = ExitStack()
        stack.enter_context(mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'stub', 'VOICE_BOT_TOKEN': 'stub', 'MEETING_SUMMARY_MODEL': 'stub-model'}))
        stack.enter_context(mock.patch.object(ask_channel, 'AsyncOpenAI', Client))
        stack.enter_context(mock.patch.object(ask_channel.ToolMode, 'from_env', staticmethod(lambda m: SimpleNamespace(mode='direct', model='stub-model'))))
        stack.enter_context(mock.patch.object(ask_dm, 'check_source_set', check))
        stack.enter_context(mock.patch.object(ask_dm, 'TeamStore', lambda db: TeamStore(db, clock=L.world.clock)))
        return stack

    async def ask(self, actor, text, step=None, **extra):
        self.n += 1
        if step is not None:
            self.M.script[text] = step
        req = {'guild_id': GUILD, 'member_id': actor, 'dm_channel_id': DM, 'event_key': 'message:' + self.L.world.snowflake(),
               'bot_user_id': BOT, 'question': text, **extra}
        out = await ask_dm.answer_dm(str(self.L.store.path), req)
        if out.get('ok') and out.get('delivery_id'):
            claim = self.L.store.claim_delivery(out['delivery_id'])
            self.L.store.start_delivery_attempt(claim['id'], claim['lease_token'])
            self.L.store.finish_delivery(claim['id'], claim['lease_token'], message_id=str(7000 + self.n))
        return out

    def said(self, out):
        return text_of(self.L, out) if out.get('ok') and out.get('delivery_id') else None

    def state(self, task):
        return self.L.row('SELECT state,sent_at,reply_received_at FROM inquiries WHERE task_id=? ORDER BY rowid DESC', task)

    def previews(self, task=None):
        sql = "SELECT count(*) AS n FROM pending_actions WHERE kind='progress_share'" + (' AND task_id=?' if task else '')
        return self.L.row(sql, *((task,) if task else ()))['n']

    def progress(self):
        return self.L.row('SELECT count(*) AS n FROM progress_updates')['n']


ACKED = ('acknowledge_inquiry', {'reply_kind': 'acknowledged'})


async def dm_checks(root):
    facts = {}
    d = Dm(root, 'dm')
    L, M = d.L, d.M
    A = seed(L, '海報', MEMBER, 1, (L.source,), 'a')
    B = seed(L, '簡報', MEMBER, 2, (L.source,), 'b')
    plant(L, A, '8001')
    with d.patches():
        # ---- the hint exists only for a member with a delivered open inquiry, costs no live call, and carries no name/count/id
        hello = await d.ask(MEMBER, '你好')
        record = M.calls[-1]
        facts['plain_dm_with_an_open_inquiry_gets_the_availability_hint_and_the_tool'] = bool(
            hello.get('ok') and 'acknowledge_inquiry' in record['names'] and '目前可能有等待本人回覆的進度詢問' in record['instructions']
            and 'task_progress_report' in record['names'])
        facts['hint_is_metadata_only_no_live_check_no_name_and_no_change'] = bool(
            not d.checks and '海報' not in record['instructions'] and A not in record['instructions']
            and d.state(A)['state'] == 'awaiting_reply')
        await d.ask(OTHER, '你好')
        facts['member_without_an_inquiry_gets_no_hint'] = '目前可能有等待本人回覆' not in M.calls[-1]['instructions']
        # ---- a denied source hides it: nothing recorded, nothing disclosed
        d.deny[MEMBER] = {L.source}
        hidden = await d.ask(MEMBER, '收到-denied', ACKED)
        d.deny.clear()
        facts['denied_source_gates_the_ack_before_any_mutation'] = d.said(hidden) == D.INQUIRY_NONE and d.state(A)['state'] == 'awaiting_reply'
        # ---- plain "收到": the model picks acknowledge_inquiry, the single authorized inquiry is recorded at once
        sent_at = d.state(A)['sent_at']
        ack = await d.ask(MEMBER, '收到', ACKED)
        facts['plain_ack_records_the_single_inquiry_and_asks_for_progress'] = bool(
            d.said(ack) == D.INQUIRY_ACKED and d.state(A)['state'] == 'reply_received' and d.state(A)['sent_at'] == sent_at
            and d.progress() == 0 and d.previews() == 0)
        # ---- unrelated chat: the model calls no tool, so a second open inquiry is untouched
        plant(L, B, '8002')
        chat = await d.ask(MEMBER, '午餐吃什麼')
        facts['unrelated_chat_never_touches_an_inquiry'] = chat.get('ok') and d.state(B)['state'] == 'awaiting_reply'
        # ---- two open inquiries: no guessing without a verified Reply (ack and a target-less report)
        many = await d.ask(MEMBER, '收到-many', ACKED)
        before = d.previews()
        many_report = await d.ask(MEMBER, '80%-plain', report(None, None, '進度80%', 'in_progress'))
        facts['several_inquiries_without_a_verified_reply_fail_closed'] = bool(
            d.said(many) == D.INQUIRY_MANY and d.said(many_report) == D.INQUIRY_MANY and d.state(B)['state'] == 'awaiting_reply'
            and d.previews() == before)
        # ---- an unverified reply id is plain chat (and never an invalid request / settings reply)
        unknown = await d.ask(MEMBER, '收到-unknown', ACKED, inquiry_reply_message_id='5555')
        facts['unverified_reply_id_is_ignored_like_plain_chat'] = bool(unknown.get('ok') and d.said(unknown) == D.INQUIRY_MANY)
        # ---- Reply-only progress ("80%" with no task name): the replied inquiry's task, a preview first, the receipt before confirmation
        short = await d.ask(MEMBER, '80%', report(None, None, '進度80%', 'in_progress'), inquiry_reply_message_id='8002')
        pend = L.row("SELECT state,task_id FROM pending_actions WHERE kind='progress_share' ORDER BY rowid DESC")
        facts['reply_only_progress_previews_the_replied_task_and_records_the_receipt_first'] = bool(
            short.get('ok') and short.get('delivery_id') and 'workflow_delivery_ids' not in short      # P50: the preview IS the one reply
            and L.row('SELECT a.purpose AS p FROM artifacts a JOIN deliveries x ON x.artifact_id=a.id WHERE x.id=?', short['delivery_id'])['p'] == 'confirmation_preview'
            and pend['task_id'] == B and pend['state'] == 'awaiting_confirmation'
            and d.state(B)['state'] == 'reply_received' and d.state(A)['state'] == 'reply_received' and d.progress() == 0
            and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)
        # ---- a Reply fixes the task: a conflicting title / ordinal is refused, never redirected
        C = seed(L, '報告', MEMBER, 3, (L.source,), 'c')
        plant(L, C, '8003')
        before = d.previews()
        clash = await d.ask(MEMBER, '80%-clash', report('簡報', None, '進度80%', 'in_progress'), inquiry_reply_message_id='8003')
        clash_ordinal = await d.ask(MEMBER, '80%-clash-ordinal', report(None, 1, '進度80%', 'in_progress'), inquiry_reply_message_id='8003')
        facts['reply_bound_report_refuses_a_conflicting_title_or_ordinal'] = bool(
            d.said(clash) == D.INQUIRY_CONFLICT and d.said(clash_ordinal) == D.INQUIRY_CONFLICT and d.previews() == before
            and d.state(C)['state'] == 'awaiting_reply')
        # ---- stale: the task changed -> its inquiry is closed; the Reply (ack or report) records and previews nothing
        version = L.row('SELECT version FROM tasks WHERE id=?', C)['version']
        L.store.update_task(L.team, C, LEADER, version, {'title': '報告改名'}, event_key='k-stale', reason='edit')
        before = d.previews()
        stale_ack = await d.ask(MEMBER, '收到-stale', ACKED, inquiry_reply_message_id='8003')
        stale_report = await d.ask(MEMBER, '80%-stale', report(None, None, '進度80%', 'in_progress'), inquiry_reply_message_id='8003')
        facts['stale_reply_binding_records_and_previews_nothing'] = bool(
            d.said(stale_ack) == D.INQUIRY_STALE and d.said(stale_report) == D.INQUIRY_STALE and d.previews() == before
            and d.state(C)['state'] == 'closed')
        # ---- another member can never use this member's reminder
        foreign = await d.ask(OTHER, '收到-foreign', ACKED, inquiry_reply_message_id='8001')
        facts['another_members_reply_to_this_reminder_binds_nothing'] = d.said(foreign) == D.INQUIRY_NONE
    # ---- more than the candidate bound: plain DM fails closed; a verified Reply still reaches the 7th (filtered in SQL first)
    o = Dm(root, 'overflow')
    tasks = [seed(o.L, 'T%d' % i, MEMBER, i + 1, (o.L.source,), 'o%d' % i) for i in range(7)]
    for i, task in enumerate(tasks):
        plant(o.L, task, str(9001 + i))
    with o.patches():
        plain = await o.ask(MEMBER, '收到-overflow', ACKED)
        recorded = [o.state(t)['state'] for t in tasks]
        seventh = await o.ask(MEMBER, '收到-seventh', ACKED, inquiry_reply_message_id='9007')
        facts['overflow_fails_closed_in_a_plain_dm_and_a_reply_still_reaches_the_seventh'] = bool(
            o.said(plain) == D.INQUIRY_MANY and set(recorded) == {'awaiting_reply'} and o.said(seventh) == D.INQUIRY_ACKED
            and [o.state(t)['state'] for t in tasks] == ['awaiting_reply'] * 6 + ['reply_received'])
    return facts


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p21-') as directory:
        for check in (helper_checks, lifecycle_checks, adapter_checks):
            facts.update(check(directory))
        facts.update(asyncio.run(dm_checks(directory)))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
