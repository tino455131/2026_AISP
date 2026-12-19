"""Offline regression of P0-5/P0-6: the source-free DM reads and reports task progress by NAME or POSITION (real SQLite, no network).

    python -m meeting_ai.check_task_dm_resolution

It drives the PRODUCTION DM path end to end (``ask_dm.answer_dm`` -> ``ask_channel.run`` -> native tool loop -> the backend adapters
``task_progress_lookup`` / ``task_progress_report`` -> the REAL registered ``get_task_progress`` / ``record_task_progress`` ->
``prepare_dm_reply`` and the preview delivery queue) on a temporary DB. Only the edges are fakes: the OpenAI client (a scripted model that
only ever picks a tool and STRUCTURED arguments: a title or an ordinal, never an id), the Discord live ACL (``check_source_set``: allow
unless the actor is denied a source; every request is logged) and the outbox receipt (claim -> start -> finish). The product code never
looks at the question text.

Facts: lazy (a greeting costs nothing and the adapters exist only in the source-free DM), literal title resolution (exact before
substring, normalized), role (only the leader reads, only the owner reports), same-title tasks across channels answered with numbered
options that show the channel, follow-up by position on the delivered page (read), a report that is ambiguous keeps NO report text and
needs the owner to repeat it with the chosen position, the report is only ever a preview with the human confirm path (no implicit
confirmation, no read -> write), the preview is queued on exactly the selected task's sources, ordinals are relative to the page the user
was shown (a next page starts again at 1, no duplicates), a changed task / out-of-range position / hidden task is a neutral refusal, a
channel-mention DM keeps its exact scope and tools. Exit code 0 only if every fact is true.
"""
import asyncio
import json
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import TeamStore, StorageError, task_ops as ops
from team_storage.access_policy import SourceAccessResult
from . import ask_channel, ask_dm, task_dm_lookup as D, task_list_render
from .check_task_cross_channel import ARGS, DM, imports_of, rows_of, seed, sources_of, text_of
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_services import BOT, MEMBER, OTHER, Lab
from .task_services import PREVIEW_TEXT, PREVIEW_UNSENT_TEXT

COUNTED = ('tasks', 'task_proposals', 'scheduled_jobs', 'pending_actions', 'progress_updates')
LOCAL = {'task_progress_lookup', 'task_progress_report'}


class Model:
    """Scripted Responses stub: ``script[question]`` = (tool, arguments) | [steps] | callable(record) -> those; no entry = answer."""
    def __init__(self):
        self.calls, self.script = [], {}

    async def create(self, **kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        outputs = [i['output'] for i in items if isinstance(i, dict) and i.get('type') == 'function_call_output']
        first = items[0]['content']
        data = json.loads(first) if str(first).startswith('{') else {'question': first}
        record = {'question': data.get('question'), 'names': [t['name'] for t in kw.get('tools', [])],
                  'instructions': kw.get('instructions', ''), 'outputs': outputs}
        self.calls.append(record)
        steps = self.script.get(record['question'])
        if callable(steps):
            steps = steps(record)
        steps = [] if steps is None else [steps] if isinstance(steps, tuple) else steps
        if len(outputs) < len(steps):
            name, args = steps[len(outputs)]
            call = SimpleNamespace(type='function_call', name=name, arguments=json.dumps(args), call_id='call-%d' % len(self.calls),
                                   caller=None, model_dump=lambda **k: {'type': 'function_call', 'name': 'x', 'call_id': 'x', 'arguments': '{}'})
            return SimpleNamespace(status='completed', output=[call], output_text='')
        return SimpleNamespace(status='completed', output=[], output_text='MODEL_COMPOSED_TEXT' if outputs else '你好，需要什麼協助？')


def lookup(title=None, ordinal=None):
    return 'task_progress_lookup', {'title_query': title, 'ordinal': ordinal}


def report(title=None, ordinal=None, text='已完成XYZ', status='completed'):
    return 'task_progress_report', {'title_query': title, 'ordinal': ordinal, 'progress_status': status, 'shared_text': text,
                                    'blockers': None, 'estimated_completion_at': None}


def titles(text):
    return [x.split('」')[0].split('「')[1] for x in rows_of(text)]


async def walkthrough(root):
    L = Lab(Path(root) / 'lab', {})
    A, B, C = L.source, L.source_b, L.source_c
    ids = {}
    for key, title, owner, days, sources in (('t1', '驗收海報', MEMBER, 1, (A,)), ('t2', '驗收海報', OTHER, 2, (B,)),
                                              ('t3', '獨特任務', MEMBER, 3, (A,)), ('t4', '簡報', MEMBER, 4, (A,)),
                                              ('t5', '簡報修正', OTHER, 5, (B,)), ('t6', '雙頻道回報', MEMBER, 6, (A,)),
                                              ('t7', '雙頻道回報', MEMBER, 7, (B,)), ('t8', '機密任務', MEMBER, 8, (C,))):
        ids[key] = seed(L, title, owner, days, sources, key)
    ids['x1'] = seed(L, '審稿', MEMBER, 40, (C,), 'x1')          # exact title, but in a channel the leader will be denied
    ids['x2'] = seed(L, '審稿修訂', MEMBER, 41, (A,), 'x2')       # visible substring match
    for i in range(41):                                            # 41 metadata hits, all in the denied channel
        seed(L, '大量任務', MEMBER, 50 + i, (C,), 'bulk%d' % i)
    L.seed_progress(ids['t3'], MEMBER, '海報初稿完成', sources=(A,))
    L.seed_progress(ids['t2'], OTHER, 'B頻道進度', sources=(B,))
    L.seed_progress(ids['t8'], MEMBER, '機密進度', sources=(C,))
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

    def handoff(out):
        return json.loads(L.row('SELECT result_json FROM operation_requests WHERE idempotency_key=?',
                                'task-list-handoff:' + out['delivery_id'])['result_json'])

    def preview(out):
        # the button-bearing preview IS the turn's one reply delivery (never a second workflow delivery)
        did = out['delivery_id']
        content = L.row('SELECT a.content AS c FROM artifacts a JOIN deliveries d ON d.artifact_id=a.id WHERE d.id=?', did)['c']
        authority = json.loads(L.row('SELECT result_json FROM operation_requests WHERE idempotency_key=?', 'workflow-delivery:' + did)['result_json'])
        return content, sorted(s for s, _ in authority['source_versions'])

    def n_deliveries():
        return L.row('SELECT count(*) AS n FROM deliveries')['n']

    def single_preview(out, shown, before_n):
        """The one delivery of the turn: a control preview artifact bound to the stored question/answer pair, no plain reply."""
        paired = L.row("SELECT count(*) AS n FROM conversation_messages m JOIN artifacts a ON a.id=m.artifact_id "
                       "WHERE m.delivery_id=? AND m.role='assistant' AND a.purpose='confirmation_preview'", out['delivery_id'])['n']
        return bool('workflow_delivery_ids' not in out and n_deliveries() == before_n + 1 and paired == 1
                    and shown.startswith('📝 **待確認：共享進度**\n\n工作：') and '\n頻道：<#' in shown and '\n期限：' in shown
                    and '\n狀態：已完成\n\n**要分享的內容**\n已完成XYZ\n' in shown and shown.endswith('請核對以上內容，再按「確認此版本」。')
                    and PREVIEW_TEXT not in shown)

    def pending(task):
        return L.row("SELECT * FROM pending_actions WHERE kind='progress_share' AND task_id=? ORDER BY rowid DESC", task)

    facts = {}
    facts['adapter_schemas_carry_only_a_structured_target_never_ids'] = bool(
        set(D.LookupArgs.model_fields) == {'title_query', 'ordinal'}
        and set(D.ReportArgs.model_fields) == {'title_query', 'ordinal', 'progress_status', 'shared_text', 'blockers', 'estimated_completion_at'})
    facts['no_phrase_router_in_the_new_modules'] = all(not {'re', 'regex'} & imports_of(m) for m in (D, task_list_render))
    before = counts()
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'stub', 'VOICE_BOT_TOKEN': 'stub', 'MEETING_SUMMARY_MODEL': 'stub-model'}))
        stack.enter_context(mock.patch.object(ask_channel, 'AsyncOpenAI', Client))
        stack.enter_context(mock.patch.object(ask_channel.ToolMode, 'from_env', staticmethod(lambda m: SimpleNamespace(mode='direct', model='stub-model'))))
        stack.enter_context(mock.patch.object(ask_dm, 'check_source_set', check))
        stack.enter_context(mock.patch.object(ask_dm, 'TeamStore', lambda db: TeamStore(db, clock=L.world.clock)))
        stack.enter_context(mock.patch.object(ops, 'list_candidates', spy))

        # ---- lazy: a greeting costs nothing; the adapters exist only in the source-free DM
        hello = await ask(LEADER, '你好')
        facts['greeting_costs_no_discovery_no_live_check_and_one_model_call'] = bool(hello.get('ok') and not checks and not listed and len(M.calls) == 1)
        facts['source_free_dm_offers_the_two_adapters_beside_list_tasks'] = LOCAL | {'list_tasks'} <= set(M.calls[-1]['names'])

        # ---- leader: unique title, literal resolution (exact before substring, normalized), real TOOL08
        M.script['獨特任務目前進度？'] = lookup('獨特任務')
        checks.clear()
        one = await ask(LEADER, '獨特任務目前進度？')
        wire = ''.join(M.calls[-1]['outputs'])
        facts['unique_title_reads_the_real_latest_confirmed_progress'] = bool(
            one.get('ok') and '海報初稿完成' in wire and '"known"' in wire and ids['t3'] not in wire and sources_of(L, one) == [A])
        facts['live_checks_are_per_source_least_privilege_and_only_the_task_sources'] = bool(
            checks and all(set(r) <= set(b) and len(b) == 1 for b, r, _ in checks) and {s for _, r, _ in checks for s in r} == {A})
        M.script['子字串'] = lookup('  獨特 ')
        part = await ask(LEADER, '子字串')
        facts['substring_and_whitespace_normalized_title_resolves'] = bool(part.get('ok') and '海報初稿完成' in ''.join(M.calls[-1]['outputs']))
        M.script['精確優先'] = lookup('簡報')
        exact = await ask(LEADER, '精確優先')
        facts['exact_title_wins_over_a_longer_title_that_contains_it'] = bool(      # a substring tier would have asked "which one?"
            exact.get('ok') and '"unknown"' in ''.join(M.calls[-1]['outputs']) and text_of(L, exact) == 'MODEL_COMPOSED_TEXT')

        # ---- role (P49): the live OWNER reads their own task's progress through the real tool (only that task's sources are
        # checked); another member finds nothing - no existence hint and no live check
        M.script['成員查進度'] = lookup('獨特任務')
        checks.clear()
        own = await ask(MEMBER, '成員查進度')
        facts['owner_lookup_reads_own_task_progress_with_a_live_check_of_only_its_sources'] = bool(
            own.get('ok') and '海報初稿完成' in ''.join(M.calls[-1]['outputs']) and '"known"' in ''.join(M.calls[-1]['outputs'])
            and checks and {s for _, r, _ in checks for s in r} == {A})
        M.script['他人查進度'] = lookup('獨特任務')
        checks.clear()
        denied = await ask(OTHER, '他人查進度')
        facts['non_owner_member_lookup_finds_nothing_before_any_live_check'] = bool(
            denied.get('ok') and D.NOT_FOUND in text_of(L, denied) and not checks)

        # ---- same title in two channels: numbered options with channels, then a follow-up by position
        M.script['驗收海報現在進度？'] = lookup('驗收海報')
        n0 = len(M.calls)
        amb = await ask(LEADER, '驗收海報現在進度？')
        t = text_of(L, amb)
        lines = rows_of(t)
        saved = handoff(amb)
        facts['same_title_across_channels_gets_backend_numbered_options_with_channels'] = bool(
            amb.get('ok') and len(M.calls) - n0 == 1 and len(lines) == 2 and lines[0].startswith('1. 「驗收海報」') and lines[1].startswith('2. 「驗收海報」')
            and '<#700>' in lines[0] and '<#701>' in lines[1] and '<@31>' in lines[0] and '<@32>' in lines[1]
            and 'MODEL_COMPOSED_TEXT' not in t and sources_of(L, amb) == sorted([A, B]) and not re.search(r'[0-9a-f]{12,}', t))
        facts['choice_page_is_handed_over_as_refs_and_task_ids_only'] = bool(
            saved.get('kind') == 'choice' and saved.get('intent') == 'read' and saved.get('shown') is True
            and [(i['n'], i['task']) for i in saved['items']] == [(1, ids['t1']), (2, ids['t2'])] and saved['cursor'] is None)
        M.script['第二個'] = lookup(None, 2)
        n1 = len(M.calls)
        checks.clear()
        picked = await ask(LEADER, '第二個')
        wire = ''.join(M.calls[-1]['outputs'])
        facts['follow_up_ordinal_reads_the_selected_option_through_the_real_tool'] = bool(
            picked.get('ok') and 'B頻道進度' in wire and '"known"' in wire and sources_of(L, picked) == [B]
            and 'in_progress' not in wire and '進行中' in wire
            and all(set(r) <= {B} for _, r, _ in checks))
        facts['prompt_gets_an_ordinal_hint_without_titles_or_ids'] = bool(
            '選項' in M.calls[n1]['instructions'] and '共 2 筆' in M.calls[n1]['instructions']
            and '驗收海報' not in M.calls[n1]['instructions'] and ids['t1'] not in M.calls[n1]['instructions'])
        facts['reads_and_choice_pages_write_nothing'] = counts() == before

        # ---- ambiguous REPORT: no private text kept, no preview, no guess; the owner repeats it with the position
        M.script['雙頻道回報'] = report('雙頻道回報')
        c0 = counts()
        ambr = await ask(MEMBER, '雙頻道回報')
        t = text_of(L, ambr)
        saved = handoff(ambr)
        facts['ambiguous_report_asks_for_a_choice_and_keeps_no_report_text'] = bool(
            ambr.get('ok') and len(rows_of(t)) == 2 and '<#700>' in t and '<#701>' in t and '重新傳送完整的回報內容' in t
            and 'XYZ' not in json.dumps(saved, ensure_ascii=False) and 'XYZ' not in t and saved['kind'] == 'choice' and saved['intent'] == 'report'
            and 'workflow_delivery_ids' not in ambr and counts() == c0)
        M.script['只說第二個'] = lookup(None, 2)
        wrong = await ask(MEMBER, '只說第二個')
        facts['a_report_choice_cannot_be_used_for_a_read_and_writes_nothing'] = bool(
            wrong.get('ok') and D.WRONG_CHOICE[D.READ] in text_of(L, wrong) and counts() == c0)
        M.script['重述回報第二個'] = report(None, 2)
        checks.clear()
        events0 = L.row('SELECT count(*) AS n FROM confirmation_events')['n']
        n0 = n_deliveries()
        rep = await ask(MEMBER, '重述回報第二個')
        row = pending(ids['t7'])
        shown, psources = preview(rep) if rep.get('delivery_id') else ('', [])
        facts['repeated_report_with_the_chosen_position_creates_only_a_preview'] = bool(
            rep.get('ok') and shown == text_of(L, rep) and single_preview(rep, shown, n0) and '\n頻道：<#701>\n' in shown and row is not None
            and row['state'] == 'awaiting_confirmation' and row['required_confirmer'] == MEMBER
            and row['base_version'] == L.row('SELECT version FROM tasks WHERE id=?', ids['t7'])['version']
            and counts()['pending_actions'] == c0['pending_actions'] + 1 and counts()['progress_updates'] == c0['progress_updates'])
        res_sources = L.row('SELECT group_concat(source_id) AS s FROM resource_sources WHERE resource_id=(SELECT artifact_id FROM deliveries WHERE id=?)',
                            rep['delivery_id'])['s']
        facts['preview_is_queued_on_exactly_the_selected_tasks_sources'] = bool(psources == [B] and res_sources == B)
        facts['no_other_task_got_a_draft_and_nothing_was_confirmed'] = bool(
            pending(ids['t6']) is None and L.row('SELECT count(*) AS n FROM confirmation_events')['n'] == events0)

        # ---- unique title report; and a read can never be followed by a write in the same turn
        M.script['獨特任務我做完了'] = report('獨特任務')
        c1 = counts()
        n1 = n_deliveries()
        mine = await ask(MEMBER, '獨特任務我做完了')
        mine_shown = text_of(L, mine) if mine.get('delivery_id') else ''
        facts['unique_title_report_is_a_preview_with_the_backend_receipt'] = bool(
            mine.get('ok') and single_preview(mine, mine_shown, n1) and '\n頻道：<#700>\n' in mine_shown
            and counts()['pending_actions'] == c1['pending_actions'] + 1 and pending(ids['t3']) is not None and preview(mine)[1] == [A])
        # ---- replay of the SAME event returns the same single preview delivery and creates nothing new
        replay_req = {'guild_id': GUILD, 'member_id': MEMBER, 'dm_channel_id': DM, 'event_key': 'message:' + L.world.snowflake(),
                      'bot_user_id': BOT, 'question': '簡報回報重送'}
        M.script['簡報回報重送'] = report('簡報', text='已完成XYZ')
        first_try = await ask_dm.answer_dm(str(L.store.path), replay_req)
        n_replay, c_replay = n_deliveries(), counts()
        second_try = await ask_dm.answer_dm(str(L.store.path), replay_req)
        facts['replayed_event_returns_the_same_single_preview_delivery_and_creates_nothing'] = bool(
            first_try.get('ok') and second_try.get('ok') and second_try['delivery_id'] == first_try['delivery_id']
            and 'workflow_delivery_ids' not in first_try and 'workflow_delivery_ids' not in second_try
            and n_deliveries() == n_replay and counts() == c_replay
            and L.row("SELECT count(*) AS n FROM conversation_messages WHERE event_key IN (?,?)",
                      'dm-input:' + replay_req['event_key'], 'dm-output:' + replay_req['event_key'])['n'] == 2)
        # ---- a preview that cannot be created stores NOTHING of the bound turn and says so truthfully (no orphan, no fake preview)
        M.script['簡報回報失敗'] = report('簡報', text='失敗內容')
        n_fail = n_deliveries()
        with mock.patch.object(TeamStore, '_queue_confirmation_preview_in_transaction', side_effect=StorageError('INVALID_EVIDENCE')):
            failed = await ask(MEMBER, '簡報回報失敗')
        facts['preview_creation_failure_is_truthful_fail_closed_with_one_plain_reply'] = bool(
            failed.get('ok') and text_of(L, failed) == PREVIEW_UNSENT_TEXT and 'workflow_delivery_ids' not in failed
            and n_deliveries() == n_fail + 1
            and L.row("SELECT count(*) AS n FROM artifacts a JOIN deliveries d ON d.artifact_id=a.id WHERE d.id=? AND a.purpose='query_answer'",
                      failed['delivery_id'])['n'] == 1)
        M.script['先查再回報'] = [lookup('獨特任務'), report('獨特任務')]
        c2 = counts()
        chain = await ask(LEADER, '先查再回報')
        facts['no_write_after_another_tool_in_the_same_turn'] = bool(
            chain.get('ok') and 'not_available_after_another_tool' in ''.join(M.calls[-1]['outputs']) and counts() == c2)
        M.script['非主責回報'] = report('獨特任務')
        c3 = counts()
        foreign = await ask(OTHER, '非主責回報')
        facts['only_the_owner_can_report_and_a_stranger_learns_nothing'] = bool(
            foreign.get('ok') and D.NOT_FOUND in text_of(L, foreign) and counts() == c3)

        # ---- list pages: ordinals are relative to the DISPLAYED page; the next page starts again at 1 without repeats
        page = {**ARGS, 'list_scope': 'team_tasks', 'limit': 2}
        M.script['列出全組任務'] = ('list_tasks', page)
        first = await ask(LEADER, '列出全組任務')
        t1 = text_of(L, first)
        saved1 = handoff(first)
        M.script['第二筆目前進度？'] = lookup(None, 2)
        second = await ask(LEADER, '第二筆目前進度？')
        facts['list_then_second_item_reads_that_task'] = bool(
            titles(t1) == ['驗收海報', '驗收海報'] and saved1['kind'] == 'list' and saved1['shown'] is True
            and 'B頻道進度' in ''.join(M.calls[-1]['outputs']) and second.get('ok'))

        def follow(record):
            found = re.search(r'cursor 填 "(p[0-9a-f]{12})"', record['instructions'])
            return 'list_tasks', {**page, 'cursor': found.group(1) if found else None}
        M.script['下一頁'] = follow
        nxt = await ask(LEADER, '下一頁')
        t2 = text_of(L, nxt)
        saved2 = handoff(nxt)
        facts['next_page_is_numbered_from_one_and_never_repeats_a_row'] = bool(
            [x.split('.')[0] for x in rows_of(t2)] == ['1', '2'] and titles(t2) == ['獨特任務', '簡報'] and len(saved2['items']) == 2
            and not {i['task'] for i in saved1['items']} & {i['task'] for i in saved2['items']})
        M.script['第一個進度？'] = lookup(None, 1)
        third = await ask(LEADER, '第一個進度？')
        facts['ordinal_after_next_page_means_the_displayed_page_not_the_first_page'] = bool(
            third.get('ok') and '海報初稿完成' in ''.join(M.calls[-1]['outputs']))

        # ---- stale / out of range / hidden: neutral refusals, nothing read
        M.script['第九個'] = lookup(None, 9)
        checks.clear()
        far = await ask(LEADER, '第九個')
        facts['position_beyond_the_displayed_page_is_refused'] = bool(far.get('ok') and D.STALE in text_of(L, far) and not checks)
        page1 = await ask(LEADER, '列出全組任務')                         # page 1 again (a fresh sent page replaces the old one)
        with L.store.connection(write=True) as c:
            c.execute('UPDATE tasks SET version=version+1 WHERE id=?', (ids['t2'],))
        checks.clear()
        changed = await ask(LEADER, '第二筆目前進度？')
        facts['changed_task_never_silently_remaps_a_position'] = bool(
            page1.get('ok') and changed.get('ok') and D.STALE in text_of(L, changed) and not checks
            and 'MODEL_COMPOSED_TEXT' not in text_of(L, changed))
        deny[LEADER] = {C}
        M.script['機密任務現在進度？'] = lookup('機密任務')
        checks.clear()
        hidden = await ask(LEADER, '機密任務現在進度？')
        t = text_of(L, hidden)
        facts['hidden_channel_task_is_indistinguishable_from_no_match'] = bool(
            hidden.get('ok') and D.NOT_FOUND in t and '機密' not in t and '<#702>' not in t and sources_of(L, hidden) == []
            and all(b == (C,) for b, r, _ in checks))
        # a hidden EXACT title must not shadow a visible substring match; 41 hits that are all hidden answer like no hit at all
        M.script['審稿現在進度？'] = lookup('審稿')
        checks.clear()
        shadow = await ask(LEADER, '審稿現在進度？')
        facts['hidden_exact_title_does_not_shadow_a_visible_substring_match'] = bool(
            shadow.get('ok') and '"unknown"' in ''.join(M.calls[-1]['outputs']) and sources_of(L, shadow) == [A])
        M.script['大量任務進度？'] = lookup('大量任務')
        M.script['完全不存在進度？'] = lookup('完全不存在')
        many = await ask(LEADER, '大量任務進度？')
        none = await ask(LEADER, '完全不存在進度？')
        facts['forty_one_hidden_hits_answer_exactly_like_no_hit'] = bool(
            text_of(L, many) == text_of(L, none) == D.NOT_FOUND and sources_of(L, many) == [])
        deny.clear()

        # ---- an explicit #channel DM keeps its exact scope and tools (no adapters there)
        scoped = await ask(LEADER, '你好', extra={'source_channel_id': CHANNEL})
        names = set(M.calls[-1]['names'])
        facts['explicit_channel_dm_keeps_registry_tools_and_gets_no_adapters'] = bool(
            scoped.get('ok') and not names & LOCAL and {'list_tasks', 'record_task_progress', 'get_task_progress'} <= names)
    return facts


def main():
    with TemporaryDirectory(prefix='task-dm-resolve-') as root:
        facts = asyncio.run(walkthrough(root))
    print(json.dumps({k: bool(v) for k, v in facts.items()}, ensure_ascii=False, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
