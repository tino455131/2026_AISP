"""P0-A offline check: a Reply bound to a proposal preview is bound independently of authorization, and fails closed.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_reply_binding

Real flows on a temporary SQLite DB (same rig as ``check_task_semantic``): the leader gives 小華 (``OTHER``) an ordinary task Y, a member
(A) proposes work X to 小華 (B), B replies to the ACKed proposal preview with just a date. B is neither proposer, requester nor leader:
the Reply is refused with the fixed text, the model is never called (even though the scripted model WOULD pick ``update_task`` on Y), and
Y / the proposal are byte-identical afterwards. The proposer's own Reply still reaches the model, but without any existing-task tool.
Stale previews fail closed, the leader's valid assignment of the replied proposal still works, and an unrelated Reply is untouched.
Only the edges are fakes (OpenAI stub, Discord REST, simulated outbox ACK); exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import task_focus as tf
from team_storage.store import identity
from team_storage.tool_operations import user_scope
from .check_task_foundation import MEMBER, OTHER
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_semantic import Rig, cand, why
from .proposal_tools import LIST_TOOL
from .task_nl_runtime import T
from .task_services import CHANGE_TOOL, REFERENCE_TOOL

TASK_Y = '影片拍攝就麻煩小華明早十點半前搞定'
PROPOSAL_X = '海報可以由小華在明天下午三點前做'
DATE_ONLY = '改成後天下午五點'
ASSIGN_X = '就這個，指派給小華，明天下午三點'
DATE_OK, MISMATCH, OTHER_WORK = '後天下午五點就好', '網站首頁改成後天下午五點', '傳單可以由小華在後天下午五點前做'
MID_STALE, MID_NEW = '後天下午五點好了', '傳單可以由小華後天下午五點前做'
HIDDEN = ('影片', '海報', '小華', '<@32>', '2026')            # nothing of Y, X or a date may appear in a refusal


def scope_of(r, actor):
    return user_scope(r.store, guild_id=GUILD, actor_id=actor, event_key='message:' + r.world.snowflake(),
                      source_ids=(identity(identity('guild', GUILD), 'channel', CHANNEL),))


def verdict(r, actor, reply):
    return tf.reply_binding(r.store, scope_of(r, actor), channel_id=CHANNEL, reply_to_message_id=reply)['state']


def would_pick_y(r):
    """The scripted MODEL: for the date-only Reply it calls ``update_task`` on a task ref (what a careless model would do).
    ``r.hooks[question]`` runs once, while the model "is thinking" about that question (e.g. the proposal changes under it)."""
    real = r.create
    r.hooks = {}

    async def create(**kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        if not any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            user = items[0]['content']
            data = json.loads(user) if str(user).startswith('{') else {'question': user}
            hook = r.hooks.pop(data.get('question'), None)
            if hook is not None:
                await hook()
            if data.get('question') == DATE_ONLY:
                r.calls.append(DATE_ONLY)
                r.names = [t.get('name') for t in kw.get('tools', [])]
                args = {'action': 'change_deadline', 'task_ref': 'c1', 'new_owner_mention': None, 'due_at': '2026-12-12T09:00:00+08:00'}
                call = SimpleNamespace(type='function_call', name='update_task', arguments=json.dumps(args), call_id='call-y', caller=None,
                                       model_dump=lambda **k: {'type': 'function_call', 'name': 'update_task', 'call_id': 'x', 'arguments': '{}'})
                return SimpleNamespace(status='completed', output=[call], output_text='')
        return await real(**kw)
    r.create = create


async def seed(r):
    """Y (an ordinary active task of 小華), a normal bot answer, and proposal X (A -> B) with its ACKed preview."""
    r.script[TASK_Y] = cand('assign', '影片拍攝', '小華', '明早十點半前', hint='2026-12-10 10:30')
    y = await r.say(TASK_Y)
    await r.say('✅', reply_to=y.provider, bare=True)
    plain = await r.say('目前有哪些事情要做')
    base_names = list(r.names)
    r.script[PROPOSAL_X] = cand('propose', '海報', '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    x = await r.say(PROPOSAL_X, author=MEMBER)
    would_pick_y(r)
    return SimpleNamespace(x=x, plain=plain, base_names=base_names)


def proposals(r):
    return r.w.rows('SELECT id, version, state, proposed_owner_user_id, proposed_due_at, missing_fields FROM task_proposals ORDER BY id')


async def binding_is_structural_and_independent_of_role(r):
    s = await seed(r)
    got = {name: verdict(r, who, s.x.provider) for name, who in (('proposer', MEMBER), ('proposed_owner', OTHER), ('leader', LEADER))}
    unrelated = [verdict(r, OTHER, s.plain.provider), verdict(r, OTHER, 'not-a-snowflake'), verdict(r, OTHER, ''), verdict(r, OTHER, r.world.snowflake())]
    ok = (s.x.provider and s.plain.provider and got == {'proposer': 'proposal', 'proposed_owner': 'not_allowed', 'leader': 'proposal'}
          and unrelated == ['none'] * 4)                       # a bot message that is not a proposal preview is never "bound"
    return why(ok, got, unrelated)


async def proposed_owner_reply_is_refused_without_model_tool_or_side_effect(r):
    s = await seed(r)
    tasks, props, calls = r.tasks(), proposals(r), len(r.calls)
    denied = await r.say(DATE_ONLY, author=OTHER, reply_to=s.x.provider)
    replay = await r.answer(denied.req)                        # a redelivery of the same event: same fixed text, still nothing
    ok = ('update_task' in s.base_names                        # (the tool exists for an ordinary request: the check is not vacuous)
          and denied.text == T['reply_denied'] == replay.get('text') and not any(h in denied.text for h in HIDDEN)
          and len(r.calls) == calls                            # the model was never called, so it could not pick Y
          and r.tasks() == tasks and proposals(r) == props and len(tasks) == 1)
    return why(ok, denied.text, s.base_names, len(r.calls) - calls, len(r.tasks()), proposals(r) == props)


async def an_authorized_replier_keeps_the_proposal_and_loses_every_existing_task_tool(r):
    s = await seed(r)
    tasks, calls = r.tasks(), len(r.calls)
    mine = await r.say(DATE_ONLY, author=MEMBER, reply_to=s.x.provider)      # the proposer: authorized, so the model runs ...
    names = list(r.names)
    gone = {'update_task', 'list_tasks', CHANGE_TOOL, REFERENCE_TOOL, LIST_TOOL}
    ok = (len(r.calls) == calls + 1 and not gone & set(names)                # ... but no existing-task tool is offered at all
          and r.tasks() == tasks)                                            # and its (scripted) pick of Y changed nothing
    return why(ok, names, len(r.calls) - calls, mine.text[:60], r.tasks() == tasks)


async def a_stale_preview_fails_closed_and_the_leaders_valid_assignment_still_works(r):
    s = await seed(r)
    r.script[ASSIGN_X] = cand('assign', None, '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    done = await r.say(ASSIGN_X, reply_to=s.x.provider)                      # the leader assigns the replied proposal: a valid workflow
    assigned = r.tasks()
    calls = len(r.calls)
    stale = {who: await r.say(DATE_ONLY, author=who, reply_to=s.x.provider) for who in (MEMBER, OTHER)}
    ok = (len(assigned) == 2 and done.result.get('ok') and len(r.calls) == calls
          and all(v.text == T['reply_stale'] and '已過期或已結案' in v.text and not any(h in v.text for h in HIDDEN) for v in stale.values())
          and r.tasks() == assigned and verdict(r, MEMBER, s.x.provider) == 'stale')
    return why(ok, len(assigned), done.text[:60], [v.text[:40] for v in stale.values()], len(r.calls) - calls)


async def an_unrelated_reply_and_a_cross_scope_preview_are_not_touched_or_leaked(r):
    s = await seed(r)
    calls = len(r.calls)
    thanks = await r.say('謝謝', author=OTHER, reply_to=s.plain.provider)    # a Reply to an ordinary bot answer: handled as before
    elsewhere = tf.reply_binding(r.store, scope_of(r, MEMBER), channel_id='999', reply_to_message_id=s.x.provider)['state']
    ok = (len(r.calls) == calls + 1 and thanks.text not in (T['reply_denied'], T['reply_blocked'], T['reply_stale'])
          and elsewhere == 'restricted')
    return why(ok, len(r.calls) - calls, thanks.text[:40], elsewhere)


async def the_proposers_date_update_works_and_mismatch_or_unrelated_create_fail_closed(r):
    s = await seed(r)
    r.script[MISMATCH] = cand('propose', '網站首頁', None, '後天下午五點', stance='suggestion', conf='uncertain', hint='2026-12-12 17:00',
                              followup='answer')
    r.script[OTHER_WORK] = cand('propose', '傳單', '小華', '後天下午五點', stance='suggestion', conf='uncertain', hint='2026-12-12 17:00')
    r.script[DATE_OK] = cand('propose', None, None, '後天下午五點', stance='suggestion', conf='uncertain', hint='2026-12-12 17:00',
                             followup='answer')
    before, tasks = proposals(r), r.tasks()
    wrong = await r.say(MISMATCH, author=MEMBER, reply_to=s.x.provider)       # an explicit title naming ANOTHER work
    other = await r.say(OTHER_WORK, author=MEMBER, reply_to=s.x.provider)     # a member's unrelated new proposal
    untouched = proposals(r) == before and r.tasks() == tasks
    good = await r.say(DATE_OK, author=MEMBER, reply_to=s.x.provider)         # the bare date: the one valid follow-up
    after = proposals(r)
    ok = (wrong.text == T['mismatch'] and other.text == T['reply_scope'] and untouched and len(before) == 1
          and len(after) == 1 and after[0]['id'] == before[0]['id'] and after[0]['version'] == before[0]['version'] + 1
          and after[0]['proposed_due_at'] != before[0]['proposed_due_at']
          and after[0]['proposed_owner_user_id'] == before[0]['proposed_owner_user_id'] and r.tasks() == tasks and good.provider)
    return why(ok, wrong.text[:40], other.text[:40], untouched, before, after, good.text[:60])


async def a_proposal_that_goes_stale_while_the_model_runs_never_becomes_an_unrelated_create(r):
    s = await seed(r)
    r.script[ASSIGN_X] = cand('assign', None, '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    r.script[MID_STALE] = cand('propose', None, None, '後天下午五點', stance='suggestion', conf='uncertain', hint='2026-12-12 17:00',
                               followup='answer')
    r.script[MID_NEW] = cand('propose', '傳單', '小華', '後天下午五點', stance='suggestion', conf='uncertain', hint='2026-12-12 17:00')

    async def leader_assigns():
        await r.say(ASSIGN_X, reply_to=s.x.provider)          # while A's model call is in flight, the leader turns X into a task
    r.hooks[MID_STALE] = leader_assigns
    late = await r.say(MID_STALE, author=MEMBER, reply_to=s.x.provider)
    assigned, props = r.tasks(), proposals(r)
    again = await r.say(MID_NEW, author=MEMBER, reply_to=s.x.provider)      # later Reply to the now-stale preview: refused at the ingress
    ok = (late.text == T['reply_stale'] and len(assigned) == 2 and len(props) == 1 and props[0]['state'] == 'assigned'
          and again.text == T['reply_stale'] and proposals(r) == props and r.tasks() == assigned)
    return why(ok, late.text[:40], len(assigned), [p['state'] for p in props], again.text[:40])


SCENARIOS = (
    ('binding_is_structural_and_independent_of_role', binding_is_structural_and_independent_of_role),
    ('proposed_owner_reply_refused_no_model_no_tool_no_side_effect', proposed_owner_reply_is_refused_without_model_tool_or_side_effect),
    ('authorized_replier_loses_every_existing_task_tool', an_authorized_replier_keeps_the_proposal_and_loses_every_existing_task_tool),
    ('stale_fails_closed_and_leader_assignment_still_works', a_stale_preview_fails_closed_and_the_leaders_valid_assignment_still_works),
    ('unrelated_reply_untouched_and_cross_scope_restricted', an_unrelated_reply_and_a_cross_scope_preview_are_not_touched_or_leaked),
    ('proposer_date_update_works_mismatch_and_member_create_fail_closed', the_proposers_date_update_works_and_mismatch_or_unrelated_create_fail_closed),
    ('stale_while_model_runs_never_becomes_unrelated_create', a_proposal_that_goes_stale_while_the_model_runs_never_becomes_an_unrelated_create),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = Rig(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:           # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
