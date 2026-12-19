"""P56 common pending-clarification integration checks (docs/pending-clarification.md).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_pending_clarification

Drives the REAL ``ask_channel`` request path on a temporary SQLite DB through ``check_task_semantic.Rig`` (only the edges are
stubs: scripted model frames, fake Discord roster/ACL, simulated ACK receipts). No network, no key. The model is scripted with
``single_action=true stance=directive confidence=clear``: ``create_task_proposal`` + ``clarify_new_or_update`` / ``clarify_missing``
OPENS a clarification, ``assign_task`` + ``choose_new`` (or ``choose_existing``) resolves it. The backend never reads wording, so every
scenario runs with three unrelated wordings (Chinese, English, arbitrary text); the outcome must be identical. A turn that ends in
a preview is finished with the actual exact ✅ Reply (immediate creation is accepted too where the doc allows it).
The descriptor unit test registers another example adapter to prove ``team_storage.pending_clarification`` is reusable.
Exit code 0 only if every named check passes.
"""
import asyncio
import itertools
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import pending_clarification as pc
from team_storage.access_policy import SourceAccessResult
from . import ask_channel, task_nl_runtime as nl
from .check_task_foundation import BOT, MEMBER
from .check_task_resolution_runtime import GUILD, LEADER
from .check_task_semantic import Rig, cand, why

T = nl.T
DUE = '2026-12-10T07:00:00.000Z'               # 2026-12-10 15:00 Asia/Taipei (store clock: 12/09 19:00)
HINT = '2026-12-10 15:00'
LATER, LATER_DUE = '2026-12-11 09:00', '2026-12-11T01:00:00.000Z'
RECEIPT = '已建立正式任務'
QUESTION = '這可能是一項新的任務'
SERIAL = itertools.count(1)


def variant(name, pre, glue, title, owner, due, new_title, choose, unrelated):
    return SimpleNamespace(name=name, pre=pre, glue=glue, title=title, owner=owner, due=due, hint=HINT, new_title=new_title,
                           choose=choose, unrelated=unrelated)


VARIANTS = (
    variant('zh', '', '，', '海報', '小華', '明天下午三點', '海報二版', '另外新增一個', '今天學校餐廳有什麼菜色'),
    variant('en', 'hmm ', ' / ', 'poster', '<@32>', 'tmrw 3pm', 'poster v2', 'yes a fresh one', 'what is the capital of france'),
    variant('arbitrary', '%%% ', ' ~~ ', 'Qv9', '<@32>', 'kk12', 'Zx77', '¿¿ 🙂 ??', '¤¤ 0xDEAD ¶'),
)


def body(v, *parts):
    return v.pre + v.glue.join(parts)


def uniq(text):
    return f'{text} ·{next(SERIAL)}'


# ------------------------------------------------------------------------------------------------ scripted turns
async def open_q(r, v, kind='clarify_new_or_update', *, owner=True, due=True, author=LEADER):
    """The model asks: create_task_proposal + clarify_*, title (and optionally owner / deadline) grounded in the message."""
    parts = [v.title] + ([v.owner] if owner else []) + ([v.due] if due else [])
    text = uniq(body(v, *parts))
    r.script[text] = cand('propose', v.title, v.owner if owner else None, v.due if due else None, hint=v.hint if due else None,
                          single=True, followup=kind)
    return await r.say(text, author=author)


async def choose(r, v, q, *, reply=True, title=None, owner=False, due=False, existing=False, author=LEADER, relates='f1',
                 raw=None, question=None):
    """The model answers: assign_task + choose_new (bare, or with a new title / owner / deadline), or choose_existing."""
    parts = [v.choose] + ([title] if title else []) + ([v.owner] if owner else []) + ([v.due] if due else [])
    text = uniq(body(v, *parts))
    if existing:
        payload = cand('propose', None, None, None, single=True, relates=relates, followup='choose_existing')
    else:
        payload = cand('assign', title, v.owner if owner else None, v.due if due else None, hint=v.hint if due else None,
                       single=True, relates=relates, followup='choose_new')
    r.script[question or text] = payload
    return await r.say(text, author=author, reply_to=q.provider if reply else None, raw=raw, question=question)


async def settle(r, a):
    """Accept an immediate creation; else the turn must be a real preview and the exact ✅ Reply to it confirms."""
    if r.tasks():
        return a
    if a.provider and '✅' in a.text and '確認請回覆這則訊息並只傳' in a.text:
        return await r.say('✅', reply_to=a.provider, bare=True)
    return a


async def seed_task(r, v):
    text = uniq(body(v, v.title, v.owner, v.due))
    r.script[text] = cand('assign', v.title, v.owner, v.due, single=True, hint=v.hint)
    await r.say(text)
    return dict(r.tasks()[0]) if r.tasks() else None


def made(r, v, title=None, n=1, due=DUE, seed=None):
    """``n`` tasks; the one that is not ``seed`` (by id, never by row order) has the expected title / owner / deadline."""
    t = r.tasks()
    new = [x for x in t if seed is None or x['id'] != seed['id']]
    return (len(t) == n and len(new) == 1 and new[0]['title'] == (title or v.title) and new[0]['owner_user_id'] == '32'
            and new[0]['due_at'] == due)


def flow_rows(r):
    """Order-independent (frozen clock ties): {immutable id: (digest, sealed result)}."""
    return {x['id']: (x['request_digest'], x['result_json']) for x in r.w.rows(
        "SELECT id,request_digest,result_json FROM operation_requests WHERE tool_name='task_nl_flow_v1'")}


def shown_clarify(r):
    return [p for p in (r.contexts[-1] or {}).get('pending_flows', []) if p.get('clarify')]


async def choose_preview(r, v):
    """open -> choose_new with a NEW title and no Reply: never immediate, always a preview + ✅."""
    q = await open_q(r, v)
    c = await choose(r, v, q, reply=False, title=v.new_title)
    return q, c


# ------------------------------------------------------------------------------------------------ scenarios
async def open_writes_nothing_and_shows_the_fixed_question(r, v):
    q = await open_q(r, v)
    ask = await r.say(v.unrelated)                                    # the model sees the sealed clarification next turn
    item = (shown_clarify(r) or [{}])[0]
    return why(not r.tasks() and r.flows() == 1 and r.task_calls == ['create_task_proposal'] and QUESTION in q.text
               and '✅' not in q.text and '還缺' not in q.text and q.provider
               and item.get('clarify') == {'kind': 'new_or_update', 'choice': None, 'choices': ['new', 'existing'], 'pending': True}
               and item.get('owner') and item.get('deadline') and item.get('missing') == [] and item.get('awaiting_confirmation') is False
               and ask.text == 'ok', q.text, item)


async def bare_choose_new_inherits_everything_and_creates_directly(r, v):
    q = await open_q(r, v)
    c = await choose(r, v, q)
    again = await r.answer(c.req)                                      # redelivery of the choosing event
    return why(made(r, v) and RECEIPT in c.text and r.task_calls == ['create_task_proposal', 'assign_task']
               and len(r.tasks()) == 1 and RECEIPT in again.get('text', ''), q.text, c.text, r.tasks())


async def retitle_keeps_owner_and_deadline_and_the_root_is_untouched(r, v):
    q = await open_q(r, v)
    root = flow_rows(r)
    c = await settle(r, await choose(r, v, q, title=v.new_title))
    after = flow_rows(r)
    return why(len(root) == 1 and made(r, v, title=v.new_title) and all(after.get(k) == x for k, x in root.items())
               and len(after) > len(root), c.text, r.tasks())


def independent_copy(r, v, seed, n=2):
    """Exactly ``n`` tasks: the old one byte-identical, ONE new same-title task with the inherited owner / deadline."""
    rows = r.tasks()
    new = [t for t in rows if t['id'] != seed['id']]
    return (len(rows) == n and rows.count(seed) == 1 and len(new) == 1 and new[0]['title'] == v.title
            and new[0]['owner_user_id'] == '32' and new[0]['due_at'] == DUE)


async def exact_same_title_restated_by_the_user_is_an_independent_task(r, v):
    seed = await seed_task(r, v)
    q = await open_q(r, v)
    c = await settle(r, await choose(r, v, q, title=v.title))           # an explicit choose_new authorizes the same-title task
    return why(seed is not None and independent_copy(r, v, seed), c.text, r.tasks())


async def bare_choose_new_beside_a_same_title_task_is_one_independent_task(r, v):
    seed = await seed_task(r, v)
    q = await open_q(r, v)                                              # same title as the open task: the question is allowed
    c = await choose(r, v, q)
    again = await r.answer(c.req)                                       # redelivery: exactly one NEW task, never two
    return why(seed is not None and independent_copy(r, v, seed) and RECEIPT in c.text and RECEIPT in again.get('text', ''),
               c.text, again.get('text'), r.tasks())


async def a_new_title_beside_an_existing_task_leaves_it_untouched(r, v):
    seed = await seed_task(r, v)
    q = await open_q(r, v)
    c = await settle(r, await choose(r, v, q, title=v.new_title))
    rows = r.tasks()
    return why(seed is not None and len(rows) == 2 and rows.count(seed) == 1 and made(r, v, title=v.new_title, n=2, seed=seed), c.text, rows)


async def title_only_three_turns(r, v):
    q = await open_q(r, v, owner=False, due=False)
    c = await choose(r, v, q)                                           # owner and deadline are still missing: asked, nothing written
    asked = not r.tasks() and '還缺：主責、期限' in c.text and bool(c.provider)
    text = uniq(body(v, v.owner, v.due))
    r.script[text] = cand('clarify', None, v.owner, v.due, hint=v.hint, relates='f1', followup='answer', single=True)
    a = await r.say(text, reply_to=c.provider)                          # clear + single + directive timely Reply: created directly
    return why(asked and made(r, v) and len(r.tasks()) == 1 and RECEIPT in a.text, q.text, c.text, a.text, r.tasks())


async def owner_and_deadline_in_the_choice_message_create_directly(r, v):
    q = await open_q(r, v, owner=False, due=False)
    c = await choose(r, v, q, owner=True, due=True)                     # a timely verified Reply completes the missing fields
    return why(made(r, v) and len(r.tasks()) == 1 and RECEIPT in c.text, c.text, r.tasks())


async def missing_fields_clarification_keeps_known_values_over_three_turns(r, v):
    q = await open_q(r, v, 'clarify_missing', due=False)
    early = await r.say('✅', reply_to=q.provider, bare=True)           # nothing complete yet
    asked = not r.tasks() and '還缺：期限' in q.text and early.text == T['sem_not_ready']
    text = uniq(body(v, v.due))
    r.script[text] = cand('clarify', None, None, v.due, hint=v.hint, relates='f1', followup='answer', single=True)
    a = await r.say(text, reply_to=q.provider)
    return why(asked and made(r, v) and len(r.tasks()) == 1 and RECEIPT in a.text, q.text, early.text, a.text, r.tasks())


async def title_only_missing_fields_and_both_fields_in_one_reply(r, v):
    q = await open_q(r, v, 'clarify_missing', owner=False, due=False)
    asked = not r.tasks() and '還缺：主責、期限' in q.text
    text = uniq(body(v, v.owner, v.due))
    r.script[text] = cand('clarify', None, v.owner, v.due, hint=v.hint, relates='f1', followup='answer', single=True)
    a = await r.say(text, reply_to=q.provider)
    return why(asked and made(r, v) and len(r.tasks()) == 1 and RECEIPT in a.text, q.text, a.text, r.tasks())


async def an_edited_choice_message_without_a_title_refuses_the_next_answer(r, v):
    q = await open_q(r, v, owner=False, due=False)
    c = await choose(r, v, q)                                           # no new title: the choice message itself is the evidence
    asked = not r.tasks() and '還缺' in c.text and bool(c.provider)
    r.edit(c.mid, f'<@{BOT}> 這句被改過了')
    text = uniq(body(v, v.owner, v.due))
    r.script[text] = cand('clarify', None, v.owner, v.due, hint=v.hint, relates='f1', followup='answer', single=True)
    a = await r.say(text, reply_to=c.provider)
    ok = await r.say('✅', reply_to=c.provider, bare=True)
    return why(asked and not r.tasks() and RECEIPT not in a.text + ok.text, c.text, a.text, ok.text)


async def edited_first_message_fails_closed(r, v):
    q = await open_q(r, v)
    r.edit(q.mid, f'<@{BOT}> 改過的內容')
    before = flow_rows(r)
    c = await choose(r, v, q)
    ok = await r.say('✅', reply_to=q.provider, bare=True)
    return why(not r.tasks() and flow_rows(r) == before and RECEIPT not in c.text + ok.text, c.text, ok.text)


async def edited_title_message_never_commits(r, v):
    q, c = await choose_preview(r, v)
    preview = not r.tasks() and '確認請回覆這則訊息並只傳' in c.text and bool(c.provider)
    r.edit(c.mid, f'<@{BOT}> 這句被改過了')
    ok = await r.say('✅', reply_to=c.provider, bare=True)
    return why(preview and not r.tasks() and RECEIPT not in ok.text, c.text, ok.text)


async def edited_root_after_the_choice_never_commits(r, v):
    q, c = await choose_preview(r, v)
    r.edit(q.mid, f'<@{BOT}> 這句被改過了')
    ok = await r.say('✅', reply_to=c.provider, bare=True)
    return why(not r.tasks() and RECEIPT not in ok.text, c.text, ok.text)


async def message_edited_after_routing_never_chooses(r, v):
    q = await open_q(r, v)
    before = flow_rows(r)
    judged = uniq(body(v, v.choose))
    c = await choose(r, v, q, raw=f'<@{BOT}> 另一句話', question=judged)   # judged text != stored text
    return why(c.text == T['sem_changed'] and not r.tasks() and flow_rows(r) == before, c.text)


async def an_epoch_change_kills_the_clarification_even_a_b_a(r, v):
    q = await open_q(r, v)
    r.store.configure_team(GUILD, MEMBER)                               # A -> B -> A: still another leadership epoch
    r.store.configure_team(GUILD, LEADER)
    before = flow_rows(r)
    c = await choose(r, v, q)
    ok = await r.say('✅', reply_to=q.provider, bare=True)
    await r.say(v.unrelated)
    dead = not r.tasks() and flow_rows(r) == before and RECEIPT not in c.text + ok.text and not shown_clarify(r)
    q2 = await open_q(r, v)                                             # a clarification of the CURRENT epoch works
    c2 = await settle(r, await choose(r, v, q2))
    return why(dead and made(r, v) and len(r.tasks()) == 1, c.text, ok.text, c2.text, r.tasks())


async def untrusted_or_unshown_references_change_nothing(r, v):
    q = await open_q(r, v)
    before = flow_rows(r)
    out = {}
    for label, kwargs in (('unshown', dict(relates='f9')), ('invented', dict(relates='zzz')), ('empty', dict(relates='')),
                          ('existing-unshown', dict(relates='f9', existing=True))):
        out[label] = (await choose(r, v, q, **kwargs)).text
    opener = uniq(body(v, v.title, v.owner))                           # an OPENING call that names a ref is inconsistent as well
    r.script[opener] = cand('propose', v.title, v.owner, None, single=True, relates='f1', followup='clarify_new_or_update')
    out['open-with-ref'] = (await r.say(opener)).text
    await r.say(v.unrelated)
    return why(all(t == T['sem_pick'] for t in out.values()) and not r.tasks() and flow_rows(r) == before
               and [p['clarify']['pending'] for p in shown_clarify(r)] == [True], out)


async def choose_existing_closes_only_the_clarification(r, v):
    seed = await seed_task(r, v)
    q = await open_q(r, v)
    c = await choose(r, v, q, existing=True)
    ok = await r.say('✅', reply_to=q.provider, bare=True)
    late = await choose(r, v, q)                                        # a closed clarification cannot be answered again
    await r.say(v.unrelated)
    return why(seed is not None and c.text == T['clarify_existing'] and r.tasks() == [seed] and RECEIPT not in ok.text + late.text
               and not (r.contexts[-1] or {}).get('pending_flows'), c.text, ok.text, late.text, r.tasks())


async def cancel_withdraws_the_clarification(r, v):
    q = await open_q(r, v)
    text = uniq(body(v, v.choose))
    r.script[text] = cand('cancel', None, None, None, relates='f1', followup='cancel', single=True)
    b = await r.say(text, reply_to=q.provider)
    late = await choose(r, v, q)
    return why(b.text == T['cancelled'] and not r.tasks() and RECEIPT not in late.text, b.text, late.text)


async def pause_blocks_and_resume_continues(r, v):
    q = await open_q(r, v)
    pause = uniq(body(v, v.unrelated))
    r.script[pause] = cand('other', None, None, None, followup='pause', single=True)
    p = await r.say(pause)
    during = await choose(r, v, q, reply=False)
    blocked = p.text == T['pause_set'] and not r.tasks() and RECEIPT not in during.text
    resume = uniq(body(v, v.unrelated))
    r.script[resume] = cand('other', None, None, None, followup='resume', single=True)
    back = await r.say(resume)
    c = await settle(r, await choose(r, v, SimpleNamespace(provider=back.provider or q.provider)))
    return why(blocked and made(r, v) and len(r.tasks()) == 1, p.text, during.text, back.text, c.text, r.tasks())


async def verified_fields_never_resolve_an_unanswered_choice(r, v):
    q = await open_q(r, v, owner=False, due=False)
    calls, before = len(r.calls), flow_rows(r)
    ok = await r.say('✅', reply_to=q.provider, bare=True)
    free = len(r.calls) == calls and flow_rows(r) == before             # ✅ alone: refused, no model call, nothing written
    text = uniq(body(v, v.owner, v.due))
    r.script[text] = cand('clarify', None, v.owner, v.due, hint=v.hint, relates='f1', followup='answer', single=True)
    a = await r.say(text, reply_to=q.provider)                          # fields are accepted, the CHOICE is not resolved
    kept = (not r.tasks() and len(flow_rows(r)) == len(before) + 1 and QUESTION in a.text and '<@32>' in a.text
            and '2026/12/10 15:00' in a.text and bool(a.provider) and RECEIPT not in a.text)
    await r.say(v.unrelated)
    item = (shown_clarify(r) or [{}])[0]
    still = item.get('clarify', {}).get('pending') is True and item.get('owner') and item.get('deadline')
    after = await r.say('✅', reply_to=a.provider, bare=True)
    c = await settle(r, await choose(r, v, SimpleNamespace(provider=a.provider)))   # only the choice completes it
    return why(ok.text == T['sem_clarify_pending'] and free and kept and still and after.text == T['sem_clarify_pending']
               and made(r, v) and len(r.tasks()) == 1, ok.text, a.text, after.text, c.text, r.tasks())


async def an_unrelated_question_leaves_the_clarification_pending(r, v):
    q = await open_q(r, v)
    a = await r.say(v.unrelated)
    still = [p['clarify']['pending'] for p in shown_clarify(r)] == [True]
    c = await settle(r, await choose(r, v, q))
    return why(a.text == 'ok' and still and made(r, v) and len(r.tasks()) == 1, a.text, c.text, r.tasks())


async def only_the_leader_opens_or_answers(r, v):
    member = await open_q(r, v, author=MEMBER)                          # a member's call: no flow, no proposal, no task
    quiet = (r.flows() == 0 and not r.tasks() and r.w.rows('SELECT COUNT(*) AS n FROM task_proposals')[0]['n'] == 0)
    q = await open_q(r, v)
    before = flow_rows(r)
    other = await choose(r, v, q, author=MEMBER)                        # nor can a member choose for the leader
    still = not r.tasks() and flow_rows(r) == before
    c = await settle(r, await choose(r, v, q))
    return why(quiet and still and made(r, v) and len(r.tasks()) == 1, member.text, other.text, c.text, r.tasks())


async def a_denied_live_acl_changes_nothing_until_allowed(r, v):
    q = await open_q(r, v)
    before = flow_rows(r)

    async def deny(db, guild, member, bounded, requested, *, permission_client=None):
        return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
    with mock.patch.object(ask_channel, 'check_source_set', deny):
        blocked = await choose(r, v, q)
    held = not r.tasks() and flow_rows(r) == before and RECEIPT not in blocked.text
    c = await settle(r, await choose(r, v, q))
    return why(held and made(r, v), blocked.text, c.text, r.tasks())


SCENARIOS = (
    ('open_writes_nothing_shows_fixed_question_and_sealed_context', open_writes_nothing_and_shows_the_fixed_question),
    ('bare_choose_new_inherits_title_owner_deadline_and_creates_once', bare_choose_new_inherits_everything_and_creates_directly),
    ('choose_new_with_new_title_keeps_owner_deadline_and_root_unchanged', retitle_keeps_owner_and_deadline_and_the_root_is_untouched),
    ('explicit_choose_new_with_the_exact_same_title_is_one_independent_task', exact_same_title_restated_by_the_user_is_an_independent_task),
    ('bare_choose_new_beside_same_title_task_is_one_new_task_old_untouched_redelivery_once', bare_choose_new_beside_a_same_title_task_is_one_independent_task),
    ('new_title_beside_an_existing_task_creates_one_and_leaves_old_untouched', a_new_title_beside_an_existing_task_leaves_it_untouched),
    ('title_only_open_choose_answer_both_fields_creates_directly', title_only_three_turns),
    ('owner_and_deadline_with_the_choice_create_directly', owner_and_deadline_in_the_choice_message_create_directly),
    ('clarify_missing_keeps_known_owner_and_single_answer_creates_directly', missing_fields_clarification_keeps_known_values_over_three_turns),
    ('clarify_missing_title_only_both_fields_in_one_reply', title_only_missing_fields_and_both_fields_in_one_reply),
    ('edited_choice_message_without_title_refuses_next_answer', an_edited_choice_message_without_a_title_refuses_the_next_answer),
    ('edited_first_message_fails_closed', edited_first_message_fails_closed),
    ('edited_title_message_never_commits', edited_title_message_never_commits),
    ('edited_root_after_choice_never_commits', edited_root_after_the_choice_never_commits),
    ('message_edited_after_routing_never_chooses', message_edited_after_routing_never_chooses),
    ('epoch_change_incl_a_b_a_kills_old_clarification_new_one_works', an_epoch_change_kills_the_clarification_even_a_b_a),
    ('unshown_invented_or_inconsistent_refs_change_nothing', untrusted_or_unshown_references_change_nothing),
    ('choose_existing_closes_only_the_clarification', choose_existing_closes_only_the_clarification),
    ('cancel_withdraws_the_clarification', cancel_withdraws_the_clarification),
    ('pause_blocks_and_resume_continues', pause_blocks_and_resume_continues),
    ('verified_fields_keep_the_choice_pending_and_check_mark_alone_is_refused', verified_fields_never_resolve_an_unanswered_choice),
    ('unrelated_question_leaves_clarification_pending', an_unrelated_question_leaves_the_clarification_pending),
    ('only_the_leader_opens_or_chooses', only_the_leader_opens_or_answers),
    ('denied_live_acl_changes_nothing_until_allowed', a_denied_live_acl_changes_nothing_until_allowed),
)


WIDE = {open_writes_nothing_and_shows_the_fixed_question, bare_choose_new_inherits_everything_and_creates_directly,
        retitle_keeps_owner_and_deadline_and_the_root_is_untouched, title_only_three_turns}


# ------------------------------------------------------------------------------------------------ descriptor unit test
def reusable_descriptor_with_another_example_adapter():
    """Pure unit test of ``team_storage.pending_clarification``: the shipped ``task`` adapter AND an example adapter registered here."""
    name, bad = 'example_approval', []

    def expect(label, ok):
        if not ok:
            bad.append(label)

    def refuses(fn, *a):
        try:
            fn(*a)
        except ValueError:
            return True
        return False
    pc._ADAPTERS.pop(name, None)
    try:
        pc.register(name, {'approve': {'yes': pc.CONTINUE, 'no': pc.CLOSE}, 'inform': {}})
        d = pc.new(name, 'approve', 7)
        expect('shape', d == {'v': 1, 'adapter': name, 'kind': 'approve', 'epoch': 7, 'choice': None})
        expect('unanswered', pc.valid(d) and pc.pending(d) and pc.choices(d) == ('yes', 'no') and pc.blocks_write(d) and pc.effect(d) is None)
        yes, no = pc.choose(d, 'yes'), pc.choose(d, 'no')
        expect('pure', d['choice'] is None and yes['choice'] == 'yes' and no['choice'] == 'no')
        expect('continue', pc.effect(yes) == pc.CONTINUE and not pc.pending(yes) and not pc.blocks_write(yes))
        expect('close', pc.effect(no) == pc.CLOSE and pc.blocks_write(no))
        expect('one_answer', refuses(pc.choose, yes, 'no') and refuses(pc.choose, no, 'yes') and refuses(pc.choose, d, 'maybe')
               and refuses(pc.choose, d, 'new'))                         # repeated / unknown / another adapter's choice
        plain = pc.new(name, 'inform', 1)
        expect('plain_kind', pc.valid(plain) and not pc.pending(plain) and pc.choices(plain) == () and not pc.blocks_write(plain)
               and refuses(pc.choose, plain, 'yes'))
        expect('epoch', not pc.stale(d, 7) and pc.stale(d, 8) and pc.stale(d, 6) and pc.stale(yes, 9) and pc.stale(None, 1))
        expect('public', pc.public(d) == {'kind': 'approve', 'choice': None, 'choices': ['yes', 'no'], 'pending': True})
        expect('rejects_bad_new', refuses(pc.new, name, 'unknown', 1) and refuses(pc.new, 'nope', 'approve', 1)
               and refuses(pc.new, name, 'approve', 0) and refuses(pc.new, name, 'approve', True))
        expect('rejects_bad_shape', not any(pc.valid(x) for x in ({**d, 'extra': 1}, {**d, 'v': 2}, {**d, 'choice': 'zzz'},
                                                                   {**d, 'epoch': True}, {**d, 'adapter': 'nope'}, None, {}))
               and pc.blocks_write(None) and pc.blocks_write({**d, 'choice': 'zzz'}) and pc.choices(None) == ())
        expect('register_is_strict', refuses(pc.register, name, {'k': {}}) and refuses(pc.register, 'bad name', {'k': {}})
               and refuses(pc.register, 'example_other', {'bad kind': {}}) and refuses(pc.register, 'example_other', {'k': {'x': 'maybe'}})
               and 'example_other' not in pc._ADAPTERS)
        task = pc.new('task', 'new_or_update', 3)                          # the shipped adapter is untouched by the example
        expect('task_adapter', pc.choose(task, 'new')['choice'] == 'new' and pc.effect(pc.choose(task, 'existing')) == pc.CLOSE
               and pc.blocks_write(pc.choose(task, 'existing')) and refuses(pc.choose, task, 'yes')
               and not pc.pending(pc.new('task', 'missing_fields', 3)) and 'epoch' not in pc.public(task))
    finally:
        pc._ADAPTERS.pop(name, None)
    return why(not bad, bad)


# ------------------------------------------------------------------------------------------------ runner
async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('descriptor_is_reusable_with_another_example_adapter', reusable_descriptor_with_another_example_adapter())
    for index, (name, scenario) in enumerate(SCENARIOS):
        # the core scenarios run with every wording; the rest rotate one wording each (backend is wording-blind, keeps it fast)
        for v in (VARIANTS if scenario in WIDE else (VARIANTS[index % len(VARIANTS)],)):
            label = f'{name}[{v.name}]'
            try:
                rig = Rig(Path(root) / f'w{index}_{v.name}')
                with rig.patches():
                    record(label, await scenario(rig, v))
            except Exception as exc:           # type + short message only: offline fixtures, no secrets
                record(label, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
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
