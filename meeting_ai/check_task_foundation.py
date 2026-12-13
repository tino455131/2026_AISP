"""Offline walkthrough of the P29/P16 task foundation (common runtime + FIXTURE tool modules).

    python -m meeting_ai.check_task_foundation [--module PATH_TO_YOUR_create_task_proposal.py|assign_task.py ...]

Everything runs on a temporary DB with fake Discord REST and a fake source authorizer; no
network, no OpenAI, no real DB, no secrets. "ACK" here is a SIMULATED outbox receipt
(claim -> start -> finish with a synthetic message ID), not a real Discord send.
Fixture modules are generated in a temporary package; ``--module`` copies YOUR module file
into that temporary package instead of the fixture of the same name (production
``meeting_ai/task_tools`` is never written). Exit code 0 only if every named check passes.
"""
import argparse
import asyncio
import json
import shutil
import sys
import uuid
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlite_api import SQLiteStore
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import bind_operation, user_scope, validate_scope
from team_storage import task_assignment as ta
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER, FakeAuthorizer, World
from .evidence import capture_observed_message, observe_result_resources
from .task_fixtures import SPECS, write_package
from .task_resolution_runtime import Origin
from .task_runtime import bind_preview, build_channel_task_runtime, task_registry
from .tool_context import ToolContext
from .tools import invoke_tool

BOT, MEMBER, OTHER, THIRD, CHANNEL_B = '99', '31', '32', '33', '701'
ASSIGN = '指派：整理需求；主責：<@32>；期限：明天下午三點'


class Walk:
    def __init__(self, root, modules):
        self.root = Path(root)
        self.world = World(self.root / 'db')
        self.world.archive = SQLiteStore(self.world.store.path)
        with self.world.store.connection(write=True) as c:
            _, self.source_b = self.world.store.scope(c, GUILD, CHANNEL_B)
        self.modules = modules
        sys.path.insert(0, str(self.root))

    def registry(self, names):
        package = 'task_walk_' + uuid.uuid4().hex
        path = write_package(self.root, package, [n for n in names if n not in self.modules])
        for name in names:
            if name in self.modules:
                shutil.copyfile(self.modules[name], path / (name + '.py'))
        return task_registry(package)

    def post(self, author, text, channel=CHANNEL):
        mid = self.world.snowflake()
        self.world.archive.save_message(int(mid), int(GUILD), int(channel), int(author), f'<@{BOT}> {text}', self.world.store.now())
        return mid

    def context(self, author, mid, channel=CHANNEL, private=False):
        store = self.world.store
        source = self.world.source if channel == CHANNEL else self.source_b
        scope = user_scope(store, guild_id=GUILD, actor_id=author, event_key='message:' + mid, source_ids=(source,))
        trace = ProvenanceTracker(scope.team_id)
        if private:
            trace.observe_private(author)
        auth = FakeAuthorizer()

        async def history():
            return []
        return ToolContext(history, execution=scope, provenance=trace, bind_operation=partial(bind_operation, store),
                           check_execution=partial(validate_scope, store), authorize_sources=auth,
                           capture_message=partial(capture_observed_message, store),
                           observe_resources=partial(observe_result_resources, store),
                           task_resolver=self.world.resolver(scope, trace=trace, authorizer=auth, origin=Origin('channel', channel)))

    async def step(self, reg, author, text, *, reply_to=None, channel=CHANNEL, decision='allow', private=False):
        mid = self.post(author, text, channel)
        req = {'guild_id': GUILD, 'channel_id': channel, 'member_id': author, 'event_key': 'message:' + mid,
               'message_id': mid, 'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False}
        if reply_to:
            req['reply_to_message_id'] = reply_to

        async def owner_check(owner, sources):
            if decision == 'allow':
                return SourceAccessResult('allow', None, sources)
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        rt = await build_channel_task_runtime(self.world.store, self.context(author, mid, channel, private), req,
                                              registry=reg[0], installed=reg[1], owner_checker=owner_check)
        tool = rt.requester_hint.get('task_command', {}).get('tool')
        result = await invoke_tool(tool, '{}', rt.context) if tool else None
        return rt, req, tool, result

    def ack(self, rt, req):
        """prepare_reply with fixed text -> bind preview -> SIMULATED outbox receipt."""
        store = self.world.store
        out = store.prepare_reply(req, rt.status_text, provenance=rt.context.provenance.snapshot())
        if bind_preview(store, rt, req, out) is None:
            raise AssertionError('preview not bound')
        claim = store.claim_delivery(out['delivery_id'])
        message_id = self.world.snowflake()
        store.start_delivery_attempt(claim['id'], claim['lease_token'])
        store.finish_delivery(claim['id'], claim['lease_token'], message_id=message_id)
        return message_id

    def rows(self, sql, *args):
        return self.world.rows(sql, *args)


async def walkthrough(root, modules):
    w = Walk(root, modules)
    checks = []

    def check(name, ok):
        checks.append({'name': name, 'passed': bool(ok)})

    async def guarded(name, coro):
        try:
            check(name, await coro)
        except Exception as exc:  # report type only; never secrets or message text
            checks.append({'name': name, 'passed': False, 'error': type(exc).__name__})

    both = w.registry(list(SPECS))
    absent = w.registry([])  # empty package, independent of what production has installed
    only_create = w.registry(['create_task_proposal'])
    state = {}

    async def absent_noop():
        rt, _, tool, _ = await w.step(absent, LEADER, ASSIGN)
        return absent[1] == frozenset() and tool is None and rt.requester_hint == {}

    async def module_sets():
        rt, _, tool, _ = await w.step(only_create, LEADER, ASSIGN)
        return (only_create[1] == {'create_task_proposal'} and tool is None and both[1] == set(SPECS)
                and 'get_current_channel_history' in both[0].tools)

    async def proposal_created():
        rt, req, tool, result = await w.step(both, MEMBER, '提案：整理需求；主責：<@32>')
        state['first'] = w.ack(rt, req)
        return (tool == 'create_task_proposal' and result.status == 'needs_clarification'
                and rt.status_text.startswith('【待確認任務提案 v1】') and w.rows('SELECT id FROM tasks') == [])

    async def unsent_reply():
        rt, _, tool, _ = await w.step(both, MEMBER, '期限：明天下午三點', reply_to=w.world.snowflake())
        return tool is None

    async def reply_update_ready_no_task():
        rt, req, tool, result = await w.step(both, MEMBER, '期限：明天下午三點', reply_to=state['first'])
        state['second'] = w.ack(rt, req)
        return (tool == 'create_task_proposal' and result.status == 'completed'
                and w.rows('SELECT state,version FROM task_proposals') == [{'state': 'ready', 'version': 2}]
                and w.rows('SELECT id FROM tasks') == [])

    async def stale_reply():
        return (await w.step(both, MEMBER, '期限：後天下午三點', reply_to=state['first']))[2] is None

    async def cross_owner_reply():
        return (await w.step(both, THIRD, '期限：後天下午三點', reply_to=state['second']))[2] is None

    async def cross_source_reply():
        return (await w.step(both, LEADER, ASSIGN, reply_to=state['second'], channel=CHANNEL_B))[2] is None

    async def private_context():
        return (await w.step(both, LEADER, ASSIGN, private=True))[2] is None

    async def leader_assign():
        rt, _, tool, result = await w.step(both, LEADER, ASSIGN, reply_to=state['second'])
        state['assign_rt'] = rt
        tasks = w.rows('SELECT * FROM tasks')
        return (tool == 'assign_task' and result.status == 'completed' and len(tasks) == 1
                and tasks[0]['proposal_id'] and w.rows('SELECT state FROM task_proposals') == [{'state': 'assigned'}])

    async def idempotent_retry():
        again = await invoke_tool('assign_task', '{}', state['assign_rt'].context)
        return again.status == 'completed' and len(w.rows('SELECT id FROM tasks')) == 1

    async def assigned_not_reopened():
        return (await w.step(both, MEMBER, '期限：後天下午三點', reply_to=state['second']))[2] is None

    async def denied_owner_paused():
        rt, _, tool, result = await w.step(both, LEADER, '指派：寫測試；主責：<@31>；期限：明天下午三點', decision='deny')
        task = [t for t in w.rows('SELECT * FROM tasks') if t['title'] == '寫測試'][0]
        risk = ta.leader_risk_status(w.world.store, rt.context.execution, task['id'], (w.world.source,))
        return (tool == 'assign_task' and task['activation_state'] == 'awaiting_leader_decision'
                and risk['activation_reason'] == 'ACCESS_DENIED_USER'
                and not any(word in rt.status_text for word in ('權限', '暫停', 'ACCESS', '風險')))

    async def no_auto_side_effects():
        jobs = w.rows('SELECT id FROM scheduled_jobs')
        task_deliveries = w.rows('SELECT d.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.task_id IS NOT NULL')
        return jobs == [] and task_deliveries == []

    async def ambiguous_reply():
        r1, q1, *_ = await w.step(both, MEMBER, '提案：甲工作')
        id1 = w.ack(r1, q1)
        r2, q2, *_ = await w.step(both, MEMBER, '提案：乙工作')
        id2 = w.ack(r2, q2)
        with w.world.store.connection(write=True) as c:  # simulated provider anomaly
            c.execute('UPDATE deliveries SET provider_message_id=? WHERE provider_message_id=?', (id1, id2))
        before = len(w.rows('SELECT id FROM tasks'))
        a = (await w.step(both, MEMBER, '期限：明天下午三點', reply_to=id1))[2]
        b = (await w.step(both, LEADER, '指派：甲工作；主責：<@31>；期限：明天下午三點', reply_to=id1))[2]
        return a is None and b is None and len(w.rows('SELECT id FROM tasks')) == before

    for name, fn in (('absent_modules_are_noop', absent_noop), ('one_or_both_modules_independent', module_sets),
                     ('proposal_preview_needs_clarification_no_task', proposal_created),
                     ('reply_to_unsent_preview_has_no_focus', unsent_reply),
                     ('explicit_reply_updates_ready_still_no_task', reply_update_ready_no_task),
                     ('stale_preview_reply_refused', stale_reply), ('cross_owner_reply_refused', cross_owner_reply),
                     ('cross_source_reply_refused', cross_source_reply), ('private_context_refused', private_context),
                     ('leader_explicit_assign_promotes_single_task', leader_assign),
                     ('assignment_retry_idempotent', idempotent_retry),
                     ('assigned_proposal_not_reopened', assigned_not_reopened),
                     ('denied_owner_paused_no_public_risk_text', denied_owner_paused),
                     ('no_auto_jobs_or_task_deliveries', no_auto_side_effects),
                     ('ambiguous_reply_blocks_all_task_writes', ambiguous_reply)):
        await guarded(name, fn())
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--module', action='append', default=[], type=Path,
                        help='your create_task_proposal.py / assign_task.py to test in a temp package')
    args = parser.parse_args(argv)
    modules = {}
    for path in args.module:
        if path.stem not in SPECS or not path.is_file():
            parser.error('--module must be an existing create_task_proposal.py or assign_task.py')
        modules[path.stem] = path.resolve()
    with TemporaryDirectory(ignore_cleanup_errors=True) as root:
        checks = asyncio.run(walkthrough(root, modules))
    installed = sorted(task_registry('meeting_ai.task_tools')[1])
    report = {'offline': True, 'network': False, 'ack': 'simulated outbox receipt, not real Discord',
              'modules_under_test': sorted(modules) or 'fixtures_only', 'production_task_tools_installed': installed,
              'checks': checks, 'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
