"""Offline regression of P47: the source-free DM lists tasks across channels (real SQLite, synthetic data, no network).

    python -m meeting_ai.check_task_cross_channel

It drives the PRODUCTION DM path end to end (``ask_dm.answer_dm`` -> ``ask_channel.run`` -> native tool loop -> the real
``list_tasks`` module -> ``prepare_dm_reply``) on a temporary DB. Only the edges are fakes: the OpenAI client (a scripted model
that only ever picks ``list_tasks`` arguments), the Discord live ACL (``check_source_set``: allow unless the actor is denied a
source; every request is logged) and the outbox receipt (claim -> start -> finish). The model has no router, no phrase list and
no ids: the product code never looks at the question text.

Facts: lazy (a greeting causes no discovery and no live check), least-privilege phase checks, hidden sources never named or
counted (reply, model wire, delivery sources), role (member cannot ask team_tasks), the leader's implicit settings plan beside
the task tool, the backend-rendered list (owner, channels only for the cross-channel list, status and overdue apart, inert
titles, no ids/refs, never 'all' when paginated), continuation of the last SENT page through an opaque handle, an explicit
#channel DM keeping its exact scope, one source-free session, and a read-only run. Exit code 0 only if every fact is true.
"""
import ast
import asyncio
import inspect
import json
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import TeamStore, task_ops as ops
from team_storage.access_policy import SourceAccessResult
from . import ask_channel, ask_dm, task_dm_lookup, task_list_render
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_services import BOT, MEMBER, OTHER, Lab
from .task_contract import ListTasksArgs

DM = '500'
ARGS = {'list_scope': None, 'status': None, 'due_before': None, 'limit': 20, 'cursor': None}
FORBIDDEN = {'record_task_progress', 'get_task_progress', 'update_task', 'get_current_channel_history'}
COUNTED = ('tasks', 'task_proposals', 'scheduled_jobs', 'pending_actions', 'team_settings')


class Model:
    """Scripted Responses stub: ``script[question]`` = list_tasks arguments (or a callable of the record); no entry = answer."""
    def __init__(self):
        self.calls, self.script = [], {}

    async def create(self, **kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        outputs = [i['output'] for i in items if isinstance(i, dict) and i.get('type') == 'function_call_output']
        first = items[0]['content']
        data = json.loads(first) if str(first).startswith('{') else {'question': first}
        record = {'question': data.get('question'), 'names': [t['name'] for t in kw.get('tools', [])],
                  'instructions': kw.get('instructions', ''), 'outputs': outputs, 'memory': data.get('conversation_context')}
        self.calls.append(record)
        if outputs:
            return SimpleNamespace(status='completed', output=[], output_text='MODEL_COMPOSED_TEXT')
        args = self.script.get(record['question'])
        if callable(args):
            args = args(record)
        if args is None:
            return SimpleNamespace(status='completed', output=[], output_text='你好，需要什麼協助？')
        call = SimpleNamespace(type='function_call', name='list_tasks', arguments=json.dumps(args), call_id='call-%d' % len(self.calls),
                               caller=None, model_dump=lambda **k: {'type': 'function_call', 'name': 'list_tasks', 'call_id': 'x', 'arguments': '{}'})
        return SimpleNamespace(status='completed', output=[call], output_text='')


def seed(L, title, owner, days, sources, key):
    return L.store.assign_task(L.team, LEADER, title, title, owner, L.iso(days), source_ids=tuple(sources),
                               assignment_event_key='seed-' + key, owner_source_access='allow', collaborators=())['id']


def text_of(L, out):
    return L.row('SELECT a.content AS c FROM artifacts a JOIN deliveries d ON d.artifact_id=a.id WHERE d.id=?', out['delivery_id'])['c']


def sources_of(L, out):
    row = L.row('SELECT result_json FROM operation_requests WHERE idempotency_key=?', 'workflow-delivery:' + out['delivery_id'])
    return sorted(json.loads(row['result_json'])['sources'])


def rows_of(text):
    """One string per task: its numbered line plus the indented detail lines that follow."""
    blocks = []
    for line in text.split('\n'):
        if re.match(r'\d+\. 「', line):
            blocks.append(line)
        elif blocks and line.startswith('　'):
            blocks[-1] += '\n' + line
    return blocks


def imports_of(module):
    """Exact imported module/attribute names of a module (ast, not substring matching)."""
    found = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.update([node.module or '', *(a.name for a in node.names)])
    return found


async def walkthrough(root):
    L = Lab(Path(root) / 'lab', {})
    A, B, C = L.source, L.source_b, L.source_c
    for title, owner, days, sources, key in (('甲', MEMBER, 1, (A,), 'a'), ('乙', OTHER, 2, (B,), 'b'), ('丙', MEMBER, 10, (B,), 'c'),
                                              ('丁', MEMBER, 11, (C,), 'd'), ('戊', MEMBER, 12, (A, C), 'e'),
                                              ('同名', MEMBER, 13, (A,), 'f'), ('同名', OTHER, 14, (B,), 'g'),
                                              ('<@99> @everyone *粗*', MEMBER, 15, (A,), 'h')):
        seed(L, title, owner, days, sources, key)
    closed = seed(L, '已結案', MEMBER, 16, (A,), 'i')        # history: hidden by the DEFAULT, shown only for an explicit statuses
    with L.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='cancelled',cancelled_at=?,version=version+1 WHERE id=?", (L.store.now(), closed))
    L.world.clock.advance(days=3)                    # 甲 and 乙 are now overdue
    M, deny, checks, listed = Model(), {}, [], []
    real_list = ops.list_candidates

    def spy(*a, **k):
        listed.append(1)
        return real_list(*a, **k)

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

    counter = [0]

    async def ask(actor, text, *, extra=None, ack=True):
        counter[0] += 1
        req = {'guild_id': GUILD, 'member_id': actor, 'dm_channel_id': DM, 'event_key': 'message:' + L.world.snowflake(),
               'bot_user_id': BOT, 'question': text, **(extra or {})}
        out = await ask_dm.answer_dm(str(L.store.path), req)
        if ack and out.get('ok') and out.get('delivery_id'):
            claim = L.store.claim_delivery(out['delivery_id'])
            L.store.start_delivery_attempt(claim['id'], claim['lease_token'])
            L.store.finish_delivery(claim['id'], claim['lease_token'], message_id=str(9000 + counter[0]))
        return out

    def counts():
        return {t: L.world.rows(f'SELECT count(*) AS n FROM {t}')[0]['n'] for t in COUNTED}

    facts = {}
    facts['no_assigned_by_me_filter_same_tool_schema'] = set(ListTasksArgs.model_fields) == {
        'list_scope', 'status', 'statuses', 'owner_ref', 'due_after', 'due_before', 'overdue', 'sort_by', 'limit', 'cursor'}
    facts['no_phrase_router_in_the_new_modules'] = all(
        not {'re', 'regex'} & imports_of(m) for m in (task_dm_lookup, task_list_render))
    before = counts()
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'stub', 'VOICE_BOT_TOKEN': 'stub', 'MEETING_SUMMARY_MODEL': 'stub-model'}))
        stack.enter_context(mock.patch.object(ask_channel, 'AsyncOpenAI', Client))
        stack.enter_context(mock.patch.object(ask_channel.ToolMode, 'from_env', staticmethod(lambda m: SimpleNamespace(mode='direct', model='stub-model'))))
        stack.enter_context(mock.patch.object(ask_dm, 'check_source_set', check))
        stack.enter_context(mock.patch.object(ask_dm, 'TeamStore', lambda db: TeamStore(db, clock=L.world.clock)))
        stack.enter_context(mock.patch.object(ops, 'list_candidates', spy))

        # ---- a greeting: zero discovery, zero live checks, one model call; the leader's implicit settings plan sits beside list_tasks
        hello = await ask(LEADER, '你好')
        names = set(M.calls[-1]['names'])
        facts['greeting_costs_no_discovery_no_live_check_and_one_model_call'] = bool(hello.get('ok') and not checks and not listed and len(M.calls) == 1)
        facts['source_free_leader_dm_offers_list_tasks_beside_the_settings_plan_only'] = (
            'list_tasks' in names and 'draft_team_settings' in names and not names & FORBIDDEN)

        # ---- leader: team list across channels
        M.script['列出我指派的所有任務'] = {**ARGS, 'list_scope': 'team_tasks'}
        checks.clear()
        team = await ask(LEADER, '列出我指派的所有任務')
        t = text_of(L, team) if team.get('ok') else ''
        lines = rows_of(t)
        order = ['甲', '乙', '丙', '丁', '戊', '同名', '同名']
        facts['leader_team_list_is_backend_rendered_in_stable_order'] = bool(
            team.get('ok') and len(lines) == 8 and all(lines[i].startswith(f'{i + 1}. 「{x}」') for i, x in enumerate(order))
            and 'MODEL_COMPOSED_TEXT' not in t and len(M.calls) == 3)
        facts['team_list_is_labelled_team_and_never_claims_assigned_by_me'] = bool(
            t.startswith('【團隊任務｜所有可見頻道】') and '本頻道' not in t and '不只是你指派的' not in t and '以上是此範圍內符合條件的全部任務' in t)
        facts['owner_channels_status_and_overdue_are_separate_facts'] = bool(
            len(lines) == 8 and '負責 <@31>' in lines[0] and '<#700>' in lines[0] and '進行中' in lines[0] and '已逾期' in lines[0]
            and '負責 <@32>' in lines[1] and '已逾期' in lines[1] and '<#701>' in lines[2] and '進行中' in lines[2] and '已逾期' not in lines[2]
            and '<#700>' in lines[4] and '<#702>' in lines[4] and re.search(r'截止 2026/12/\d\d \d\d:\d\d', lines[0]) and 'Asia/Taipei' not in t and 'UTC' not in t)   # P51: team local time, no zone label
        facts['no_ids_refs_status_codes_or_mentions_from_titles'] = bool(
            t and not re.search(r'[0-9a-f]{12,}', t) and 'in_progress' not in t and '<@99>' not in t and '@everyone' not in t)
        facts['same_title_tasks_stay_distinguishable_by_owner_and_channel'] = bool(
            len(lines) == 8 and lines[5].startswith('6. 「同名」') and lines[6].startswith('7. 「同名」')
            and '<@31>' in lines[5] and '<#700>' in lines[5] and '<@32>' in lines[6] and '<#701>' in lines[6])
        facts['live_checks_are_per_source_and_least_privilege'] = bool(
            checks and all(set(r) <= set(b) for b, r, _ in checks)
            and sorted(r for b, r, _ in checks if len(b) == 1 and b == r) == sorted((s,) for s in (A, B, C)))
        facts['delivery_sources_are_exactly_the_shown_rows'] = sources_of(L, team) == sorted([A, B, C])

        # ---- member: own tasks, a denied channel is invisible everywhere
        deny[MEMBER] = {C}
        M.script['我有哪些任務'] = dict(ARGS)
        checks.clear()
        mine = await ask(MEMBER, '我有哪些任務')
        t = text_of(L, mine) if mine.get('ok') else ''
        lines = rows_of(t)
        wire = ''.join(M.calls[-1]['outputs'])
        facts['member_sees_own_tasks_across_channels_labelled_mine'] = bool(
            t.startswith('【我的任務｜所有可見頻道】') and [x.split('」')[0].split('「')[1] for x in lines[:3]] == ['甲', '丙', '同名'] and len(lines) == 4
            and '<@32>' not in t and '乙' not in ''.join(x.split('」')[0] for x in lines))
        facts['denied_channel_hides_rows_names_counts_and_channel_everywhere'] = bool(
            t and not any(w in t for w in ('丁', '戊', '<#702>', '隱藏', '無權')) and not any(w in wire for w in ('丁', '戊', C))
            and sources_of(L, mine) == sorted([A, B]) and all(b == (C,) for b, r, _ in checks if C in b))
        M.script['列出全隊'] = {**ARGS, 'list_scope': 'team_tasks'}
        checks.clear()
        refused = await ask(MEMBER, '列出全隊')
        facts['member_cannot_ask_team_tasks'] = bool(not refused.get('ok') and refused.get('error_code') == 'ROLE_REQUIRED' and not checks)

        # ---- continuation: only a SENT page is followed, through an opaque handle (never the sealed cursor)
        page = {**ARGS, 'list_scope': 'team_tasks', 'limit': 2}
        M.script['先給我兩筆'] = page
        first = await ask(LEADER, '先給我兩筆', ack=False)
        t1 = text_of(L, first)
        await ask(LEADER, '看一下')                                     # not scripted: a plain answer, page 1 is still unsent
        pending_hint = '續查' in M.calls[-1]['instructions']
        claim = L.store.claim_delivery(first['delivery_id'])
        L.store.start_delivery_attempt(claim['id'], claim['lease_token'])
        L.store.finish_delivery(claim['id'], claim['lease_token'], message_id='9900')

        def follow(record):
            found = re.search(r'cursor 填 "(p[0-9a-f]{12})"', record['instructions'])
            return {**page, 'cursor': found.group(1) if found else None}
        M.script['下一頁'] = follow
        nxt = await ask(LEADER, '下一頁')
        t2 = text_of(L, nxt) if nxt.get('ok') else ''
        saved = json.loads(L.row("SELECT result_json FROM operation_requests WHERE idempotency_key=?", 'task-list-handoff:' + first['delivery_id'])['result_json'])
        facts['first_page_is_never_called_complete_and_unsent_page_is_not_followed'] = bool(
            '還有更多' in t1 and '全部' not in t1 and len(rows_of(t1)) == 2 and not pending_hint)
        facts['next_page_follows_the_sent_page_without_repeats_or_the_sealed_cursor'] = bool(
            nxt.get('ok') and [x.split('」')[0].split('「')[1] for x in rows_of(t2)] == ['丙', '丁'] and '還有更多' in t2
            and saved['cursor'] and saved['cursor'] not in M.calls[-1]['instructions'])
        M.script['壞掉的續頁'] = {**page, 'cursor': 'pdeadbeef0123'}
        checks.clear()
        bad = await ask(LEADER, '壞掉的續頁')
        facts['forged_continuation_is_rejected_before_any_live_check'] = bool(not bad.get('ok') and bad.get('error_code') == 'INVALID_ARGUMENT' and not checks)

        # ---- filters in the source-free DM: the legacy 5-key payload lists OPEN work only; history needs an explicit statuses; both
        # phases run ONE query; an owner filter is never available here (no Member Context) and is refused, not ignored
        default_text = text_of(L, await ask(LEADER, '列出我指派的所有任務'))
        M.script['含已取消'] = {**ARGS, 'list_scope': 'team_tasks', 'statuses': ['cancelled']}
        history_text = text_of(L, await ask(LEADER, '含已取消'))
        M.script['逾期的'] = {**ARGS, 'list_scope': 'team_tasks', 'overdue': True}
        overdue_text = text_of(L, await ask(LEADER, '逾期的'))
        M.script['依負責人'] = {**ARGS, 'list_scope': 'team_tasks', 'owner_ref': 'u1'}
        checks.clear()
        by_owner = await ask(LEADER, '依負責人')
        facts['source_free_dm_default_lists_open_work_only_and_says_so'] = bool(
            '已結案' not in default_text and len(rows_of(default_text)) == 8 and '狀態：進行中、受阻（未含已完成與已取消）' in default_text)
        facts['source_free_dm_explicit_statuses_show_history_with_the_matching_header'] = bool(
            [x.split('」')[0].split('「')[1] for x in rows_of(history_text)] == ['已結案'] and '狀態：已取消' in history_text
            and '未含已完成' not in history_text and '<#700>' in history_text)
        facts['source_free_dm_overdue_filter_is_open_only_and_labelled'] = bool(
            [x.split('」')[0].split('「')[1] for x in rows_of(overdue_text)] == ['甲', '乙'] and '逾期條件：僅已逾期' in overdue_text)
        facts['source_free_dm_owner_filter_is_refused_before_any_live_check'] = bool(
            not by_owner.get('ok') and by_owner.get('error_code') == 'INVALID_ARGUMENT' and not checks)

        # ---- an explicit #channel DM keeps its exact scope, tools and rendering (no channel mentions)
        M.script['這個頻道有哪些任務'] = {**ARGS, 'list_scope': 'team_tasks'}
        checks.clear()
        scoped = await ask(LEADER, '這個頻道有哪些任務', extra={'source_channel_id': CHANNEL})
        t = text_of(L, scoped) if scoped.get('ok') else ''
        names = set(M.calls[-1]['names'])
        facts['explicit_channel_dm_keeps_exact_scope_tools_and_plain_rendering'] = bool(
            scoped.get('ok') and t.startswith('【團隊任務｜本頻道】') and '所有可見頻道' not in t and len(rows_of(t)) == 3 and '<#' not in t and '丁' not in t and '戊' not in t
            and {'list_tasks', 'record_task_progress', 'get_task_progress'} <= names
            and checks and all(b == (A,) for b, r, _ in checks) and sources_of(L, scoped) == [A])

        # ---- one source-free session, no project data in later source-free memory, nothing written
        M.script['謝謝'] = None
        await ask(LEADER, '謝謝')
        sessions = {L.row('SELECT conversation_id AS c FROM conversation_messages WHERE delivery_id=?', o['delivery_id'])['c']
                    for o in (hello, team, first, nxt)}
        facts['source_free_session_is_isolated_and_project_turns_stay_out_of_memory'] = bool(
            len(sessions) == 1 and not any(w in json.dumps(M.calls[-1]['memory'], ensure_ascii=False) for w in ('甲', '丙', '同名')))
    facts['read_only_run_changes_no_task_settings_or_pending_rows'] = counts() == before
    return facts


def main():
    with TemporaryDirectory(prefix='task-cross-') as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps({k: bool(v) for k, v in facts.items()}, ensure_ascii=False, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
