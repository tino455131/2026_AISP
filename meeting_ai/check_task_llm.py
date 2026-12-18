"""P50 regression: the model owns ALL natural language of the task flow; the backend verifies structure only.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_llm

Same offline rig as ``check_task_semantic`` (the REAL ``ask_channel._answer_request`` path with a scripted routing model,
fake Discord roster/ACL, simulated ACK; no network, no key). Every scenario here would fail if a phrase regex, word list,
sentence template, punctuation check, ambiguity check or Chinese date parser decided anything on the live path:

* any language / word order is created straight from the model's frame (immediate leader assignment, exact receipt);
* the old labelled grammar (``指派：…；主責：…；期限：…``) is NOT a shortcut: when the model says "not a task" nothing happens;
* the deadline is only ``deadline_local`` (``YYYY-MM-DD HH:MM``): wording is never parsed, malformed / date-only / past
  values are asked, a bare "3點" the model left null is asked;
* an owner name that matches nobody is asked with a real @mention instruction, never guessed and never a silent no-op;
* pause / resume are model decisions; a Reply to a proposal preview can be turned into the assignment of that proposal;
* the resolver accepts only structured deadlines; the live modules contain none of the retired wording helpers.
"""
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .check_task_semantic import Rig, cand, why, T
from .task_resolution import ConfirmedTimezone, resolve_deadline

DUE_1500 = '2026-12-10T07:00:00.000Z'          # 2026-12-10 15:00 Asia/Taipei


async def any_language_creates_from_the_frame(r):
    text = 'Please have <@32> finish the poster by tomorrow 3pm'
    r.script[text] = cand('assign', 'the poster', '<@32>', 'tomorrow 3pm', single=True, hint='2026-12-10 15:00')
    a = await r.say(text)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['title'] == 'the poster' and t[0]['owner_user_id'] == '32' and t[0]['due_at'] == DUE_1500
               and 'the poster' in a.text and '<@32>' in a.text and '2026/12/10 15:00' in a.text and '+08:00' not in a.text and len(r.calls) == 1, a.text, t)


async def labelled_grammar_is_not_a_shortcut(r):
    labelled = '指派：海報；主責：<@32>；期限：2026-12-10 15:00'
    unread = await r.say(labelled)                                  # the model says "not a task": nothing may happen
    none_made = not r.tasks() and r.flows() == 0 and unread.text == 'ok' and r.calls == [labelled]
    read = labelled + '。'
    r.script[read] = cand('assign', '海報', '<@32>', '2026-12-10 15:00', single=True, hint='2026-12-10 15:00')
    done = await r.say(read)
    t = r.tasks()
    return why(none_made and len(t) == 1 and t[0]['title'] == '海報' and len(r.calls) == 2 and done.text, unread.text, done.text, t)


async def chinese_wording_is_never_parsed(r):
    text = '把影片剪接交給小華，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint=None)
    a = await r.say(text)
    return why(not r.tasks() and '任務草稿' in a.text and '還缺：期限' in a.text and '<@32>' in a.text, a.text)


async def malformed_date_only_past_and_wording_hints_are_asked(r):
    out = []
    for index, hint in enumerate(('2026-12-10T15:00', '2026-12-10', '明天15:00', '2026-12-08 15:00', '2026-02-30 15:00')):
        title = f'素材{index}'
        text = f'{title}這件事小華負責，明天下午三點'
        r.script[text] = cand('assign', title, '小華', '明天下午三點', single=True, hint=hint)
        out.append((await r.say(text)).text)
    return why(not r.tasks() and r.flows() == 5 and all('還缺：期限' in o for o in out), out)


async def unmatched_owner_name_is_asked_with_a_real_mention_instruction(r):
    text = '請 Shes so BAD 負責海報，明天下午三點'
    r.script[text] = cand('assign', '海報', 'Shes so BAD', '明天下午三點', single=True, hint='2026-12-10 15:00')
    a = await r.say(text)
    return why(not r.tasks() and a.text != 'ok' and '主責：待補' in a.text and '直接 @' in a.text and '工作：海報' in a.text, a.text)


async def pause_and_resume_are_model_decisions(r):
    first = '字幕就請小華處理'
    r.script[first] = cand('assign', '字幕', '小華', None)
    a = await r.say(first)
    pause = '先放著，晚點再說'
    r.script[pause] = cand('clarify', None, None, None, followup='pause')
    b = await r.say(pause)
    resume = '回到字幕那個'
    r.script[resume] = cand('clarify', None, None, None, followup='resume')
    c = await r.say(resume)
    return why(a.provider and b.text == T['pause_set'] and '任務草稿' in c.text and '工作：字幕' in c.text and not r.tasks(),
               a.text, b.text, c.text)


async def reply_to_a_proposal_preview_links_that_proposal(r):
    proposal = '海報可以由小華在明天下午三點前做'
    r.script[proposal] = cand('propose', '海報', '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    a = await r.say(proposal, author='31')
    link = '就這個，指派給小華，明天下午三點'
    r.script[link] = cand('assign', None, '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    b = await r.say(link, reply_to=a.provider)
    t = r.tasks()
    return why(a.provider and '任務草稿' not in a.text and len(t) == 1 and t[0]['title'] == '海報' and t[0]['owner_user_id'] == '32'
               and t[0]['due_at'] == DUE_1500, a.text, b.text, t)


async def _poster_proposal(r):
    text = '海報可以由小華在明天下午三點前做'
    r.script[text] = cand('propose', '海報', '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    return await r.say(text, author='31')


def _proposals(r):
    return [(p['id'], p['state'], p['version']) for p in r.w.rows('SELECT id, state, version FROM task_proposals ORDER BY id')]


async def reply_naming_another_title_never_writes_the_replied_proposal(r):
    a = await _poster_proposal(r)
    before = _proposals(r)
    text = '把網站首頁交給 <@32>，期限 2026-12-10 15:00'
    r.script[text] = cand('assign', '網站首頁', '<@32>', '2026-12-10 15:00', single=True, hint='2026-12-10 15:00')
    b = await r.say(text, reply_to=a.provider)
    return why(len(before) == 1 and not r.tasks() and r.flows() == 0 and b.text == T['mismatch'] and _proposals(r) == before,
               b.text, r.tasks(), _proposals(r))


async def title_the_model_gave_but_is_not_in_the_original_is_never_dropped(r):
    a = await _poster_proposal(r)
    before = _proposals(r)
    text = '把這個交給 <@32>，期限 2026-12-10 15:00'
    r.script[text] = cand('assign', '海報', '<@32>', '2026-12-10 15:00', single=True, hint='2026-12-10 15:00')   # not verbatim in text
    b = await r.say(text, reply_to=a.provider)
    return why(not r.tasks() and r.flows() == 0 and b.text == T['mismatch'] and _proposals(r) == before, b.text, r.tasks())


async def reply_with_the_same_title_promotes_that_proposal(r):
    a = await _poster_proposal(r)
    text = '把海報交給 <@32>，期限 2026-12-10 15:00'
    r.script[text] = cand('assign', '海報', '<@32>', '2026-12-10 15:00', single=True, hint='2026-12-10 15:00')
    b = await r.say(text, reply_to=a.provider)
    t, p = r.tasks(), _proposals(r)
    return why(len(t) == 1 and t[0]['title'] == '海報' and t[0]['owner_user_id'] == '32' and t[0]['due_at'] == DUE_1500
               and t[0]['proposal_id'] == p[0][0] and p[0][1] == 'assigned', b.text, t, p)


async def proposal_followup_title_cannot_retarget_another_work(r):
    a = await _poster_proposal(r)
    before = _proposals(r)
    fill = '網站首頁的主責是 <@33>'
    r.script[fill] = cand('clarify', '網站首頁', '<@33>', None, followup='answer')
    stop = '網站首頁不用做了'
    r.script[stop] = cand('cancel', '網站首頁', None, None, followup='cancel')
    x = await r.say(fill, reply_to=a.provider)
    y = await r.say(stop, reply_to=a.provider)
    return why(x.text == T['mismatch'] and y.text == T['mismatch'] and _proposals(r) == before and not r.tasks(), x.text, y.text)


async def pointer_without_a_reply_selection_is_not_guessed(r):
    text = '把這個提案指派給小華'
    r.script[text] = cand('assign', None, '小華', None, single=True)
    a = await r.say(text)
    return why(not r.tasks() and r.flows() == 0 and a.text == T['need_title'], a.text)


def structured_deadlines_only_in_the_resolver():
    zone = ConfirmedTimezone('1', 'Asia/Taipei', 1)
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    ok = resolve_deadline('2026-12-10 15:00', settings=zone, now=now)
    offset = resolve_deadline('2026-12-10T15:00:00+08:00', settings=zone, now=now)
    words = [resolve_deadline(t, settings=zone, now=now) for t in ('明天下午三點', '今天', '下週三 15:00', 'tomorrow 3pm', '2026-12-10', '15:00')]
    past = resolve_deadline('2026-12-08 15:00', settings=zone, now=now)
    return why(ok.status == 'resolved' and ok.due_at == DUE_1500 and offset.status == 'resolved' and offset.due_at == DUE_1500
               and all(w.status == 'needs_clarification' for w in words) and past.status == 'needs_clarification',
               [(w.status, w.reason_code) for w in words], past)


def retired_wording_helpers_are_gone_from_the_live_modules():
    here = Path(__file__).resolve().parent
    banned = ('READ_VERBS', 'LEADING_READ', 'UPDATE_MARK', 'hard_reject', 'match_directive', 'classify_followup', 'is_resume',
              'greeting_switch', 'task_cues', 'KEYWORDS', 'parse_for_routing', 'parse_clarification', 'fp.control', 'ambiguous_clock',
              'raw_verdict', "[?？", 'TRIGGER_WORDS', 'is_deictic')
    hits = []
    for name in ('task_semantic.py', 'task_nl_runtime.py', 'task_runtime.py', 'intent_router.py', 'task_resolution.py'):
        source = (here / name).read_text(encoding='utf-8')
        hits += [(name, token) for token in banned if token in source]
    return why(not hits, hits)


SCENARIOS = (
    ('any_language_and_word_order_creates_from_the_frame_with_exact_receipt', any_language_creates_from_the_frame),
    ('labelled_grammar_is_not_a_shortcut_the_model_decides', labelled_grammar_is_not_a_shortcut),
    ('chinese_deadline_wording_is_never_parsed_without_deadline_local', chinese_wording_is_never_parsed),
    ('malformed_date_only_past_or_wording_deadline_local_is_asked', malformed_date_only_past_and_wording_hints_are_asked),
    ('unmatched_owner_name_asks_for_a_real_mention', unmatched_owner_name_is_asked_with_a_real_mention_instruction),
    ('pause_and_resume_follow_the_model_frame', pause_and_resume_are_model_decisions),
    ('reply_to_proposal_preview_links_that_proposal', reply_to_a_proposal_preview_links_that_proposal),
    ('reply_naming_another_title_fails_closed_never_writes_the_replied_proposal', reply_naming_another_title_never_writes_the_replied_proposal),
    ('ungrounded_model_title_on_proposal_reply_is_refused_not_dropped', title_the_model_gave_but_is_not_in_the_original_is_never_dropped),
    ('reply_with_the_same_title_promotes_the_replied_proposal', reply_with_the_same_title_promotes_that_proposal),
    ('proposal_followup_update_or_cancel_title_cannot_retarget', proposal_followup_title_cannot_retarget_another_work),
    ('proposal_pointer_without_reply_selection_is_not_guessed', pointer_without_a_reply_selection_is_not_guessed),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('resolver_reads_structured_deadlines_only', structured_deadlines_only_in_the_resolver())
    record('retired_wording_helpers_are_gone_from_the_live_modules', retired_wording_helpers_are_gone_from_the_live_modules())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = Rig(Path(root) / f'l{index}')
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
