"""P52 regression: referencing an EXISTING task instead of duplicating it (offline, real SQLite, synthetic data, no network).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_reference

Two layers, both on the REAL code:
  * "Rig mock chat": the real ``ask_channel._answer_request`` path (check_task_semantic.Rig) with a scripted MODEL. The script only
    decides which native tool the model calls (``reference_existing_task`` / ``assign_task`` / ``update_task`` / plain text) and
    with which ref; every judgement about meaning (paraphrase, language, "another task", uncertainty) is the script's, never the
    backend's. The backend is checked for what it must do: show the authorized catalog, redeem exactly one ref, write a factual
    receipt, and change nothing.
  * Lab: the same services driven directly (check_task_services.Lab) for permission, forged/stale/foreign refs, truncation,
    no-write proof, the reusable catalog (P28-A) and the list/update regression.
Exit code 0 only if every named check passes.
"""
import ast
import asyncio
import inspect
import json
import sys
import textwrap
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, utc
from team_storage.time_display import clock_for
from . import ask_channel, task_services
from .ask_channel import _task_state
from .check_task_resolution_runtime import CHANNEL, LEADER
from .check_task_semantic import Rig, cand, why
from .check_task_services import MEMBER, OTHER, Auth, Lab, listing, upd
from .conversation_context import MAX_CANDIDATES, MAX_STATE_CHARS
from .native_stub import task_arguments, task_tool_for
from .task_services import REFERENCE_INSTRUCTIONS, REFERENCE_TOOL, REFERENCE_UNKNOWN_TEXT, TaskBinder, task_catalog

FORGED = 't' + '0' * 12


def _items(state):
    return ((state or {}).get('task_candidates') or {}).get('items', [])


def ref_of(title):
    """Scripted MODEL behaviour: pick, from the state it was shown, the ref of the task it judged to be the one meant."""
    def pick(state):
        return {'task_ref': next((i['ref'] for i in _items(state) if i['title'] == title), FORGED)}
    return pick


def request(*args, new_task=False, **kw):
    """Scripted native task call (a clear, complete leader assignment): the legacy intent picks the tool, which is the operation."""
    candidate = cand(*args, single=True, **kw)['task_candidate']
    candidate['new_task'] = new_task
    return task_tool_for(candidate), task_arguments(candidate)


class Chat(Rig):
    """The semantic Rig with a model that follows a per-question plan: (tool, arguments | callable(state) -> arguments) or
    ('say', text). It records every model request (count, tools, instructions, the JSON state it was shown)."""
    def __init__(self, root):
        super().__init__(root)
        self.plan, self.requests, self.state, self.instructions = {}, [], None, ''

    def seed(self, title, owner='32', days=3, status=None):
        task = self.store.assign_task(self.world.team, LEADER, title, title, owner, utc(self.world.clock() + timedelta(days=days)),
                                      source_ids=(self.world.source,), assignment_event_key='seed-' + title, owner_source_access='allow')
        if status:
            with self.store.connection(write=True) as c:
                c.execute('UPDATE tasks SET status=?,version=version+1,cancelled_at=? WHERE id=?', (status, self.store.now(), task['id']))
        return task['id']

    # records every chat turn legitimately adds (reply delivery, its artifact/resource, conversation memory, request ledger)
    NORMAL = frozenset({'operation_requests', 'deliveries', 'artifacts', 'resources', 'conversation_sessions', 'conversation_messages'})

    def snapshot(self):
        """Full task rows (order independent: sorted by id) plus the counts of every OTHER side-effect table (proposals, jobs,
        evidence, pending actions, ...); only the normal per-chat records above are excluded."""
        counts = {k: v for k, v in self.world.counts().items() if k not in self.NORMAL}
        return sorted(self.w.rows('SELECT * FROM tasks'), key=lambda row: row['id']), counts

    async def create(self, **kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        self.requests.append(kw)
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return SimpleNamespace(status='completed', output=[], output_text='ok')
        user = items[0]['content']
        data = json.loads(user) if str(user).startswith('{') else {'question': user}
        question = data.get('question')
        self.calls.append(question)
        self.names = [t.get('name') for t in kw.get('tools', [])]
        self.state, self.instructions = data.get('state'), kw.get('instructions', '')
        tool, args = self.plan.get(question) or ('say', 'ok')
        if tool == 'say' or tool not in self.names:
            return SimpleNamespace(status='completed', output=[], output_text=args if tool == 'say' else 'ok')
        args = args(self.state) if callable(args) else args
        call = SimpleNamespace(type='function_call', name=tool, arguments=json.dumps(args, ensure_ascii=False),
                               call_id='call-%d' % len(self.requests), caller=None,
                               model_dump=lambda **k: {'type': 'function_call', 'name': tool, 'call_id': 'x', 'arguments': '{}'})
        return SimpleNamespace(status='completed', output=[call], output_text='')


# ------------------------------------------------------------------------------------------------ Rig mock chat
async def paraphrase_in_another_language_references_without_duplicate(r):
    r.seed('登入頁', '32', 3)
    before = r.snapshot()
    question = 'Could you please have Hua build the sign-in screen? Thanks.'
    r.plan[question] = (REFERENCE_TOOL, ref_of('登入頁'))
    a = await r.say(question)
    block = (r.state or {}).get('task_candidates', {})
    shown = next((i for i in block.get('items', []) if i['title'] == '登入頁'), {})
    return why(REFERENCE_TOOL in r.names and a.result.get('ok') and '登入頁' in a.text and '<@32>' in a.text
               and '沒有新增或修改' in a.text and shown.get('due') and shown['due'] in a.text and shown.get('owner') == '<@32>'
               and block.get('complete') is True and REFERENCE_TOOL in r.instructions and REFERENCE_INSTRUCTIONS.strip()[:12] in r.instructions
               and len(r.requests) == 1 and r.snapshot() == before and len(r.tasks()) == 1,
               a.text, shown, len(r.requests))


async def chinese_paraphrase_references_and_negated_or_new_work_is_the_models_choice(r):
    r.seed('影片拍攝', '32', 3)
    before = r.snapshot()
    again, other = '那個拍片的案子現在怎麼樣了', '另外想請小華整理經費表，明天 15:00 前'
    r.plan[again] = (REFERENCE_TOOL, ref_of('影片拍攝'))
    r.plan[other] = request('assign', '整理經費表', '小華', '明天 15:00', hint='2026-12-10 15:00')
    a = await r.say(again)
    same = r.snapshot() == before
    b = await r.say(other)
    titles = sorted(t['title'] for t in r.tasks())
    return why('影片拍攝' in a.text and same and titles == ['影片拍攝', '整理經費表'], a.text, b.text, titles)


async def explicit_separate_task_and_normalized_duplicate_safety(r):
    """The existing structural guard stays: a title whose normalized identifier (whitespace removed, lower-cased) equals a stored
    task's is blocked unless the model flags ``new_task``. Whether two wordings mean the same task is never decided here."""
    steps = (('把Poster任務交給小華，期限明天 15:00', request('assign', 'Poster', '小華', '明天 15:00', hint='2026-12-10 15:00')),
             ('再把poster任務交給小華，期限明天 16:00', request('assign', 'poster', '小華', '明天 16:00', hint='2026-12-10 16:00')),
             ('再把Pos ter任務交給小華，期限明天 17:00', request('assign', 'Pos ter', '小華', '明天 17:00', hint='2026-12-10 17:00')),
             ('另開一個Poster任務給小華，期限明天 18:00', request('assign', 'Poster', '小華', '明天 18:00', hint='2026-12-10 18:00', new_task=True)))
    counts = []
    for text, step in steps:
        r.plan[text] = step
        await r.say(text)
        counts.append(len(r.tasks()))
    return why(counts == [1, 1, 1, 2], counts, [t['title'] for t in r.tasks()])


async def same_text_different_tool_choice_is_the_models_call(r):
    """Identical user text: the scripted model first judges it an existing task (reference: nothing created), then, with the
    same text, explicitly a separate one (assign_task new_task=true: created). The backend only enforces the structure."""
    r.seed('海報', '32', 3)
    text = '海報這件事小華負責，期限明天 15:00'
    before = r.snapshot()
    r.plan[text] = (REFERENCE_TOOL, ref_of('海報'))
    a = await r.say(text)
    same = r.snapshot() == before
    r.plan[text] = request('assign', '海報', '小華', '明天 15:00', hint='2026-12-10 15:00', new_task=True)
    b = await r.say(text)
    return why('海報' in a.text and same and len(r.tasks()) == 2, a.text, b.text, len(r.tasks()))


async def cancelled_task_is_reported_never_recreated_or_reopened(r):
    tid = r.seed('舊海報', '32', 3, status='cancelled')
    before = r.snapshot()
    question = '之前那個海報後來呢'
    r.plan[question] = (REFERENCE_TOOL, ref_of('舊海報'))
    a = await r.say(question)
    row = r.w.rows('SELECT status FROM tasks WHERE id=?', tid)[0]
    return why('舊海報' in a.text and '已取消' in a.text and '沒有重新開啟' in a.text and row['status'] == 'cancelled'
               and r.snapshot() == before and len(r.tasks()) == 1, a.text)


async def uncertain_or_unknown_ref_is_clarified_never_forced(r):
    r.seed('甲', '32', 3)
    r.seed('乙', '32', 4)
    before = r.snapshot()
    vague, forged = '那個任務', '幫我看一下那件事'
    r.plan[vague] = ('say', '請問你指的是「甲」還是「乙」？')
    r.plan[forged] = (REFERENCE_TOOL, {'task_ref': FORGED})
    a, b = await r.say(vague), await r.say(forged)
    return why('請問你指的是「甲」還是「乙」？' in a.text and REFERENCE_UNKNOWN_TEXT in b.text and r.snapshot() == before
               and len(r.tasks()) == 2, a.text, b.text)


async def revoked_permission_returns_no_task_facts(r):
    r.seed('機密規劃', '32', 3)
    before = r.snapshot()
    question = '機密的那件事'
    r.plan[question] = (REFERENCE_TOOL, ref_of('機密規劃'))

    async def deny(db, guild, member, bounded, requested, *, permission_client=None):
        return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
    with mock.patch.object(ask_channel, 'check_source_set', deny):
        a = await r.say(question)
    return why('機密規劃' not in a.text and '機密規劃' not in json.dumps(r.requests, ensure_ascii=False) and r.snapshot() == before,
               a.text, a.result.get('error_code'))


async def update_task_cancel_keeps_working_with_the_same_refs(r):
    tid = r.seed('舊海報', '32', 3)
    question = '請取消舊海報'
    r.plan[question] = ('update_task', lambda s: {**ref_of('舊海報')(s), 'action': 'cancel', 'new_owner_mention': None, 'due_at': None})
    a = await r.say(question)
    row = r.w.rows('SELECT status FROM tasks WHERE id=?', tid)[0]
    return why(row['status'] == 'cancelled' and '已取消任務' in a.text and len(r.tasks()) == 1, a.text, a.result.get('error_code'))


async def catalog_is_bounded_at_25_and_says_it_is_incomplete(r):
    for n in range(MAX_CANDIDATES + 2):
        r.seed(f'任務{n:02d}', '32', n + 1)
    r.plan['有哪些任務'] = ('say', 'ok')
    await r.say('有哪些任務')
    block = (r.state or {}).get('task_candidates', {})
    return why(len(block.get('items', [])) == MAX_CANDIDATES == 25 and block.get('complete') is False and 'hint' in block
               and set(block) == {'trust', 'items', 'complete', 'hint'} and len(json.dumps(r.state, ensure_ascii=False)) <= MAX_STATE_CHARS,
               len(block.get('items', [])), sorted(block))


async def ordinary_member_sees_and_references_only_their_own_tasks(r):
    r.seed('我的工作', '31', 3)
    r.seed('別人的工作', '32', 4)
    before = r.snapshot()
    own, foreign = '我那件工作', '別人那件'
    r.plan[own] = (REFERENCE_TOOL, ref_of('我的工作'))
    r.plan[foreign] = (REFERENCE_TOOL, ref_of('別人的工作'))
    a = await r.say(own, author=MEMBER)
    titles = [i['title'] for i in _items(r.state)]
    owners = {i.get('owner') for i in _items(r.state)}
    b = await r.say(foreign, author=MEMBER)
    return why('我的工作' in a.text and titles == ['我的工作'] and owners == {'<@31>'} and '別人的工作' not in b.text
               and REFERENCE_UNKNOWN_TEXT in b.text and r.snapshot() == before, a.text, titles, b.text)


def backend_has_no_language_judgement_in_the_reference_path():
    """Code (not docstrings) of the reference target service, its receipt and the facts read use no regex, case folding,
    prefix/suffix tests or similarity helpers (the pre-existing structural title key is untouched and not part of this path)."""
    banned = {'re', 'difflib', 'SequenceMatcher', 'lower', 'upper', 'casefold', 'startswith', 'endswith', 'split',
              'fnmatch', 'get_close_matches'}
    seen = set()
    for function in (task_services.reference_task, task_services._reference_text, ops.reference_facts):
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(function)))):
            if isinstance(node, ast.Name):
                seen.add(node.id)
            elif isinstance(node, ast.Attribute):
                seen.add(node.attr)
    return why(not banned & seen, sorted(banned & seen))


# ------------------------------------------------------------------------------------------------ Lab (services directly)
async def lab_walkthrough(root):
    checks = []

    def check(name, ok, *facts):
        checks.append({'name': name, 'passed': bool(ok), **({} if ok else {'facts': [str(f)[:160] for f in facts]})})

    L = Lab(Path(root) / 'lab', {})
    ids = {t: L.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 4), ('丙', MEMBER, 5))}
    ids['丁'] = L.seed('丁', MEMBER, 6, sources=(L.source_b,))          # another source: never part of a channel-A scope
    ids['廢'] = L.seed('廢', MEMBER, 7, status='cancelled')

    def turn(actor, *, sources=None, auth=None, dm=False):
        binder = TaskBinder(L.store, owner_checker=L.owner_check, surface=('dm', '500') if dm else ('channel', CHANNEL),
                            explicit_sources=(L.source,) if dm else None)
        ctx = binder(L.context(actor, sources=sources, auth=auth, dm=dm, event='message:' + L.post(actor, '請處理')), {})
        return binder, replace(ctx, task_binder=binder)

    def tables():
        return L.world.rows('SELECT * FROM tasks ORDER BY id'), L.world.counts()

    # the catalog: owner and local due only for authorized rows, scope and role bound
    binder, ctx = turn(LEADER)
    state = await _task_state(ctx, ())
    items = {i['title']: i for i in _items(state)}
    clock = clock_for(L.store, ctx.execution)
    check('leader_catalog_has_owner_and_local_due_for_scoped_team_tasks',
          set(items) == {'甲', '乙', '丙', '廢'} and items['甲']['owner'] == f'<@{MEMBER}>' and items['乙']['owner'] == f'<@{OTHER}>'
          and items['甲']['due'] == clock.format(L.row('SELECT due_at FROM tasks WHERE id=?', ids['甲'])['due_at'])
          and items['廢']['status'] == 'cancelled' and all(set(i) <= {'ref', 'title', 'status', 'owner', 'due'} for i in items.values())
          and state['task_candidates']['complete'] is True, sorted(items))
    mbinder, mctx = turn(MEMBER)
    mstate = await _task_state(mctx, ())
    check('member_catalog_is_only_their_own_tasks', {i['title'] for i in _items(mstate)} == {'甲', '丙', '廢'}
          and {i['owner'] for i in _items(mstate)} == {f'<@{MEMBER}>'})

    # reference: the verified receipt, facts only, no write
    handler = binder.reference_handler(ctx)
    before = tables()
    text = await handler(items['甲']['ref'])
    closed = await handler(items['廢']['ref'])
    check('reference_returns_verified_factual_receipt_and_writes_nothing',
          handler is not None and '甲' in text and f'<@{MEMBER}>' in text and items['甲']['due'] in text and items['甲']['ref'] not in text
          and '已取消' in closed and '沒有重新開啟' in closed and tables() == before)

    # forged / mutated / foreign actor / out-of-scope source / unknown: nothing is revealed
    flipped = items['乙']['ref'][:-1] + ('0' if items['乙']['ref'][-1] != '0' else '1')
    other_binder, other_ctx = turn(LEADER, sources=(L.source_b,))
    other_state = await _task_state(other_ctx, ())
    b_ref = next((i['ref'] for i in _items(other_state) if i['title'] == '丁'), None)
    member_handler = mbinder.reference_handler(mctx)
    probes = [await handler(ref) for ref in (FORGED, flipped, 'zz', b_ref or FORGED)]
    probes.append(await member_handler(items['乙']['ref']))             # the leader's ref of a task the member does not own
    check('forged_mutated_foreign_actor_and_out_of_scope_refs_reveal_nothing', b_ref is not None and all(p is None for p in probes), probes)

    # stale version is a conflict, never a guess; revoked or unverified permission stops it
    edited = L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version']
    L.store.update_task(L.team, ids['乙'], LEADER, edited, {'description': 'changed after the ref was shown'}, event_key='p52-1', reason='edit')
    try:
        await handler(items['乙']['ref'])
        stale = None
    except StorageError as exc:
        stale = exc.error_code
    auth = Auth()
    abinder, actx = turn(LEADER, auth=auth)
    astate = await _task_state(actx, ())
    ref = next(i['ref'] for i in _items(astate) if i['title'] == '丙')
    ahandler = abinder.reference_handler(actx)
    auth.deny = {L.source}
    try:
        await ahandler(ref)
        denied = None
    except StorageError as exc:
        denied = exc.error_code
    auth.deny, auth.unknown = set(), {L.source}
    try:
        await ahandler(ref)
        unknown = None
    except StorageError as exc:
        unknown = exc.error_code
    check('stale_version_conflicts_and_revoked_or_unverified_permission_stops_it',
          stale == 'VERSION_CONFLICT' and denied in ('ACCESS_DENIED_USER', 'PERMISSION_UNVERIFIED')
          and unknown == 'PERMISSION_UNVERIFIED', stale, denied, unknown)

    # offered only to the scoped channel lane with task tools
    dbinder, dctx = turn(MEMBER, dm=True)
    check('reference_is_offered_only_to_the_scoped_channel_with_task_tools',
          handler is not None and dbinder.reference_handler(dctx) is None
          and TaskBinder(L.store).reference_handler(L.context(LEADER)) is None
          and binder.reference_handler(replace(ctx, mode='ptc')) is None)

    # list / update regression on the same refs
    lbinder, lctx = turn(LEADER)
    page = await L.call(lctx, 'list_tasks', listing(limit=5))
    listed_closed = next((i['ref'] for i in page.data.get('items', []) if i['title'] == '廢'), None)
    lhandler = lbinder.reference_handler(lctx)
    ubinder, uctx = turn(LEADER)
    ustate = await _task_state(uctx, ())
    cancelled = await L.call(uctx, 'update_task', upd('cancel', next(i['ref'] for i in _items(ustate) if i['title'] == '丙')))
    check('list_tasks_and_update_task_behave_as_before_and_listed_refs_reference',
          page.status == 'completed' and all(i.get('ref') for i in page.data['items']) and listed_closed is not None
          and '已取消' in (await lhandler(listed_closed) or '') and cancelled.status == 'completed'
          and L.row('SELECT status FROM tasks WHERE id=?', ids['丙'])['status'] == 'cancelled', page.status, cancelled.status)

    # the reusable catalog (P28-A) and truncation
    block, pins = task_catalog(L.store, ctx.execution)
    check('reusable_catalog_gives_the_same_bounded_block_and_backend_only_pins',
          {i['ref'] for i in block['items']} == set(pins) and block['complete'] is True and all('root' in p for p in pins.values())
          and 'root' not in json.dumps(block))
    for n in range(MAX_CANDIDATES + 1):
        L.seed(f'額外{n:02d}', OTHER, 20 + n)
    big, _ = task_catalog(L.store, ctx.execution)
    mine, _ = task_catalog(L.store, mctx.execution)
    check('catalog_truncation_is_signalled_for_visible_rows_only',
          len(big['items']) == MAX_CANDIDATES and big['complete'] is False and 'hint' in big
          and mine['complete'] is True and {i['title'] for i in mine['items']} == {'甲', '丙', '廢'} and len(mine['items']) == 3, big.get('complete'))
    return checks


# ------------------------------------------------------------------------------------------------ runner
SCENARIOS = (
    ('paraphrase_in_another_language_references_the_existing_task_without_duplicate', paraphrase_in_another_language_references_without_duplicate),
    ('chinese_paraphrase_references_and_new_work_is_still_created', chinese_paraphrase_references_and_negated_or_new_work_is_the_models_choice),
    ('same_normalized_title_is_blocked_unless_new_task_is_explicit', explicit_separate_task_and_normalized_duplicate_safety),
    ('same_text_with_a_different_scripted_tool_choice_is_reference_then_explicit_separate', same_text_different_tool_choice_is_the_models_call),
    ('already_cancelled_task_is_reported_never_recreated_or_reopened', cancelled_task_is_reported_never_recreated_or_reopened),
    ('uncertain_or_forged_ref_is_clarified_not_forced_and_changes_nothing', uncertain_or_unknown_ref_is_clarified_never_forced),
    ('revoked_permission_returns_no_task_facts', revoked_permission_returns_no_task_facts),
    ('update_task_cancel_still_works_with_the_catalog_refs', update_task_cancel_keeps_working_with_the_same_refs),
    ('catalog_is_bounded_at_25_and_says_it_is_incomplete', catalog_is_bounded_at_25_and_says_it_is_incomplete),
    ('ordinary_member_sees_and_references_only_their_own_tasks', ordinary_member_sees_and_references_only_their_own_tasks),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('backend_has_no_language_judgement_in_the_reference_path', backend_has_no_language_judgement_in_the_reference_path())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = Chat(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:                     # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    try:
        checks.extend(await lab_walkthrough(root))
    except Exception as exc:
        record('lab_walkthrough', (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'all_passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
