"""Offline acceptance of the P28-A TOOL03 shared base (real temporary storage, scripted fake adapter, no network, no keys).

    python -m meeting_ai.meeting_tools.acceptance                       # base + built-in pass-through reference candidate
    python -m meeting_ai.meeting_tools.acceptance --candidate PATH      # the same scenarios with the teammate's single file

Real storage means the real P27 text-meeting lifecycle (start/end through the native tool path), the real
``meetings.meeting_inputs`` ACL/evidence checks, the real P52 task catalog and the real P51 display clock. The model is a
scripted adapter that answers from the trusted ``data`` it receives. Exit code 0 only when every check passed.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import copy
import dataclasses
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.time_display import clock_for
from team_storage.tool_operations import user_scope
from . import loader
from .adapter import RecordingAdapter
from .contract import (ANALYSIS_SCHEMA, CONTRACT_VERSION, EXAMPLE_WIRE, KIND_TABLE, KINDS, MeetingAnalysisError, validate_analysis,
                       wire_digest)
from .reference import REFERENCE_SOURCE
from .runtime import MeetingAnalysisRuntime
from .snapshot import build_snapshot, require_current

DUE = '2099-01-01T00:00:00Z'
PACKAGE_DIR = Path(__file__).resolve().parent
TABLES = ('tasks', 'task_proposals', 'scheduled_jobs', 'meeting_inputs', 'artifacts', 'deliveries', 'operation_requests',
          'pending_actions', 'messages')


def _rig():
    """Lazy: the heavy test rig (Discord stubs) is only needed by the scenarios that touch real storage."""
    from . import _rig_support
    return _rig_support


# ------------------------------------------------------------------------------------------------ fixtures

class Scripted:
    """Fake adapter: ``build(data)`` returns the structured output; ``on_call`` may act during the (simulated) model call."""

    def __init__(self, build, version='fake-1', on_call=None):
        self.version, self.build, self.on_call, self.requests = version, build, on_call, []

    async def complete(self, *, instructions, data, schema):
        self.requests.append({'instructions': instructions, 'data': data, 'schema': schema})
        if self.on_call:
            self.on_call()
        return self.build(data)


def ref_of(data, user_id):
    return next(p['ref'] for p in data['people'] if p['label'] == '<@%s>' % user_id)


def ev(data, *numbers):
    return [{'line': n, 'author_ref': data['lines'][n - 1]['author_ref']} for n in numbers]


def item(data, kind, lines, **fields):
    base = {'kind': kind, 'title': None, 'owner_ref': None, 'requested_by_ref': None, 'deadline_local': None, 'task_ref': None,
            'change': None, 'note': None, 'evidence': ev(data, *lines),
            'commitment': {'assign': 'explicit', 'propose_task': 'unclear'}.get(kind)}     # P58: only new-work kinds carry one
    base.update(fields)
    return base


def prose(value):
    """v2 prose from a plain string (one text part) or from ready-made parts."""
    return [{'text': value, 'person_ref': None}] if isinstance(value, str) else list(value)


def who(ref):
    return {'text': None, 'person_ref': ref}


def said(text):
    return {'text': text, 'person_ref': None}


def question(data, lines, parts='（待釐清）', *, candidates=(), item_index=None):
    """An open question; ``candidates`` = [(parts, deadline_local | None)]."""
    return {'parts': prose(parts), 'candidates': [{'parts': prose(p), 'deadline_local': d} for p, d in candidates],
            'evidence': ev(data, *lines), 'item_index': item_index}


def result(data, *items, decisions=(), summary='（測試摘要）', questions=()):
    """``decisions``: (parts, lines) or (parts, lines, status); status defaults to 'decided'."""
    return {'contract_version': CONTRACT_VERSION, 'summary_parts': prose(summary),
            'decisions': [{'parts': prose(d[0]), 'status': d[2] if len(d) > 2 else 'decided', 'evidence': ev(data, *d[1])}
                          for d in decisions],
            'open_questions': list(questions), 'items': list(items)}


async def code_of(awaitable):
    try:
        await awaitable
    except MeetingAnalysisError as exc:
        return exc.code
    except StorageError as exc:
        return str(exc.error_code)
    return 'no error'


def counts(r):
    return {t: r.w.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n'] for t in TABLES}


async def ended_meeting(r, lines, *, tasks=()):
    """A REAL ended P27 meeting (leader starts and ends through the native tool path) with ``lines`` posted in between."""
    s = _rig()
    seeded = [r.world.store.assign_task(r.world.team, s.LEADER, title, title, s.MEMBER, DUE, source_ids=(r.world.source,),
                                        assignment_event_key='seed-' + title, owner_source_access='allow')['id'] for title in tasks]
    start = await s.turn(r, 'a', [s.START])
    ids = [r.message(author, text) for author, text in lines]
    end = await s.turn(r, 'b', [s.END])
    scope = s.scope_for(r, r.world.snowflake())
    return SimpleNamespace(meeting_id=r.meetings()[-1]['id'], scope=scope, ids=ids, tasks=seeded, start=start, end=end,
                           grant=SourceAccessResult('allow', None, (r.world.source,)))


def standard_lines():
    s = _rig()
    return [(s.LEADER, '<@%s> 請整理需求，下週五下午五點前交' % s.MEMBER), (s.MEMBER, '好，我來做'),
            (s.OTHER, '另外要不要做資料研究？'), (s.LEADER, '先不要做資料研究')]


def runtime(r, candidate, **kw):
    return MeetingAnalysisRuntime(r.store, enabled=True, bot_user_ids=(_rig().BOT,), loader=lambda: candidate, **kw)


def provider(*results, log=None):
    """Async live-access provider: returns/raises the given results in order (the last one repeats)."""
    queue = list(results)

    async def authorize(sources):
        if log is not None:
            log.append(tuple(sources))
        value = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(value, BaseException):
            raise value
        return value
    return authorize


def acl_provider(r, access, member, log=None):
    """The REAL source-access protocol (bot + member channel read) over the boolean probe ``access`` (mutable in flight)."""
    s = _rig()

    async def authorize(sources):
        if log is not None:
            log.append(tuple(sources))
        refs = []
        with r.store.connection() as c:
            for source in sources:
                refs.append(s.SourceRef(str(s.GUILD), c.execute('SELECT channel_id FROM sources WHERE id=?', (source,)).fetchone()[0], source))
        return await s.ask_channel.authorize_sources(access, int(member), refs)
    return authorize


async def analyze(r, env, build, candidate, *, version='fake-1', on_call=None, scope=None, authorize=None, **kw):
    adapter = Scripted(build, version, on_call)
    out = await runtime(r, candidate, **kw).analyze(scope or env.scope, authorize or provider(env.grant), env.meeting_id, adapter)
    return out, adapter


def valid_output(data, task_ref):
    s = _rig()
    leader, member, other = (ref_of(data, u) for u in (s.LEADER, s.MEMBER, s.OTHER))
    out = result(
        data,
        item(data, 'assign', (1, 2), title='整理需求', owner_ref=member, requested_by_ref=leader,
             deadline_local='2026-12-25 17:00'),
        item(data, 'reference_existing', (2,), task_ref=task_ref),
        item(data, 'dismissed', (3, 4), note='資料研究不做'),
        item(data, 'change_existing_review', (4,), requested_by_ref=leader, task_ref=task_ref,
             change={'action': 'cancel', 'owner_ref': None, 'deadline_local': None}),
        decisions=[([who(other), said(' 提議的資料研究，先不做')], (3, 4))],
        questions=[question(data, (1, 3), [said('請確認 '), who(member), said(' 的期限是哪一個？')],
                            candidates=[([said('晚上十點')], '2026-12-25 22:00'), ([said('另一個時間')], None)], item_index=0)],
        summary=[said('會議由'), who(leader), said('主持，並請'), who(member), said('整理需求。')])
    return out, {'leader': leader, 'member': member, 'other': other}


def catalog_refs(r, scope):
    from meeting_ai.task_services import task_catalog
    block, pins = task_catalog(r.store, scope)
    return {i['title']: i['ref'] for i in block['items']}, pins


def why(ok, *facts):
    return bool(ok), [str(f)[:160] for f in facts]


# ------------------------------------------------------------------------------------------------ scenarios

def contract_schema_kinds_and_example_agree(cand):
    item_schema = ANALYSIS_SCHEMA['properties']['items']['items']
    example_keys = {tuple(sorted(i)) for i in EXAMPLE_WIRE['items']}
    ok = (ANALYSIS_SCHEMA['additionalProperties'] is False and item_schema['additionalProperties'] is False
          and set(item_schema['required']) == set(item_schema['properties'])
          and set(item_schema['properties']['kind']['enum']) == set(KINDS) == set(KIND_TABLE)
          and example_keys == {tuple(sorted(item_schema['properties']))}
          and {i['kind'] for i in EXAMPLE_WIRE['items']} == set(KINDS)
          and set(EXAMPLE_WIRE) == set(ANALYSIS_SCHEMA['properties']))
    # P57: v2 prose is parts ONLY (no plain summary / text key next to them); the part is exactly {text, person_ref}
    part = ANALYSIS_SCHEMA['properties']['summary_parts']['items']
    decision = ANALYSIS_SCHEMA['properties']['decisions']['items']
    ok = (ok and 'summary' not in ANALYSIS_SCHEMA['properties'] and 'text' not in decision['properties']
          and set(decision['properties']) == set(decision['required']) == {'parts', 'status', 'evidence'}
          and decision['properties']['status']['enum'] == ['decided', 'tentative'] and CONTRACT_VERSION == 3
          and item_schema['properties']['commitment']['anyOf'][0]['enum'] == ['explicit', 'volunteer', 'tentative', 'unclear']
          and {'type': 'null'} in item_schema['properties']['commitment']['anyOf'] and 'commitment' in item_schema['required']
          and 'evidence' in decision['required'] and decision['properties']['evidence']['minItems'] == 1
          and 'evidence' in ANALYSIS_SCHEMA['properties']['open_questions']['items']['required']
          and ANALYSIS_SCHEMA['properties']['open_questions']['items']['properties']['evidence']['minItems'] == 1
          and ANALYSIS_SCHEMA['properties']['open_questions']['items']['properties']['item_index']['anyOf'][0]['type'] == 'integer'
          and 'open_questions' in ANALYSIS_SCHEMA['required']
          and ANALYSIS_SCHEMA['properties']['open_questions']['items']['additionalProperties'] is False
          and set(ANALYSIS_SCHEMA['properties']['open_questions']['items']['properties'])
          == {'parts', 'candidates', 'evidence', 'item_index'}                       # NO recipient / target field
          and ANALYSIS_SCHEMA['properties']['open_questions']['items']['properties']['candidates']['items']['properties'].keys()
          == {'parts', 'deadline_local'}
          and set(part['properties']) == set(part['required']) == {'text', 'person_ref'} and part['additionalProperties'] is False
          and decision['properties']['parts']['items'] == part
          and 'summary' not in EXAMPLE_WIRE and EXAMPLE_WIRE['contract_version'] == CONTRACT_VERSION)
    return why(ok, sorted(example_keys))


async def snapshot_binds_real_lines_authors_mentions_time_and_catalog(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines(), tasks=('既有任務',))
    snap = await asyncio.to_thread(build_snapshot, r.store, env.scope, env.grant, env.meeting_id, bot_user_ids=(s.BOT,))
    data = snap.inputs.model_input()
    lines, clock = snap.inputs.lines, clock_for(r.store, env.scope)
    refs, pins = catalog_refs(r, env.scope)
    wire = json.dumps(data, ensure_ascii=False)
    member = ref_of(data, s.MEMBER)
    other_actor = s.scope_for(r, r.world.snowflake(), author=s.MEMBER)
    member_refs, _ = catalog_refs(r, other_actor)
    try:
        lines[0].content = 'x'
        frozen = False
    except dataclasses.FrozenInstanceError:
        frozen = True
    ok = (len(lines) == 4 and snap.message_ids == tuple(env.ids) and lines[0].author_ref == lines[3].author_ref != lines[1].author_ref
          and lines[0].mentions == (member,) and lines[1].author_ref == member
          and all(l.time == clock.format(l.created_at) for l in lines)
          and {p['label'] for p in data['people']} == {'<@%s>' % u for u in (s.LEADER, s.MEMBER, s.OTHER)}
          and [t.ref for t in snap.inputs.tasks] == [refs['既有任務']] and snap.task_pins[refs['既有任務']]['root'] == env.tasks[0]
          and snap.task_pins[refs['既有任務']] == pins[refs['既有任務']]
          and not any(i in wire for i in env.ids + env.tasks + [snap.meeting_id]) and 'version' not in wire.replace('contract_version', '')
          and member_refs['既有任務'] != refs['既有任務'] and frozen and snap.person_ids[member] == s.MEMBER)
    return why(ok, [l.author_ref for l in lines], lines[0].mentions, wire[:120])


async def same_input_opposite_structured_results_are_both_taken_as_is(r, cand):
    env = await ended_meeting(r, standard_lines())
    before = counts(r)
    propose = lambda d: result(d, item(d, 'propose_task', (3,), title='做資料研究', requested_by_ref=d['lines'][2]['author_ref']))
    dismiss = lambda d: result(d, item(d, 'dismissed', (3, 4), note='不做資料研究'), decisions=[('不做資料研究', (4,))])
    a, adapter_a = await analyze(r, env, propose, cand)
    b, adapter_b = await analyze(r, env, dismiss, cand)
    ok = (adapter_a.requests[0]['data'] == adapter_b.requests[0]['data'] and a.analysis.snapshot_id == b.analysis.snapshot_id
          and [i.kind for i in a.analysis.items] == ['propose_task'] and [i.kind for i in b.analysis.items] == ['dismissed']
          and b.analysis.items[0].title is None and not any(i.kind in ('assign', 'propose_task') for i in b.analysis.items)
          and counts(r) == before)
    return why(ok, [i.kind for i in a.analysis.items], [i.kind for i in b.analysis.items])


async def commitment_status_and_questions_are_the_models_and_the_backend_never_picks_a_candidate(r, cand):
    """P58: the SAME exact input with opposite structured outputs. The backend takes each as given (structure only): it never chooses
    between candidate times, never copies a candidate into an item, and never reads wording to decide who is committed."""
    s = _rig()
    env = await ended_meeting(r, standard_lines())
    before = counts(r)

    def refs(d):
        return ref_of(d, s.LEADER), ref_of(d, s.MEMBER)

    def cautious(d):
        leader, member = refs(d)
        return result(d, item(d, 'propose_task', (1, 2), title='整理需求', owner_ref=member, requested_by_ref=leader,
                              deadline_local='2026-12-25 17:00', commitment='volunteer'),
                      decisions=[('先維持現狀', (2,), 'tentative')],
                      questions=[question(d, (2, 3), '這個時間指哪一項？',
                                          candidates=[('整理需求', '2026-12-25 22:00'), ('資料研究', '2026-12-25 22:00')], item_index=0)])

    def firm(d):
        leader, member = refs(d)
        return result(d, item(d, 'assign', (1, 2), title='整理需求', owner_ref=member, requested_by_ref=leader,
                              deadline_local='2026-12-25 17:00', commitment='explicit'),
                      decisions=[('整理需求交給成員', (1, 2))])

    def mislabeled(d):                                    # full assign fields but the MODEL says tentative: valid, still just data
        leader, member = refs(d)
        return result(d, item(d, 'assign', (1, 2), title='整理需求', owner_ref=member, requested_by_ref=leader,
                              deadline_local='2026-12-25 17:00', commitment='tentative'))
    a, adapter_a = await analyze(r, env, cautious, cand)
    b, adapter_b = await analyze(r, env, firm, cand)
    c, _ = await analyze(r, env, mislabeled, cand)
    qa, ia = a.analysis.questions, a.analysis.items[0]
    ok = (adapter_a.requests[0]['data'] == adapter_b.requests[0]['data'] and a.analysis.snapshot_id == b.analysis.snapshot_id
          and [i.commitment for i in a.analysis.items] == ['volunteer'] and [i.commitment for i in b.analysis.items] == ['explicit']
          and [d.status for d in a.analysis.decisions] == ['tentative'] and [d.status for d in b.analysis.decisions] == ['decided']
          and len(qa) == 1 and b.analysis.questions == () and qa[0].item_index == 0 and not hasattr(qa[0], 'target_user_id')
          and [x.deadline_local for x in qa[0].candidates] == ['2026-12-25 22:00', '2026-12-25 22:00']
          and ia.deadline_local == '2026-12-25 17:00'                       # a candidate time never replaced the item's own value
          and [e.author_id for e in qa[0].evidence] == [s.MEMBER, s.OTHER]
          and c.analysis.items[0].kind == 'assign' and c.analysis.items[0].commitment == 'tentative' and counts(r) == before)
    return why(ok, [i.commitment for i in a.analysis.items], [d.status for d in a.analysis.decisions], len(qa))


async def every_kind_validates_with_trusted_ids_pins_and_no_writes(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines(), tasks=('既有任務',))
    refs, pins = catalog_refs(r, env.scope)
    before, task = counts(r), refs['既有任務']
    seen = {}

    def build(data):
        out, p = valid_output(data, task)
        out['items'].append(item(data, 'propose_task', (3,), title='資料研究', requested_by_ref=p['other']))
        out['items'].append(item(data, 'change_existing_review', (1,), requested_by_ref=p['leader'], task_ref=task,
                                 change={'action': 'reassign', 'owner_ref': p['member'], 'deadline_local': None}))
        out['items'].append(item(data, 'change_existing_review', (4,), requested_by_ref=p['leader'], task_ref=task,
                                 change={'action': 'change_deadline', 'owner_ref': None,
                                         'deadline_local': '2026-12-30 09:00'}))
        out['items'].append(item(data, 'change_existing_review', (4,), requested_by_ref=p['leader'], task_ref=task,
                                 change={'action': 'reopen', 'owner_ref': None,       # TOOL06: reopen needs a fresh date
                                         'deadline_local': '2027-01-08 09:30'}))
        seen['wire'] = copy.deepcopy(out)
        return out
    done, adapter = await analyze(r, env, build, cand)
    a = done.analysis
    first = a.items[0]
    ok = (len(a.items) == 8 and a.items[7].change['action'] == 'reopen' and a.items[7].change['deadline_local'] == '2027-01-08 09:30'
          and [i.kind for i in a.items][:4] == ['assign', 'reference_existing', 'dismissed', 'change_existing_review']
          and first.owner_id == s.MEMBER and first.requested_by_id == s.LEADER and first.deadline_local == '2026-12-25 17:00'
          and [e.message_id for e in first.evidence] == [env.ids[0], env.ids[1]]
          and [e.author_id for e in first.evidence] == [s.LEADER, s.MEMBER]
          and dict(a.items[1].task_pin) == dict(pins[task]) and a.items[1].task_pin['root'] == env.tasks[0]
          and a.items[3].change['action'] == 'cancel' and a.items[5].change['owner_id'] == s.MEMBER
          and a.items[6].change['deadline_local'] == '2026-12-30 09:00' and a.items[4].deadline_local is None
          and a.decisions[0].evidence[1].message_id == env.ids[3]
          and a.to_wire() == seen['wire'] and a.snapshot_id == done.snapshot.snapshot_id and counts(r) == before)
    return why(ok, [i.kind for i in a.items], a.to_wire() == seen['wire'])


def put(*path, value=None):
    def apply(d, p):
        node = d
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return apply


def _drop_note(d, p):
    del d['items'][0]['note']


def _extra_key(d, p):
    d['items'][0]['confidence'] = 1


def _dup_line(d, p):
    d['items'][0]['evidence'].append(dict(d['items'][0]['evidence'][0]))


def _too_many(d, p):
    d['items'] = d['items'] * 20


MUTATIONS = (
    ('wrong_author_ref', lambda d, p: put('items', 0, 'evidence', 0, 'author_ref', value=p['other'])(d, p)),
    ('line_zero', put('items', 0, 'evidence', 0, 'line', value=0)), ('line_beyond', put('items', 0, 'evidence', 0, 'line', value=99)),
    ('line_bool', put('items', 0, 'evidence', 0, 'line', value=True)), ('line_string', put('items', 0, 'evidence', 0, 'line', value='1')),
    ('duplicate_line', _dup_line), ('evidence_empty', put('items', 0, 'evidence', value=[])),
    ('decision_unknown_author', put('decisions', 0, 'evidence', 0, 'author_ref', value='u99')),
    ('unknown_owner', put('items', 0, 'owner_ref', value='u99')),
    ('owner_not_in_cited_lines', lambda d, p: put('items', 0, 'owner_ref', value=p['other'])(d, p)),
    ('requester_not_a_cited_author', lambda d, p: put('items', 0, 'requested_by_ref', value=p['other'])(d, p)),
    ('forged_task_ref', put('items', 1, 'task_ref', value='t000000000000')),
    ('task_ref_on_assign', put('items', 0, 'task_ref', value='t000000000000')),
    ('extra_key', _extra_key), ('missing_key', _drop_note), ('unknown_kind', put('items', 0, 'kind', value='approve')),
    ('assign_without_deadline', put('items', 0, 'deadline_local', value=None)),
    ('assign_without_owner', put('items', 0, 'owner_ref', value=None)),
    ('dismissed_carries_title', put('items', 2, 'title', value='做資料研究')),
    ('reference_carries_title', put('items', 1, 'title', value='重複的任務')),
    ('impossible_date', put('items', 0, 'deadline_local', value='2026-02-30 10:00')),
    ('hour_24', put('items', 0, 'deadline_local', value='2026-12-25 24:00')),
    ('minute_60', put('items', 0, 'deadline_local', value='2026-12-25 17:60')),
    ('free_text_date', put('items', 0, 'deadline_local', value='下週五下午五點')),
    ('fullwidth_digits', put('items', 0, 'deadline_local', value='２０２６-12-25 17:00')),
    ('legacy_date_time_object', put('items', 0, 'deadline_local', value={'date': '2026-12-25', 'time': '17:00'})),
    ('legacy_date_only_object', put('items', 0, 'deadline_local', value={'date': '2026-12-25', 'time': None})),
    ('date_only_string_never_midnight', put('items', 0, 'deadline_local', value='2026-12-25')),
    ('iso_t_separator', put('items', 0, 'deadline_local', value='2026-12-25T17:00')),
    ('with_seconds', put('items', 0, 'deadline_local', value='2026-12-25 17:00:00')),
    ('with_offset', put('items', 0, 'deadline_local', value='2026-12-25 17:00+08:00')),
    ('time_only', put('items', 0, 'deadline_local', value='17:00')),
    ('deadline_list', put('items', 0, 'deadline_local', value=['2026-12-25', '17:00'])),
    ('change_legacy_object', put('items', 3, 'change', 'action', value='change_deadline')),
    ('change_legacy_object_value', lambda d, p: (put('items', 3, 'change', 'action', value='change_deadline')(d, p),
                                                put('items', 3, 'change', 'deadline_local', value={'date': '2026-12-30', 'time': None})(d, p))),
    ('contract_version_1_is_legacy_only', put('contract_version', value=1)), ('contract_version_2_is_obsolete', put('contract_version', value=2)),
    ('contract_version_4', put('contract_version', value=4)),
    # P58: commitment / decision status / open questions are strict structure; nothing is repaired or defaulted
    ('commitment_unknown_value', put('items', 0, 'commitment', value='sure')), ('commitment_missing_on_assign', put('items', 0, 'commitment', value=None)),
    ('commitment_on_a_dismissal', put('items', 2, 'commitment', value='explicit')), ('commitment_bool', put('items', 0, 'commitment', value=True)),
    ('commitment_number', put('items', 0, 'commitment', value=1)), ('commitment_key_dropped', lambda d, p: d['items'][0].pop('commitment')),
    ('decision_status_unknown', put('decisions', 0, 'status', value='final')), ('decision_status_null', put('decisions', 0, 'status', value=None)),
    ('decision_status_bool', put('decisions', 0, 'status', value=True)), ('decision_status_dropped', lambda d, p: d['decisions'][0].pop('status')),
    ('open_questions_dropped', lambda d, p: d.pop('open_questions')), ('open_questions_not_a_list', put('open_questions', value={})),
    ('too_many_questions', lambda d, p: d.update(open_questions=d['open_questions'] * 11)),
    ('question_item_index_bool', put('open_questions', 0, 'item_index', value=True)),
    ('question_item_index_float', put('open_questions', 0, 'item_index', value=0.0)),
    ('question_item_index_string', put('open_questions', 0, 'item_index', value='0')),
    ('question_item_index_negative', put('open_questions', 0, 'item_index', value=-1)),
    ('question_item_index_out_of_range', put('open_questions', 0, 'item_index', value=99)),
    ('question_item_index_dismissed_item', put('open_questions', 0, 'item_index', value=2)),
    ('question_item_index_shares_no_cited_line', put('open_questions', 0, 'item_index', value=3)),
    ('question_recipient_field', put('open_questions', 0, 'target_user_id', value='1')),
    ('question_evidence_wrong_author', lambda d, p: put('open_questions', 0, 'evidence', 0, 'author_ref', value=p['other'])(d, p)),
    ('question_evidence_empty', put('open_questions', 0, 'evidence', value=[])),
    ('question_evidence_line_bool', put('open_questions', 0, 'evidence', 0, 'line', value=True)),
    ('question_evidence_line_beyond', put('open_questions', 0, 'evidence', 0, 'line', value=99)),
    ('question_parts_unknown_person', put('open_questions', 0, 'parts', 1, 'person_ref', value='u99')),
    ('question_parts_raw_mention', put('open_questions', 0, 'parts', 0, 'text', value='<@1> 請確認')),
    ('question_candidates_dropped', lambda d, p: d['open_questions'][0].pop('candidates')),
    ('question_too_many_candidates', lambda d, p: d['open_questions'][0].update(candidates=d['open_questions'][0]['candidates'] * 3)),
    ('candidate_time_free_text', put('open_questions', 0, 'candidates', 0, 'deadline_local', value='今天晚上十點')),
    ('candidate_time_float', put('open_questions', 0, 'candidates', 0, 'deadline_local', value=22.0)),
    ('candidate_time_date_only', put('open_questions', 0, 'candidates', 0, 'deadline_local', value='2026-12-25')),
    ('candidate_time_object', put('open_questions', 0, 'candidates', 0, 'deadline_local', value={'date': '2026-12-25', 'time': '22:00'})),
    ('candidate_parts_empty', put('open_questions', 0, 'candidates', 0, 'parts', value=[])),
    ('candidate_unknown_person', put('open_questions', 0, 'candidates', 0, 'parts', value=[who('u99')])),
    ('candidate_extra_key', put('open_questions', 0, 'candidates', 0, 'chosen', value=True)),
    ('contract_version_bool', put('contract_version', value=True)),
    # P57: a malformed v2 is refused whole and is never read as the v1 shape
    ('empty_summary_parts', put('summary_parts', value=[])), ('summary_parts_is_a_string', put('summary_parts', value='摘要')),
    ('v1_summary_key_beside_parts', put('summary', value='重複的摘要')),
    ('v1_summary_key_instead_of_parts', lambda d, p: (d.pop('summary_parts'), d.update(summary='摘要'))),
    ('decision_v1_text_key', put('decisions', 0, 'text', value='重複的決議')),
    ('decision_parts_empty', put('decisions', 0, 'parts', value=[])),
    ('decision_parts_is_a_string', put('decisions', 0, 'parts', value='決議')),
    ('part_both_set', put('summary_parts', 0, 'person_ref', value='u1')),
    ('part_both_null', put('summary_parts', 0, 'text', value=None)),
    ('part_unknown_person_ref', put('summary_parts', 1, 'person_ref', value='u99')),
    ('part_person_ref_not_a_string', put('summary_parts', 1, 'person_ref', value=1)),
    ('part_extra_key', put('summary_parts', 0, 'label', value='x')),
    ('part_missing_key', lambda d, p: d['summary_parts'][0].pop('person_ref')),
    ('part_not_an_object', put('summary_parts', 0, value='文字')),
    ('part_text_empty', put('summary_parts', 0, 'text', value='')),
    ('part_text_with_a_mention_token', put('summary_parts', 0, 'text', value='請 <@123456789012345678> 處理')),
    ('part_text_control_character', put('summary_parts', 0, 'text', value='會議\x00摘要')),
    ('decision_part_unknown_person_ref', put('decisions', 0, 'parts', 0, 'person_ref', value='u99')),
    ('decision_part_both_set', put('decisions', 0, 'parts', 1, 'person_ref', value='u1')),
    ('decision_part_text_with_a_mention_token', put('decisions', 0, 'parts', 1, 'text', value='<@1> 做')),
    ('parts_without_anything_visible', lambda d, p: d.update(summary_parts=[said(' '), said('\n')])),
    ('too_many_parts', lambda d, p: d.update(summary_parts=[said('字')] * 61)),
    ('too_many_decision_parts', lambda d, p: d['decisions'][0].update(parts=[said('字')] * 17)),
    ('summary_text_too_long', lambda d, p: d.update(summary_parts=[said('字' * 2000), said('字' * 1001)])),
    ('padded_title', put('items', 0, 'title', value=' 整理需求 ')),
    ('control_character', put('items', 0, 'title', value='整理\x00需求')),
    ('unknown_change_action', put('items', 3, 'change', 'action', value='delete')),
    ('cancel_with_owner', lambda d, p: put('items', 3, 'change', 'owner_ref', value=p['leader'])(d, p)),
    ('reassign_without_owner', put('items', 3, 'change', 'action', value='reassign')),
    ('reopen_without_fresh_deadline', put('items', 3, 'change', 'action', value='reopen')),
    ('change_deadline_without_deadline', put('items', 3, 'change', 'action', value='change_deadline')),
    ('cancel_with_deadline', put('items', 3, 'change', 'deadline_local', value='2026-12-30 09:00')),
    ('change_kind_without_change', put('items', 3, 'change', value=None)),
    ('items_not_a_list', put('items', value={})), ('too_many_items', _too_many),
)


async def forged_or_malformed_output_is_refused_whole_and_the_good_one_passes(r, cand):
    env = await ended_meeting(r, standard_lines(), tasks=('既有任務',))
    snap = await asyncio.to_thread(build_snapshot, r.store, env.scope, env.grant, env.meeting_id, bot_user_ids=(_rig().BOT,))
    refs, _ = catalog_refs(r, env.scope)
    good, people = valid_output(snap.inputs.model_input(), refs['既有任務'])
    verdicts = {}
    for name, mutate in MUTATIONS:
        candidate = copy.deepcopy(good)
        mutate(candidate, people)
        try:
            validate_analysis(candidate, snap)
            verdicts[name] = 'accepted'
        except MeetingAnalysisError as exc:
            verdicts[name] = exc.code
    passes = validate_analysis(good, snap)
    s = _rig()
    # P57: persons come ONLY from person_ref parts (trusted ids bound by the backend); the wire round-trips exactly, with no plain
    # duplicate; a code-looking word inside TEXT is never matched, replaced or refused (the backend does not read prose)
    q = passes.questions[0] if len(passes.questions) == 1 else None            # valid_output carries ONE open question (P58)
    typed = (passes.contract_version == 3 and passes.decisions[0].status == 'decided' and q is not None and q.item_index == 0
             and [c.deadline_local for c in q.candidates] == ['2026-12-25 22:00', None] and passes.items[0].commitment == 'explicit'
             and passes.items[0].deadline_local == '2026-12-25 17:00'          # the candidate time never became the item's deadline
             and passes.summary_parts[1].person_id == s.LEADER and passes.summary_parts[3].person_id == s.MEMBER
             and passes.decisions[0].parts[0].person_id == s.OTHER and passes.decisions[0].parts[1].text == ' 提議的資料研究，先不做'
             and passes.summary == '會議由<@%s>主持，並請<@%s>整理需求。' % (s.LEADER, s.MEMBER)
             and passes.to_wire() == good and 'summary' not in passes.to_wire())
    wording = copy.deepcopy(good)
    wording['summary_parts'][0]['text'] = '會議 u2 說了 u1'
    untouched = validate_analysis(wording, snap).summary_parts[0].text == '會議 u2 說了 u1'
    old = {'contract_version': 1, 'summary': '舊摘要', 'decisions': [{'text': '舊決議', 'evidence': good['decisions'][0]['evidence']}],
           'items': [{k: v for k, v in good['items'][2].items() if k != 'commitment'}]}      # v1 items have no commitment
    legacy = validate_analysis(old, snap, legacy=True)
    legacy_ok = (legacy.contract_version == 1 and legacy.summary == '舊摘要' and legacy.summary_parts is None
                 and legacy.decisions[0].text == '舊決議' and legacy.decisions[0].parts is None and legacy.to_wire() == old
                 and validate_analysis(good, snap, legacy=True).to_wire() == good)
    try:
        validate_analysis(old, snap)
        strict_refuses_v1 = False
    except MeetingAnalysisError as exc:
        strict_refuses_v1 = exc.code == 'OUTPUT_INVALID'
    # the ISSUED P57 v2 object: understood only with legacy=True, exactly as issued (no commitment / status / questions), never in
    # production, never upgraded (commitment stays None) and never read as v3
    issued = {'contract_version': 2, 'summary_parts': good['summary_parts'],
              'decisions': [{'parts': good['decisions'][0]['parts'], 'evidence': good['decisions'][0]['evidence']}],
              'items': [{k: v for k, v in good['items'][2].items() if k != 'commitment'}]}
    old2 = validate_analysis(issued, snap, legacy=True)
    issued_ok = (old2.contract_version == 2 and old2.to_wire() == issued and old2.items[0].commitment is None and old2.questions == ()
                 and old2.decisions[0].status == 'decided' and old2.decisions[0].parts is not None)
    refused = {}
    for name, bad in (('v2_strict', None), ('v2_with_status', {**issued, 'decisions': [{**issued['decisions'][0], 'status': 'decided'}]}),
                      ('v2_with_questions', {**issued, 'open_questions': []}),
                      ('v2_item_with_commitment', {**issued, 'items': [good['items'][2]]}),
                      ('v3_missing_questions', {k: v for k, v in good.items() if k != 'open_questions'})):
        try:
            validate_analysis(issued if bad is None else bad, snap, legacy=bad is not None)
            refused[name] = 'accepted'
        except MeetingAnalysisError as exc:
            refused[name] = exc.code
    older_ok = issued_ok and set(refused.values()) == {'OUTPUT_INVALID'}
    ok = (all(v == 'OUTPUT_INVALID' for v in verdicts.values()) and len(passes.items) == 4 and typed and untouched and legacy_ok
          and strict_refuses_v1 and older_ok)
    return why(ok, {k: v for k, v in verdicts.items() if v != 'OUTPUT_INVALID'}, typed, untouched, legacy_ok, strict_refuses_v1, issued_ok, refused)


BAD_CANDIDATES = {
    'invents_items_the_model_never_returned': ('OUTPUT_NOT_FROM_MODEL', '''
from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA


async def analyze(inputs, adapter):
    await adapter.complete(instructions="x", data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
    line = inputs.lines[0]
    return {"contract_version": 1, "summary": "捏造", "decisions": [], "items": [{
        "kind": "propose_task", "title": "捏造任務", "owner_ref": None, "requested_by_ref": line.author_ref,
        "deadline_local": None, "task_ref": None, "change": None, "note": None,
        "evidence": [{"line": 1, "author_ref": line.author_ref}]}]}
'''),
    'never_calls_the_model': ('OUTPUT_NOT_FROM_MODEL', '''
async def analyze(inputs, adapter):
    return {"contract_version": 1, "summary": "沒有呼叫模型", "decisions": [], "items": []}
'''),
    'edits_the_model_output': ('OUTPUT_NOT_FROM_MODEL', '''
from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA


async def analyze(inputs, adapter):
    out = await adapter.complete(instructions="x", data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
    out["summary"] = "改過的摘要"
    return out
'''),
    'changes_the_model_input': ('ADAPTER_INVALID', '''
from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA


async def analyze(inputs, adapter):
    data = inputs.model_input()
    data["lines"] = data["lines"][:-1]
    return await adapter.complete(instructions="x", data=data, schema=ANALYSIS_SCHEMA)
'''),
    'loops_on_the_model': ('ADAPTER_BUDGET', '''
from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA


async def analyze(inputs, adapter):
    for _ in range(3):
        out = await adapter.complete(instructions="x", data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
    return out
'''),
    'raises_and_must_not_leak': ('CANDIDATE_FAILED', '''
async def analyze(inputs, adapter):
    raise ValueError("secret detail")
'''),
}


async def a_candidate_cannot_invent_edit_or_loop_and_errors_do_not_leak(r, cand):
    env = await ended_meeting(r, standard_lines())
    before, verdicts, leaked = counts(r), {}, False
    for name, (expected, source) in BAD_CANDIDATES.items():
        bad = loader.load_from_source(source)
        adapter = Scripted(lambda d: result(d, item(d, 'dismissed', (4,), note='不做')))
        try:
            await runtime(r, bad).analyze(env.scope, provider(env.grant), env.meeting_id, adapter)
            verdicts[name] = 'no error'
        except MeetingAnalysisError as exc:
            verdicts[name] = exc.code
            leaked = leaked or 'secret detail' in str(exc)
    ok = all(verdicts[n] == BAD_CANDIDATES[n][0] for n in BAD_CANDIDATES) and not leaked and counts(r) == before
    return why(ok, verdicts)


def loader_guard_and_fixed_loader_fail_closed(cand):
    bad = {
        'os': 'import os\nasync def analyze(inputs, adapter): return {}', 're': 'import re\nasync def analyze(inputs, adapter): return {}',
        'sqlite': 'import sqlite3\nasync def analyze(inputs, adapter): return {}',
        'storage': 'from team_storage import meetings\nasync def analyze(inputs, adapter): return {}',
        'task_stack': 'from meeting_ai import task_services\nasync def analyze(inputs, adapter): return {}',
        'provider_openai': 'import openai\nasync def analyze(inputs, adapter): return {}',
        'provider_anthropic': 'import anthropic\nasync def analyze(inputs, adapter): return {}',
        'open_call': 'async def analyze(inputs, adapter):\n    return open("x")',
        'sync_entry': 'def analyze(inputs, adapter): return {}', 'one_param': 'async def analyze(inputs): return {}',
        'extra_param': 'async def analyze(inputs, adapter, extra=None): return {}', 'no_entry': 'X = 1',
        'syntax': 'async def analyze(', 'import_error': 'raise RuntimeError("boom")\nasync def analyze(inputs, adapter): return {}',
    }
    verdicts = {}
    for name, source in bad.items():
        try:
            loader.load_from_source(source)
            verdicts[name] = 'loaded'
        except MeetingAnalysisError as exc:
            verdicts[name] = exc.code
    installed = (PACKAGE_DIR / 'summarize_meeting.py').exists()
    try:
        fixed = loader.load_fixed().module_name
    except MeetingAnalysisError as exc:
        fixed = exc.code
    sys_clean = installed or loader.CANDIDATE_MODULE not in sys.modules      # an injected candidate never stays installed
    try:
        loader.load_from_path(PACKAGE_DIR / 'not_summarize.py')
        wrong_name = 'loaded'
    except MeetingAnalysisError as exc:
        wrong_name = exc.code
    ok = (all(v == 'CANDIDATE_INVALID' for v in verdicts.values()) and loader.static_guard(REFERENCE_SOURCE) == []
          and fixed == (loader.CANDIDATE_MODULE if installed else 'CANDIDATE_MISSING') and sys_clean
          and wrong_name in ('CANDIDATE_INVALID', 'CANDIDATE_MISSING'))
    return why(ok, {k: v for k, v in verdicts.items() if v != 'CANDIDATE_INVALID'}, fixed, wrong_name)


async def runtime_is_opt_in_and_a_missing_candidate_fails_closed_before_any_read(r, cand):
    env = await ended_meeting(r, standard_lines())
    adapter = Scripted(lambda d: {})
    allow = provider(env.grant)
    off = await code_of(MeetingAnalysisRuntime(r.store, loader=lambda: cand).analyze(env.scope, allow, env.meeting_id, adapter))

    def missing():
        raise MeetingAnalysisError('CANDIDATE_MISSING')
    gone = await code_of(MeetingAnalysisRuntime(r.store, enabled=True, loader=missing).analyze(env.scope, allow, env.meeting_id, adapter))
    truthy = await code_of(MeetingAnalysisRuntime(r.store, enabled='yes', loader=lambda: cand).analyze(env.scope, allow, env.meeting_id, adapter))
    return why(off == truthy == 'NOT_ENABLED' and gone == 'CANDIDATE_MISSING' and not adapter.requests, off, gone, truthy)


async def acl_scope_source_and_state_failures_are_typed_and_never_reach_the_model(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines())
    adapter = Scripted(lambda d: {})
    two = user_scope(r.store, guild_id=s.GUILD, actor_id=s.LEADER, event_key='message:' + r.world.snowflake(),
                     source_ids=(r.world.source, s.source_of(s.CHANNEL_B)))
    other_source = user_scope(r.store, guild_id=s.GUILD, actor_id=s.LEADER, event_key='message:' + r.world.snowflake(),
                              source_ids=(s.source_of(s.CHANNEL_B),))

    def go(scope=None, grant=None, meeting=None):
        return code_of(runtime(r, cand).analyze(scope or env.scope, provider(grant or env.grant), meeting or env.meeting_id, adapter))
    got = {
        'denied': await go(grant=SourceAccessResult('deny', 'ACCESS_DENIED_USER')),
        'wrong_source_grant': await go(grant=SourceAccessResult('allow', None, (s.source_of(s.CHANNEL_B),))),
        'two_sources': await go(scope=two, grant=SourceAccessResult('allow', None, two.source_ids)),
        'other_source': await go(scope=other_source, grant=SourceAccessResult('allow', None, other_source.source_ids)),
        'unknown_meeting': await go(meeting='no-such-meeting'),
    }
    want = {'denied': 'ACCESS_DENIED_USER', 'wrong_source_grant': 'PERMISSION_UNVERIFIED', 'two_sources': 'INVALID_ARGUMENT',
            'other_source': 'NOT_FOUND', 'unknown_meeting': 'NOT_FOUND'}
    return why(got == want and not adapter.requests, got)


async def a_meeting_still_live_is_never_analysed(r, cand):
    s = _rig()
    await s.turn(r, 'a', [s.START])
    r.message(s.LEADER, '進行中的討論')
    adapter = Scripted(lambda d: {})
    scope = s.scope_for(r, r.world.snowflake())
    got = await code_of(runtime(r, cand).analyze(scope, provider(SourceAccessResult('allow', None, (r.world.source,))),
                                                 r.meetings()[-1]['id'], adapter))
    return why(got == 'INVALID_EVIDENCE' and not adapter.requests, got)


async def truncated_meetings_are_refused_whole(r, cand):
    env = await ended_meeting(r, standard_lines())
    adapter = Scripted(lambda d: {})
    got = await code_of(runtime(r, cand, limit=2).analyze(env.scope, provider(env.grant), env.meeting_id, adapter))
    return why(got == 'MEETING_TRUNCATED' and not adapter.requests, got)


async def a_source_that_changes_during_the_model_call_is_stale(r, cand):
    env = await ended_meeting(r, standard_lines())
    before = counts(r)
    got = await code_of(analyze(r, env, lambda d: result(d, item(d, 'dismissed', (4,), note='不做')), cand,
                                on_call=lambda: r.edit(env.ids[2], '被改過的內容')))
    return why(got == 'STALE_SNAPSHOT' and counts(r) == before, got)


async def an_empty_meeting_makes_no_model_call(r, cand):
    env = await ended_meeting(r, [])
    log = []
    done, adapter = await analyze(r, env, lambda d: {}, cand, authorize=provider(env.grant, log=log))
    # the no-call case still re-authorizes before returning: a loss between the two fetches rejects it too
    revoked = await code_of(analyze(r, env, lambda d: {}, cand,
                                    authorize=provider(env.grant, SourceAccessResult('deny', 'ACCESS_DENIED_USER'))))
    ok = (not adapter.requests and done.analysis.items == () and done.analysis.decisions == () and done.analysis.summary == ''
          and done.receipt.model_called is False and done.receipt.calls == () and len(log) == 2
          and revoked == 'ACCESS_DENIED_USER')
    return why(ok, done.receipt, len(log), revoked)


async def the_receipt_records_adapter_version_model_input_and_output_digests(r, cand):
    env = await ended_meeting(r, standard_lines())
    build = lambda d: result(d, item(d, 'dismissed', (4,), note='不做'))
    done, adapter = await analyze(r, env, build, cand, version='fake-model-7', retain_payloads=True)
    call = done.receipt.calls[0]
    request = adapter.requests[0]
    ok = (done.receipt.adapter_version == 'fake-model-7' and call.adapter_version == 'fake-model-7' and len(done.receipt.calls) == 1
          and call.output_digest == done.receipt.output_digest == wire_digest(done.analysis.to_wire())
          and len(call.input_digest) == 64 and request['data'] == done.snapshot.inputs.model_input()
          and request['schema'] == ANALYSIS_SCHEMA and done.receipt.snapshot_id == done.snapshot.snapshot_id and done.receipt.model_called)
    bad_versions = []
    for version in ('', 'x' * 65, None):
        try:
            RecordingAdapter(SimpleNamespace(version=version, complete=adapter.complete), done.snapshot.inputs)
            bad_versions.append(version)
        except MeetingAnalysisError:
            pass
    return why(ok and not bad_versions, call, bad_versions)


async def nothing_is_written_across_success_failure_and_replay(r, cand):
    env = await ended_meeting(r, standard_lines(), tasks=('既有任務',))
    refs, _ = catalog_refs(r, env.scope)
    before = counts(r)
    good = lambda d: valid_output(d, refs['既有任務'])[0]
    first, _ = await analyze(r, env, good, cand)
    second, _ = await analyze(r, env, good, cand)               # a retry/replay yields the identical analysis
    bad = await code_of(analyze(r, env, lambda d: {'contract_version': 1}, cand))
    ok = (first.analysis == second.analysis and first.receipt == second.receipt and bad == 'OUTPUT_INVALID'
          and counts(r) == before and r.side_effects()['meeting_inputs'] == 0)
    return why(ok, bad, {k: v for k, v in counts(r).items() if v != before[k]})


async def unauthorized_callers_cannot_probe_for_a_meeting_and_the_grant_is_checked_before_any_read(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines())
    reads = []
    real = r.store.connection

    def spy(*a, **k):
        reads.append(1)
        return real(*a, **k)

    async def snap(grant, meeting='no-such-meeting'):
        return await code_of(asyncio.to_thread(build_snapshot, r.store, env.scope, grant, meeting))
    other = SourceAccessResult('allow', None, (s.source_of(s.CHANNEL_B),))
    with mock.patch.object(r.store, 'connection', spy):
        denied = [await snap(SourceAccessResult('deny', 'ACCESS_DENIED_USER'), m) for m in ('no-such-meeting', env.meeting_id)]
        wrong = [await snap(other, m) for m in ('no-such-meeting', env.meeting_id)]
        typed = [await snap(None), await snap('allow'), await snap({'decision': 'allow'})]
        no_read = not reads                       # nothing was read for any of the unauthorized / malformed calls
    granted_unknown = await snap(env.grant)
    ok = (denied == ['ACCESS_DENIED_USER'] * 2 and wrong == ['PERMISSION_UNVERIFIED'] * 2 and typed == ['INVALID_ARGUMENT'] * 3
          and no_read and granted_unknown == 'NOT_FOUND')
    return why(ok, denied, wrong, typed, len(reads), granted_unknown)


async def the_snapshot_is_bound_to_actor_team_bot_policy_and_must_be_fresh(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines())
    bots = (s.BOT,)
    snap = await asyncio.to_thread(build_snapshot, r.store, env.scope, env.grant, env.meeting_id, bot_user_ids=bots)
    member_scope = s.scope_for(r, r.world.snowflake(), author=s.MEMBER)

    def fresh(scope=env.scope, **kw):
        return code_of(asyncio.to_thread(require_current, r.store, scope, env.grant, snap, **{'bot_user_ids': bots, **kw}))
    same = await asyncio.to_thread(require_current, r.store, env.scope, env.grant, snap, bot_user_ids=bots)
    member_snap = await asyncio.to_thread(build_snapshot, r.store, member_scope, env.grant, env.meeting_id, bot_user_ids=bots)
    got = {'bot_policy_dropped': await fresh(bot_user_ids=()), 'bot_policy_changed': await fresh(bot_user_ids=bots + (s.MEMBER,)),
           'other_actor': await fresh(member_scope)}
    ok = (same.snapshot_id == snap.snapshot_id and set(got.values()) == {'STALE_SNAPSHOT'}
          and member_snap.snapshot_id != snap.snapshot_id and snap.actor_id == s.LEADER and member_snap.actor_id == s.MEMBER
          and snap.team_id == member_snap.team_id == env.scope.team_id)
    return why(ok, got)


async def live_authorization_is_refetched_after_the_model_call_and_any_loss_in_flight_rejects(r, cand):
    s = _rig()
    env = await ended_meeting(r, standard_lines())
    before = counts(r)
    build = lambda d: result(d, item(d, 'dismissed', (4,), note='不做'))
    log, real_log = [], []
    done, _ = await analyze(r, env, build, cand, authorize=provider(env.grant, log=log))
    done_real, _ = await analyze(r, env, build, cand, authorize=acl_provider(r, s.Access(), s.LEADER, real_log))
    refetched = (len(log) == len(real_log) == 2 and all(l == tuple(env.scope.source_ids) for l in log + real_log)
                 and [i.kind for i in done.analysis.items] == [i.kind for i in done_real.analysis.items] == ['dismissed'])
    got = {}
    for name, attribute, value in (('actor_lost', 'user', False), ('bot_lost', 'bot', False), ('actor_unverifiable', 'user', None),
                                   ('bot_unverifiable', 'bot', None)):
        access = s.Access()
        got[name] = await code_of(analyze(r, env, build, cand, authorize=acl_provider(r, access, s.LEADER),
                                          on_call=lambda a=access, n=attribute, v=value: setattr(a, n, v)))
    allow, deny = env.grant, SourceAccessResult('deny', 'ACCESS_DENIED_USER')
    for name, results in (('revoked_after_model', (allow, deny)), ('provider_error_after_model', (allow, RuntimeError('x'))),
                          ('provider_wrong_type_after_model', (allow, 'allow')),
                          ('other_source_after_model', (allow, SourceAccessResult('allow', None, (s.source_of(s.CHANNEL_B),)))),
                          ('provider_error_first', (RuntimeError('x'),)), ('provider_wrong_type_first', (None,))):
        got[name] = await code_of(analyze(r, env, build, cand, authorize=provider(*results)))
    sync = Scripted(build)
    got['sync_provider'] = await code_of(runtime(r, cand).analyze(env.scope, lambda sources: env.grant, env.meeting_id, sync))
    got['not_callable'] = await code_of(runtime(r, cand).analyze(env.scope, env.grant, env.meeting_id, sync))
    want = {'actor_lost': 'ACCESS_DENIED_USER', 'bot_lost': 'SOURCE_UNAVAILABLE_BOT', 'actor_unverifiable': 'PERMISSION_UNVERIFIED',
            'bot_unverifiable': 'PERMISSION_UNVERIFIED', 'revoked_after_model': 'ACCESS_DENIED_USER',
            'provider_error_after_model': 'ACCESS_UNVERIFIED', 'provider_wrong_type_after_model': 'ACCESS_UNVERIFIED',
            'other_source_after_model': 'PERMISSION_UNVERIFIED', 'provider_error_first': 'ACCESS_UNVERIFIED',
            'provider_wrong_type_first': 'ACCESS_UNVERIFIED', 'sync_provider': 'ACCESS_UNVERIFIED', 'not_callable': 'ACCESS_UNVERIFIED'}
    return why(refetched and got == want and not sync.requests and counts(r) == before, refetched, got)


def static_contract_is_structural_not_linguistic_not_discoverable_and_write_free(cand=None):
    files = {n: (PACKAGE_DIR / (n + '.py')).read_text(encoding='utf-8') for n in ('contract', 'adapter', 'snapshot', 'loader', 'runtime')}
    imported, re_uses = {}, 0
    for name, text in files.items():
        modules = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                modules |= {a.name.split('.')[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules.add(node.module.split('.')[0])
        imported[name] = modules
        re_uses += text.count('re.compile(') + text.count('re.search(') + text.count('re.match(') + text.count('re.sub(') + text.count('re.findall(')
    forbidden = {'difflib', 'fnmatch', 'unicodedata', 'opencc', 'jieba', 'nltk', 'spacy', 'openai', 'anthropic', 'httpx', 'requests',
                 'aiohttp', 'urllib', 'socket', 'subprocess', 'os', 'sqlite3', 'sqlite_api'}
    re_users = [n for n, m in imported.items() if 're' in m]
    writes = [n for n, t in files.items() if any(k in t for k in ('INSERT ', 'UPDATE ', 'DELETE ', 'connection(write=True)', 'store.insert'))]
    contract = files['contract']
    mention_only = re_uses == 1 and "re.compile(r'<@!?([1-9][0-9]{0,19})>')" in contract
    hidden_from = ('ask_channel', 'tools', 'tool_registry', 'tool_extensions', 'tool_context', 'task_services', 'meeting_runtime',
                   'tool_loop', 'conversation_context', 'ptc')
    # 'summarize_meeting' is only a RESERVED backend name in tool_extensions (it blocks collisions); no chat-facing module may
    # import or name the package, and none but that reserved set may mention the tool name.
    leaked = [n for n in hidden_from
              if 'meeting_tools' in (PACKAGE_DIR.parent / (n + '.py')).read_text(encoding='utf-8')
              or (n != 'tool_extensions' and 'summarize_meeting' in (PACKAGE_DIR.parent / (n + '.py')).read_text(encoding='utf-8'))]
    package_exports = (PACKAGE_DIR / '__init__.py').read_text(encoding='utf-8')
    no_tool_export = 'ToolModule' not in package_exports and 'TOOL =' not in package_exports
    ok = (not any(m & forbidden for m in imported.values()) and re_users == ['contract'] and mention_only and not writes
          and not leaked and no_tool_export)
    return why(ok, {n: sorted(m & forbidden) for n, m in imported.items() if m & forbidden}, re_users, re_uses, writes, leaked)


# ------------------------------------------------------------------------------------------------ driver

SCENARIOS = (
    ('static_structural_not_linguistic_not_discoverable_write_free', None, static_contract_is_structural_not_linguistic_not_discoverable_and_write_free),
    ('schema_kinds_and_example_agree', None, contract_schema_kinds_and_example_agree),
    ('loader_guard_and_fixed_loader_fail_closed', None, loader_guard_and_fixed_loader_fail_closed),
    ('snapshot_binds_real_lines_authors_mentions_time_catalog', 'rig', snapshot_binds_real_lines_authors_mentions_time_and_catalog),
    ('opposite_structured_results_same_input', 'rig', same_input_opposite_structured_results_are_both_taken_as_is),
    ('commitment_status_questions_opposite_outputs_no_backend_choice', 'rig', commitment_status_and_questions_are_the_models_and_the_backend_never_picks_a_candidate),
    ('every_kind_validates_with_trusted_ids_and_pins', 'rig', every_kind_validates_with_trusted_ids_pins_and_no_writes),
    ('forged_or_malformed_output_refused_whole', 'rig', forged_or_malformed_output_is_refused_whole_and_the_good_one_passes),
    ('candidate_cannot_invent_edit_or_loop', 'rig', a_candidate_cannot_invent_edit_or_loop_and_errors_do_not_leak),
    ('runtime_opt_in_and_missing_candidate_fails_closed', 'rig', runtime_is_opt_in_and_a_missing_candidate_fails_closed_before_any_read),
    ('acl_scope_source_failures_typed', 'rig', acl_scope_source_and_state_failures_are_typed_and_never_reach_the_model),
    ('live_meeting_never_analysed', 'rig', a_meeting_still_live_is_never_analysed),
    ('truncated_meeting_refused', 'rig', truncated_meetings_are_refused_whole),
    ('stale_snapshot_refused', 'rig', a_source_that_changes_during_the_model_call_is_stale),
    ('unauthorized_cannot_probe_and_grant_checked_before_read', 'rig', unauthorized_callers_cannot_probe_for_a_meeting_and_the_grant_is_checked_before_any_read),
    ('snapshot_bound_to_actor_team_bot_policy', 'rig', the_snapshot_is_bound_to_actor_team_bot_policy_and_must_be_fresh),
    ('live_authorization_refetched_after_model_loss_rejects', 'rig', live_authorization_is_refetched_after_the_model_call_and_any_loss_in_flight_rejects),
    ('empty_meeting_no_model_call', 'rig', an_empty_meeting_makes_no_model_call),
    ('receipt_records_version_input_output', 'rig', the_receipt_records_adapter_version_model_input_and_output_digests),
    ('no_writes_and_replay_is_identical', 'rig', nothing_is_written_across_success_failure_and_replay),
)


async def walkthrough(root, candidate):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    for index, (name, mode, scenario) in enumerate(SCENARIOS):
        try:
            if mode is None:
                outcome = scenario(candidate)
            else:
                rig = _rig().MeetingRig(Path(root) / f'w{index}')
                with rig.patches():
                    outcome = await scenario(rig, candidate)
            record(name, outcome)
        except Exception as exc:                                   # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description='P28-A offline acceptance for the TOOL03 shared base / candidate file.')
    parser.add_argument('--candidate', help='path to meeting_ai/meeting_tools/summarize_meeting.py (default: built-in reference)')
    args = parser.parse_args(argv)
    try:
        candidate = loader.load_from_path(args.candidate) if args.candidate else loader.load_from_source(REFERENCE_SOURCE, origin='<reference>')
    except MeetingAnalysisError as exc:
        print('FAIL candidate_loads ' + json.dumps({'error': str(exc)}, ensure_ascii=True))
        print(json.dumps({'passed': False, 'checks': 0, 'candidate': args.candidate or 'reference'}))
        return 1
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root, candidate))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks), 'candidate': args.candidate or 'reference'}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
