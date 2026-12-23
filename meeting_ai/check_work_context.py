"""Offline checks for P60: the read-only shared work context (published P28 meeting posts, open proposals, pending meeting questions).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_work_context

The REAL P28 pipeline writes the post, the proposals and the questions (``check_meeting_summary``); the post is ACKed through the real
outbox; ``team_storage.work_context.read`` + ``conversation_context.build_work_state`` + ``ask_channel._task_state`` then build the model
input that a stub model receives. Only the edges are fakes (scripted model, boolean permission probe). Nothing here writes a task or a
proposal. No network, no key, no real DB. Exit code 0 only if every check passes.
"""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import meeting_summary_jobs as jobs_mod, work_context
from team_storage.common import StorageError
from team_storage.evidence import ProvenanceTracker
from . import ask_channel
from .check_context_builder import _no_history
from .check_meeting_summary import delete_line, job, public, stored_questions
from .check_model_context import _Cand, _Grant, _ask
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_semantic import Rig, cand, why
from .check_text_meeting import MEMBER, OTHER, MeetingRig, scope_for, turn
from .conversation_context import (MAX_POST_TEXT, MAX_WORK_CHARS, MAX_WORK_TITLE, MIN_EXTRACT, TRUST, WORK_NOTE, CandidatePins, WorkPins,
                                   build_work_state, compose, with_work)
from .task_services import TaskBinder, work_loader
from .tool_context import ToolContext


HIDDEN = ('海報', '停車券', '逐字稿', '這邊')      # seeded only in stored proposals / questions / the post; not in the asked sentence


def ack_post(r):
    """The real outbox receipt of the one public summary post -> its provider (Discord) message id."""
    post = public(r)[0]
    claim = r.store.claim_delivery(post['id'])
    provider = r.world.snowflake()
    r.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    r.store.finish_delivery(claim['id'], claim['lease_token'], message_id=provider)
    return provider


async def view(r, author=LEADER, reply=None, grant='allow', loader=None):
    """What a stub model receives for one public mention/reply of ``author`` (the real ``_task_state`` / ``compose`` path)."""
    mid = r.world.snowflake()
    scope = scope_for(r, mid, author)
    pins = WorkPins()
    ctx = ToolContext(_no_history, execution=scope, provenance=ProvenanceTracker(r.world.team), authorize_sources=_Grant(grant),
                      load_task_candidates=_Cand([]), task_candidate_pins=CandidatePins(), work_item_pins=pins,
                      load_work_context=loader or work_loader(r.store, scope, {'channel_id': CHANNEL, 'reply_to_message_id': reply}))
    out, sent, seen = await _ask(ctx, '名牌那個可以', requester={'user_id': author, 'username': 'u'})
    state = (sent.get('state') or {}) if isinstance(sent, dict) else {}
    return SimpleNamespace(out=out, sent=sent, seen=seen, pins=pins, ctx=ctx, work=state.get('work_items'))


def by_title(work):
    return {p['title']: p for p in (work or {}).get('proposals', [])}


# ------------------------------------------------------------------------------------------------ pure builder

def _data(**kw):
    said = lambda t: {'text': t, 'person_id': None}    # noqa: E731
    base = {'team_id': 'T', 'actor_id': '30', 'source_id': 'S', 'epoch': 2, 'history': 5, 'complete': True,
            'selected': {'kind': 'proposal', 'id': 'P2'},
            'meetings': [{'meeting_id': 'M1', 'delivery_id': 'D1', 'posted': 'p', 'ended': 'e', 'selected': False, 'summary': 'included',
                          'text': 'x' * 5000, 'digest': 'g'}],
            'proposals': [{'id': 'P1', 'version': 3, 'source_id': 'S', 'title': '名牌 ' * 50, 'state': 'ready', 'missing': ['owner', 'junk'],
                           'owner': '31', 'owner_active': False, 'due': 'd', 'origin': 'direct', 'meeting_id': None, 'selected': False},
                          {'id': 'P2', 'version': 1, 'source_id': 'S', 'title': '海報', 'state': 'needs_clarification', 'missing': [],
                           'owner': None, 'owner_active': None, 'due': None, 'origin': 'meeting', 'meeting_id': 'M1', 'selected': True}],
            'questions': [{'id': 'Q1', 'version': 1, 'meeting_id': 'M1', 'parts': [said('誰？'), {'text': None, 'person_id': '31'}],
                           'candidates': [{'parts': [said('甲')], 'deadline_local': '2026-12-19 22:00'}], 'proposal_id': 'P2',
                           'selected': False}]}
    return {**base, **kw}


def builder_checks():
    block, pins = build_work_state(_data())
    dump = json.dumps(block, ensure_ascii=False)
    p1, p2 = block['proposals']
    ok = (block['trust'] == TRUST and block['complete'] is True and block['limits'] == {'meetings': 3, 'proposals': 12, 'questions': 12}
          and [m['ref'] for m in block['meetings']] == ['wm1'] and [p['ref'] for p in block['proposals']] == ['wp1', 'wp2']
          and block['questions'][0]['ref'] == 'wq1'
          and block['meetings'][0]['truncated'] is True and len(block['meetings'][0]['text']) <= MAX_POST_TEXT
          and len(p1['title']) <= MAX_WORK_TITLE and p1['missing'] == ['owner'] and p1['owner'] == '<@31>' and p1['owner_inactive'] is True
          and block['reply'] == {'kind': 'proposal', 'ref': 'wp2'} and p2['selected'] is True and p2['meeting'] == 'wm1'
          and p2['open_questions'] == ['wq1'] and block['questions'][0]['proposal'] == 'wp2' and block['questions'][0]['meeting'] == 'wm1'
          and '<@31>' in block['questions'][0]['text'] and block['questions'][0]['candidates'][0]['deadline_local'] == '2026-12-19 22:00'
          and not any(x in dump for x in ('P1', 'P2', 'M1', 'Q1', 'D1', '"T"', '"S"'))
          and set(pins) == {'wm1', 'wp1', 'wp2', 'wq1'}
          and all(set(p) >= {'team_id', 'actor_id', 'source_id', 'epoch', 'history', 'kind', 'id'} for p in pins.values())
          and pins['wp2']['version'] == 1 and pins['wq1']['kind'] == 'question')
    taken, _ = build_work_state(_data(), taken={'wp1'})
    collided = (taken['complete'] is False and 'hint' in taken and [p['ref'] for p in taken['proposals']] == ['wp2'])
    empty = build_work_state(_data(meetings=[], proposals=[], questions=[], selected={})) == (None, {})
    empty_incomplete = build_work_state(_data(meetings=[], proposals=[], questions=[], selected={}, complete=False))[0]['complete'] is False
    junk = all(build_work_state(x) == (None, {}) for x in (None, 'abc', 5, [], ()))
    stale = build_work_state(_data(meetings=[], proposals=[], questions=[], selected={'kind': None, 'id': None, 'state': 'stale'}))[0]
    collided = collided and stale is not None and stale['reply'] == {'state': 'stale'} and not stale['proposals']
    big = _data(meetings=[{**_data()['meetings'][0], 'meeting_id': 'M%d' % i, 'selected': i == 0} for i in range(3)],
                proposals=[{**_data()['proposals'][0], 'id': 'P%d' % i, 'title': 'T' * 200, 'selected': False} for i in range(12)],
                questions=[{**_data()['questions'][0], 'id': 'Q%d' % i, 'parts': [{'text': 'q' * 900, 'person_id': None}], 'proposal_id': None}
                           for i in range(12)], selected={'kind': 'meeting', 'id': 'M0'})
    shrunk, _ = build_work_state(big)
    bounded = (len(json.dumps(shrunk, ensure_ascii=False)) <= MAX_WORK_CHARS and shrunk['complete'] is False and 'hint' in shrunk
               and shrunk['reply'] == {'kind': 'meeting', 'ref': 'wm1'} and shrunk['meetings'][0].get('selected') is True)
    state = with_work({'capabilities': {'tools': ['z'], 'local': []}, 'task_candidates': {'items': []}}, block)
    fresh = with_work(None, block, offered=['b', 'a'], local=[])
    shapes = (set(state) == {'capabilities', 'task_candidates', 'work_items'} and fresh['capabilities'] == {'tools': ['a', 'b'], 'local': []}
              and set(fresh) == {'capabilities', 'work_items'})
    ins, inp = compose('I', 'q', {'user_id': '1'}, state=fresh)
    notes = ins.endswith(WORK_NOTE) and 'work_items' in json.loads(inp)['state'] and compose('I', 'q', None) == ('I', 'q')
    separate = (repr(WorkPins()) == 'WorkPins(<0>)' and repr(CandidatePins()) == 'CandidatePins(<0>)'
                and WorkPins is not CandidatePins)
    box = WorkPins()
    box.bind(('k',), {'wm1': {'kind': 'meeting'}})
    scrubbed = TaskBinder.scrub(SimpleNamespace(issued=()), '好 wm1 的 wp2', CandidatePins(), box)
    return why(ok and collided and empty and empty_incomplete and junk and bounded and shapes and notes and separate
               and scrubbed == '好  的 wp2' and sorted(box.refs()) == ['wm1'],
               ok, collided, empty, empty_incomplete, junk, bounded, shapes, notes, separate, scrubbed)


def shared_budget_checks():
    """P68: ONE character budget for the text of up to three validated meetings: the Replied meeting first and in full, then newest first with
    older ones as short extracts; a cut is marked ``truncated``; a size shrink trims the OLDER texts before the selected one."""
    def meeting(n, size, *, selected=False, text=True):
        return {'meeting_id': 'M%d' % n, 'delivery_id': 'D%d' % n, 'posted': 'p', 'ended': 'e', 'selected': selected,
                'summary': 'included' if text else 'unavailable', 'text': ('%d' % n) * size if text else None, 'digest': 'g%d' % n}

    def shown(*meetings, **kw):
        block, _ = build_work_state(_data(meetings=list(meetings), proposals=[], questions=[], selected=kw.get('selected', {})))
        return block['meetings']

    def used(items):
        return sum(len(m.get('text', '')) for m in items)
    plain = shown(meeting(1, 5000), meeting(2, 5000), meeting(3, 5000))
    picked = shown(meeting(1, 5000), meeting(2, 5000), meeting(3, 5000, selected=True), selected={'kind': 'meeting', 'id': 'M3'})
    short_pick = shown(meeting(1, 5000), meeting(2, 5000), meeting(3, 400, selected=True), selected={'kind': 'meeting', 'id': 'M3'})
    fits = shown(meeting(1, 100), meeting(2, 100), meeting(3, 100))
    mixed = shown(meeting(1, 5000), meeting(2, 0, text=False), meeting(3, 5000))
    lengths = lambda items: [len(m.get('text', '')) for m in items]       # noqa: E731
    ok_plain = (lengths(plain) == [MAX_POST_TEXT - 2 * MIN_EXTRACT, MIN_EXTRACT, MIN_EXTRACT] and used(plain) == MAX_POST_TEXT
                and all(m['truncated'] is True for m in plain) and plain[0]['text'].startswith('1') and plain[2]['text'].startswith('3'))
    ok_pick = (lengths(picked) == [0, 0, MAX_POST_TEXT] and picked[2]['selected'] is True and picked[2]['truncated'] is True
               and [m['summary'] for m in picked[:2]] == ['omitted_for_size'] * 2 and 'text' not in picked[0])
    ok_short = (lengths(short_pick) == [MAX_POST_TEXT - 400 - MIN_EXTRACT, MIN_EXTRACT, 400] and 'truncated' not in short_pick[2]
                and used(short_pick) == MAX_POST_TEXT)
    ok_fits = lengths(fits) == [100, 100, 100] and not any('truncated' in m for m in fits)
    ok_mixed = (lengths(mixed) == [MAX_POST_TEXT - MIN_EXTRACT, 0, MIN_EXTRACT] and mixed[1]['summary'] == 'unavailable' and 'text' not in mixed[1])
    big = _data(meetings=[meeting(n, 5000, selected=n == 2) for n in range(1, 4)],
                proposals=[{**_data()['proposals'][0], 'id': 'P%d' % i, 'title': 'T' * 200, 'selected': False} for i in range(12)],
                questions=[{**_data()['questions'][0], 'id': 'Q%d' % i, 'parts': [{'text': 'q' * 900, 'person_id': None}], 'proposal_id': None}
                           for i in range(12)], selected={'kind': 'meeting', 'id': 'M2'})
    shrunk, _ = build_work_state(big)
    held = [m for m in shrunk['meetings']]
    ok_shrink = (len(json.dumps(shrunk, ensure_ascii=False)) <= MAX_WORK_CHARS and shrunk['complete'] is False
                 and all('text' not in m for m in held if not m.get('selected'))             # older / other texts go first
                 and any(m.get('selected') and m['ref'] == shrunk['reply']['ref'] for m in held))
    return why(ok_plain and ok_pick and ok_short and ok_fits and ok_mixed and ok_shrink and 'truncated' in WORK_NOTE and 'omitted_for_size' in WORK_NOTE,
               lengths(plain), lengths(picked), lengths(short_pick), lengths(fits), lengths(mixed), [m.get('summary') for m in held])


# ------------------------------------------------------------------------------------------------ real pipeline

async def published_context_is_complete_scoped_and_reply_selected(r):
    out, mids = await stored_questions(r)
    provider = ack_post(r)
    meeting, delivery = job(r)['meeting_id'], job(r)['delivery_id']
    receipt = json.loads(job(r)['result_json'])
    artifact = r.w.rows("SELECT content_digest FROM artifacts WHERE purpose='summary'")[0]
    v = await view(r, reply=provider)
    wi = v.work or {}
    m = (wi.get('meetings') or [{}])[0]
    props, qs = by_title(wi), wi.get('questions') or []
    nametag = props.get('名牌', {})
    which = next((q for q in qs if q.get('proposal') == nametag.get('ref')), {})
    dump = json.dumps(wi, ensure_ascii=False)
    ids = [r.world.team, r.world.source, provider, meeting, delivery, *[p['id'] for p in r.w.rows('SELECT id FROM task_proposals')],
           *[q['id'] for q in r.w.rows('SELECT id FROM meeting_questions')], *mids]
    snapshot = v.ctx.provenance.snapshot()
    ok = (out.get('state') == 'completed' and receipt['post_format'] == 2 and receipt['text_digest'] == artifact['content_digest']
          and v.out['ok'] and wi.get('trust') == TRUST and wi.get('reply') == {'kind': 'meeting', 'ref': m.get('ref')}
          and m.get('selected') is True and m.get('summary') == 'included' and 'http' not in m.get('text', 'http')
          and set(props) == {'海報', '名牌'} and all(p['origin'] == 'meeting' and p['meeting'] == m['ref'] for p in props.values())
          and props['名牌']['state'] == 'ready' and props['名牌']['missing'] == [] and props['名牌'].get('due')
          and props['海報']['state'] == 'needs_clarification' and 'due_at' in props['海報']['missing']
          and len(qs) == 2 and all(q['meeting'] == m['ref'] for q in qs)
          and which and props['名牌']['open_questions'] == [which['ref']]
          and which['candidates'][0]['deadline_local'] == '2026-12-19 22:00'
          and not any(str(i) in dump for i in ids) and 'http' not in dump
          and sorted(v.pins.refs()) == sorted(['wm1', *[p['ref'] for p in props.values()], *[q['ref'] for q in qs]])
          and not v.ctx.task_candidate_pins.refs()                       # the task pins are untouched
          and WORK_NOTE.strip()[:12] in v.seen[0]['instructions'] and len(v.seen) == 1
          and r.world.source in snapshot.source_ids                      # the delivered answer depends on this source's version
          and r.w.rows('SELECT COUNT(*) AS n FROM tasks')[0]['n'] == 0 and len(r.w.rows('SELECT id FROM task_proposals')) == 2)
    return why(ok, out, wi.get('reply'), sorted(props), len(qs), v.out)


async def roles_and_visibility_follow_the_current_facts(r):
    await stored_questions(r)
    provider = ack_post(r)
    leader = await view(r, LEADER, provider)
    member = await view(r, MEMBER, provider)
    other = await view(r, OTHER, provider)
    ok =(len((leader.work or {}).get('questions') or []) == 2 and len((leader.work or {}).get('proposals') or []) == 2
          and set(by_title(member.work)) == {'海報', '名牌'} and not (member.work or {}).get('questions')        # the proposer sees only his own
          and not (other.work or {}).get('proposals') and not (other.work or {}).get('questions')              # no hint of hidden ones
          and 'hint' not in (other.work or {}) and (other.work or {}).get('complete') is True)
    return why(ok, leader.work and sorted(by_title(leader.work)), member.work and sorted(by_title(member.work)), other.work)


async def reply_selection_is_an_exact_delivered_bot_message_id_only(r):
    _, mids = await stored_questions(r)
    provider = ack_post(r)
    refs = [x['id'] for x in r.w.rows('SELECT id FROM source_refs')]
    forged = [mids[0], mids[3], r.world.snowflake(), 'not-a-number', refs[0], provider + '0', '', None]
    shown = [(await view(r, reply=x)).work for x in forged]
    exact = (await view(r, reply=provider)).work
    # no reply at all: the newest post is offered (text), but nothing is "selected" and no question is claimed for it
    plain = (await view(r)).work
    ok = (all('reply' not in (w or {}) for w in shown) and all(not m.get('selected') for w in shown for m in (w or {}).get('meetings', []))
          and exact['reply']['kind'] == 'meeting' and 'reply' not in plain and plain['meetings'][0]['summary'] == 'included')
    return why(ok, [(w or {}).get('reply') for w in shown], exact.get('reply'))


async def an_edit_or_delete_hides_stale_content_and_the_post_text(r):
    _, mids = await stored_questions(r)
    provider = ack_post(r)
    before = (await view(r, reply=provider)).work
    delete_line(r, mids[3])                                              # the name-tag line: cited by 名牌 and by one question
    after = (await view(r, reply=provider)).work
    ok = (len(before['questions']) == 2 and set(by_title(before)) == {'海報', '名牌'}
          and set(by_title(after)) == {'海報'} and len(after['questions']) == 1 and '名牌' not in json.dumps(after, ensure_ascii=False)
          and after['meetings'][0]['summary'] == 'unavailable' and 'text' not in after['meetings'][0]       # no longer a current proof
          and after['meetings'][0]['selected'] is True)
    return why(ok, sorted(by_title(after)), len(after['questions']), after['meetings'])


def sealed_with(mutate):
    """A scenario whose job receipt is altered BEFORE it is sealed (a finished job is immutable: no production backdoor, only a test
    wrapper around the one write that seals the result)."""
    async def scenario(r):
        real = jobs_mod.finish_in_transaction

        def finish(c, store, jid, token, result, delivery_id):
            return real(c, store, jid, token, mutate(dict(result)), delivery_id)
        with mock.patch.object(jobs_mod, 'finish_in_transaction', finish):
            await stored_questions(r)
        receipt = json.loads(job(r)['result_json'])
        provider = ack_post(r)
        w = (await view(r, reply=provider)).work
        m = w['meetings'][0]
        ok = ('text' not in m and m['summary'] == 'unavailable' and m['selected'] is True and len(w['questions']) == 2
              and len(w['proposals']) == 2 and 'http' not in json.dumps(w))
        return why(ok, m, sorted(receipt))
    return scenario


an_older_post_without_the_marker_never_offers_its_text = sealed_with(lambda d: {k: v for k, v in d.items() if k != 'post_format'})
a_post_whose_digest_differs_never_offers_its_text = sealed_with(lambda d: {**d, 'text_digest': 'other'})


async def an_unsent_or_unpublished_post_is_never_context(r):
    await stored_questions(r)                                            # queued, NOT acknowledged by Discord
    v = await view(r)
    published = (v.work or {}).get('meetings') or (v.work or {}).get('questions')     # nothing is published yet: no post, no question
    provider = ack_post(r)
    live = (await view(r)).work
    with r.store.connection(write=True) as c:                            # the bot's own post is deleted in Discord
        c.execute('INSERT OR IGNORE INTO deleted_messages (message_id,guild_id,deleted_at) VALUES (?,?,?)',
                  (int(provider), int(GUILD), r.store.now()))
    deleted = (await view(r)).work
    ok = (not published and len(live['meetings']) == 1 and len(live['questions']) == 2
          and not (deleted or {}).get('meetings') and not (deleted or {}).get('questions'))
    return why(ok, published, live and live['meetings'], deleted)


async def denial_and_failures_never_leak_or_break_the_ordinary_answer(r):
    await stored_questions(r)
    provider = ack_post(r)

    async def boom(_tracker, _grant):
        raise RuntimeError('storage down')

    async def refused(_tracker, _grant):
        raise StorageError('ROLE_REQUIRED')

    async def foreign(tracker, grant):
        data = await work_loader(r.store, scope_for(r, r.world.snowflake()), {'channel_id': CHANNEL})(tracker, grant)
        tracker.observe_private(LEADER)                                  # a private owner: never allowed into a public answer
        return data
    denied = [await view(r, reply=provider, grant=mode) for mode in ('deny', 'unknown', 'wrong_set', 'forged', 'error')]
    failed, hidden, tainted = await view(r, loader=boom), await view(r, loader=refused), await view(r, loader=foreign)
    control = await view(r, reply=provider)
    # the seeded values below are NOT in the user's own question ('名牌那個可以') nor in any instruction text; they exist only in the
    # stored proposals / question / post, so their absence proves that no stored data reached the model
    seen = lambda v: json.dumps(v.seen[0], ensure_ascii=False)                       # noqa: E731
    leaked = lambda v: [x for x in HIDDEN if x in seen(v)]                           # noqa: E731
    ok = (set(HIDDEN) <= {x for x in HIDDEN if x in seen(control)}                   # the control view DOES carry them (the probe works)
          and all(d.out['ok'] and d.work is None and not leaked(d) for d in denied)
          and failed.out['ok'] and failed.work['complete'] is False and 'hint' in failed.work and not failed.work['meetings']
          and not failed.work['proposals'] and not failed.work['questions'] and not leaked(failed)
          and hidden.out['ok'] and hidden.work is None and not leaked(hidden)
          and tainted.out['ok'] and tainted.work is None and not leaked(tainted)
          and not failed.pins.refs() and not tainted.pins.refs())
    return why(ok, [d.work for d in denied], failed.work, hidden.work, tainted.work, leaked(control))


async def a_failing_authorized_question_read_marks_the_list_incomplete_without_hints(r):
    await stored_questions(r)
    provider = ack_post(r)
    runs = {}
    for name, exc in (('crash', sqlite3.OperationalError('disk')), ('invalid', StorageError('INVALID_EVIDENCE')),
                      ('role', StorageError('ROLE_REQUIRED')), ('perm', StorageError('PERMISSION_UNVERIFIED'))):
        with mock.patch.object(work_context.mq, 'read', side_effect=exc):
            runs[name] = (await view(r, reply=provider)).work
    quiet = ('crash', 'invalid')
    ok = (all(runs[n]['complete'] is False and 'hint' in runs[n] for n in quiet)              # unexpected: incomplete, never "none"
           and all(runs[n]['complete'] is True and 'hint' not in runs[n] for n in ('role', 'perm'))   # a plain refusal hints nothing
           and all(not runs[n]['questions'] for n in runs) and all(len(runs[n]['proposals']) == 2 for n in runs)
           # no restricted STRUCTURED question data (items, candidates, links); the already-published public post may still say its own text
           and not any(k in json.dumps(runs[n], ensure_ascii=False) for n in runs for k in ('"wq', 'open_questions', 'candidates'))
           and all(runs[n]['meetings'][0]['summary'] == 'included' and '停車券' in runs[n]['meetings'][0]['text'] for n in runs))
    return why(ok, {n: (w['complete'], 'hint' in w, len(w['questions'])) for n, w in runs.items()})


async def other_members_proposals_never_fill_the_scan_or_flip_the_incomplete_flag(r):
    await stored_questions(r)                                            # two proposals, both proposed by MEMBER
    provider = ack_post(r)
    with mock.patch.object(work_context, 'SCAN', 1), mock.patch.object(work_context, 'MAX_PROPOSALS', 1):
        other = (await view(r, OTHER, provider)).work                    # sees none of them: they must not count at all
        member = (await view(r, MEMBER, provider)).work                  # two of his own: cap 1 / scan 1 legitimately cut HIS list
        leader = (await view(r, LEADER, provider)).work
    ok = (other['proposals'] == [] and other['complete'] is True and 'hint' not in other
          and 'open_questions' not in json.dumps(other) and member['complete'] is False
          and leader['complete'] is False and len(member['proposals']) <= 1)
    return why(ok, other['complete'], 'hint' in other, member['complete'], len(member['proposals']), leader['complete'])


async def the_replied_meeting_and_preview_are_exempt_from_the_cap_but_never_from_the_checks(r):
    _, mids = await stored_questions(r)
    provider = ack_post(r)
    with mock.patch.object(work_context, 'MAX_PROPOSALS', 1):
        replied = (await view(r, reply=provider)).work
        plain = (await view(r)).work
        delete_line(r, mids[3])                                          # the name-tag line: the evidence of 名牌 is gone
        edited = (await view(r, reply=provider)).work
    ok = (len(replied['proposals']) == 2 and all(p.get('selected') for p in replied['proposals']) and replied['complete'] is True
          and len(plain['proposals']) == 1 and plain['complete'] is False and 'hint' in plain and 'reply' not in plain
          and [p['title'] for p in edited['proposals']] == ['海報'])      # priority never skips the evidence check
    return why(ok, len(replied['proposals']), len(plain['proposals']), plain['complete'], [p['title'] for p in edited['proposals']])


def _say_proposal(r, title, text):
    r.script[text] = cand('propose', title, '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    return r.say(text, author='31')


async def a_direct_preview_reply_selects_that_proposal_and_a_stale_one_selects_nothing(r):
    a = await _say_proposal(r, '海報', '海報可以由小華在明天下午三點前做')
    first = (await view(r, reply=a.provider)).work
    link = '就這個，指派給小華，明天下午三點'
    r.script[link] = cand('assign', None, '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    await r.say(link, reply_to=a.provider)                                # the first proposal becomes a task: its preview is outdated
    tasks_before = len(r.tasks())
    c = await _say_proposal(r, '網站首頁', '網站首頁可以由小華在明天下午三點前做')
    stale = (await view(r, reply=a.provider)).work                       # Reply to the OLD preview while a NEWER proposal is open
    fresh = (await view(r, reply=c.provider)).work
    p1 = (first.get('proposals') or [{}])[0]
    ok = (len(first['proposals']) == 1 and p1.get('selected') is True and p1['origin'] == 'direct' and 'meeting' not in p1
          and first['reply'] == {'kind': 'proposal', 'ref': p1['ref']} and p1['title'] == '海報'
          and [p['title'] for p in stale['proposals']] == ['網站首頁'] and not any(p.get('selected') for p in stale['proposals'])
          and stale['reply'] == {'state': 'stale'}                         # never silently redirected to the newer proposal
          and fresh['reply']['kind'] == 'proposal' and fresh['proposals'][0].get('selected') is True
          and len(r.tasks()) == tasks_before == 1)                         # reading created nothing
    return why(ok, first.get('reply'), stale.get('reply'), [p['title'] for p in stale['proposals']], fresh.get('reply'))


async def a_replied_preview_outside_the_cap_is_still_selected(r):
    a = await _say_proposal(r, '海報', '海報可以由小華在明天下午三點前做')
    await _say_proposal(r, '網站首頁', '網站首頁可以由小華在明天下午三點前做')
    await _say_proposal(r, '傳單', '傳單可以由小華在明天下午三點前做')
    with mock.patch.object(work_context, 'MAX_PROPOSALS', 1):
        picked = (await view(r, reply=a.provider)).work
        plain = (await view(r)).work
    chosen = [p for p in picked['proposals'] if p.get('selected')]
    ok = (len(chosen) == 1 and chosen[0]['title'] == '海報' and len(picked['proposals']) == 2 and picked['complete'] is False
          and len(plain['proposals']) == 1 and plain['complete'] is False and 'reply' not in plain)
    return why(ok, [p['title'] for p in picked['proposals']], picked['complete'], [p['title'] for p in plain['proposals']])


async def only_a_public_same_source_message_event_gets_the_loader(r):
    calls = []
    real = ask_channel.work_loader

    def spy(*args, **kw):
        calls.append(args[2].get('message_id'))
        return real(*args, **kw)
    with mock.patch.object(ask_channel, 'work_loader', spy):
        normal = await turn(r, '你好')
        mismatched = await turn(r, '再問一次', extra={'message_id': '1'})        # not the message of its own event: no loader
        interaction = await turn(r, '第三次', extra={'message_id': None})         # no message event at all (slash-like): no loader
    return why(len(calls) == 1 and calls[0] == normal.mid and normal.result.get('ok') and mismatched.result is not None
               and interaction.result is not None, calls)


SCENARIOS = (
    ('published_context_complete_scoped_reply_selected', published_context_is_complete_scoped_and_reply_selected),
    ('roles_and_visibility_follow_current_facts', roles_and_visibility_follow_the_current_facts),
    ('reply_selection_exact_delivered_bot_id_only', reply_selection_is_an_exact_delivered_bot_message_id_only),
    ('edit_delete_hides_stale_content_and_post_text', an_edit_or_delete_hides_stale_content_and_the_post_text),
    ('older_post_without_marker_never_offers_text', an_older_post_without_the_marker_never_offers_its_text),
    ('post_with_other_digest_never_offers_text', a_post_whose_digest_differs_never_offers_its_text),
    ('unsent_or_deleted_post_never_context', an_unsent_or_unpublished_post_is_never_context),
    ('denial_failure_taint_never_leak_or_break_answer', denial_and_failures_never_leak_or_break_the_ordinary_answer),
    ('failing_question_read_marks_incomplete_no_hint', a_failing_authorized_question_read_marks_the_list_incomplete_without_hints),
    ('others_proposals_never_fill_scan_or_flip_incomplete', other_members_proposals_never_fill_the_scan_or_flip_the_incomplete_flag),
    ('replied_meeting_exempt_from_cap_not_from_checks', the_replied_meeting_and_preview_are_exempt_from_the_cap_but_never_from_the_checks),
    ('only_public_message_event_gets_loader', only_a_public_same_source_message_event_gets_the_loader),
    ('direct_preview_reply_selects_and_stale_selects_nothing', a_direct_preview_reply_selects_that_proposal_and_a_stale_one_selects_nothing),
    ('replied_preview_outside_cap_still_selected', a_replied_preview_outside_the_cap_is_still_selected),
)
PLAIN_RIG = {a_direct_preview_reply_selects_that_proposal_and_a_stale_one_selects_nothing,      # the direct-proposal scenarios use the
             a_replied_preview_outside_the_cap_is_still_selected}                              # plain task rig (real say / preview ACK)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('builder_bounded_opaque_untrusted_separate_pins', builder_checks())
    record('shared_post_text_budget_selected_first_older_extracts_marked', shared_budget_checks())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = (Rig if scenario in PLAIN_RIG else MeetingRig)(Path(root) / f'w{index}')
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
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True, default=str)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
