"""Offline checks for P28 TOOL03 (the durable post-meeting summary).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_meeting_summary

Drives the REAL P27 ``end`` path (``ask_channel._answer_request``) so the job is queued by the real hook, then the REAL worker
pipeline (``meeting_summary.run_one``) on a temporary SQLite DB with the real tables, ``task_origin.commit_assignment``,
``task_proposals.commit_proposal``, ``queue_source_summary`` and the outbox authority. Only the edges are fakes: the "model" is a
scripted structured-output adapter (it sees the same ``data`` the real model would and returns the schema object), the teammate's
``summarize_meeting`` is a tiny stand-in loaded through the fixed static guard (the real file is never read or copied), Discord is a
boolean permission probe + a member table. No network, no key, no real DB, no live model call. Exit code 0 only if every check passes.
"""
import asyncio
import inspect
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import meeting_questions, pending_clarification as pc
from team_storage import meeting_summary_jobs as jobs
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.tool_operations import ExecutionScope
from . import meeting_runtime, meeting_summary, meeting_summary_adapter as adapter_mod, meeting_summary_render as render
from .check_task_foundation import BOT
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_semantic import why
from .check_text_meeting import END, MEMBER, OTHER, START, MeetingRig, turn
from .meeting_tools.contract import ANALYSIS_SCHEMA, Part
from .meeting_tools.loader import load_fixed, load_from_source
from .task_resolution import Member

# the stand-in for the teammate's file: it only forwards the trusted data + schema to the injected adapter
CANDIDATE = '''from __future__ import annotations
from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA


async def analyze(inputs, adapter):
    return await adapter.complete(instructions="analyze the meeting", data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
'''
DESIGN = '完成設計稿'


def mk(kind, evidence, **kw):
    base = {'kind': kind, 'title': None, 'owner_ref': None, 'requested_by_ref': None, 'deadline_local': None, 'task_ref': None,
            'change': None, 'note': None, 'evidence': evidence,
            'commitment': {'assign': 'explicit', 'propose_task': 'unclear'}.get(kind)}       # P58: the MODEL's classification
    return {**base, **kw}


class Scripted:
    """The injected adapter: ``build(data) -> structured object``; counts calls; may raise to model a provider failure."""
    version = 'scripted-1'

    def __init__(self, build):
        self.build, self.calls = build, 0

    async def complete(self, *, instructions, data, schema):
        self.calls += 1
        assert schema == ANALYSIS_SCHEMA and data['trust'] == 'untrusted_reference_only'
        return self.build(data)


def parts_of(value):
    """v2 prose: a plain string is ONE text part; a list is taken as ready-made parts."""
    return [{'text': value, 'person_ref': None}] if isinstance(value, str) else list(value)


def plan_of(plan, summary='摘要 @everyone **粗體**'):
    """The scripted model answers in the PRODUCTION contract (v3: parts, status, commitment, open questions). ``plan`` returns
    ``(decisions, items)`` or ``(decisions, items, questions)``; a decision is ``{'text'|'parts', 'evidence'[, 'status']}`` (status
    defaults to 'decided'), a question is already a wire object."""
    def build(data):
        assert data['contract_version'] == 3
        people = {p['label']: p['ref'] for p in data['people']}
        def P(uid): return people['<@%s>' % uid]
        def E(n): return {'line': n, 'author_ref': data['lines'][n - 1]['author_ref']}
        got = plan(P, E)
        decisions, items, questions = got[0], got[1], (got[2] if len(got) > 2 else [])
        shown = summary(P) if callable(summary) else summary
        return {'contract_version': 3, 'summary_parts': parts_of(shown),
                'decisions': [{'parts': d['parts'] if 'parts' in d else parts_of(d['text']), 'status': d.get('status', 'decided'),
                               'evidence': d['evidence']} for d in decisions],
                'open_questions': questions, 'items': items}
    return build


def services(r, build, *, deny=(), absent=()):
    async def authorize(member, sources):
        if str(member) in deny:
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        return SourceAccessResult('allow', None, tuple(sources))

    async def member(uid):
        return None if str(uid) in absent else Member(str(uid), 'u' + str(uid), 'u' + str(uid), None, 'active', False)
    adapter = Scripted(build)
    return meeting_summary.Services(authorize, member, adapter, BOT, GUILD, loader=lambda: load_from_source(CANDIDATE)), adapter


async def ended(r, lines, *, live=True):
    """Start, post the human lines, end (the live path, flagged by the trusted app). -> (start, end, line message ids)."""
    s = await turn(r, '開始', [START])
    mids = [r.message(author, text) for author, text in lines]
    with mock.patch.object(adapter_mod, 'live_activation', lambda env=None: live):
        e = await turn(r, '結束', [END], extra={'meeting_summary': True})
    return s, e, mids


def job(r):
    rows = r.w.rows('SELECT * FROM meeting_summary_jobs')
    return rows[0] if rows else {}


def deliveries(r):
    # the public post is purpose 'summary' (one per meeting); the private notices are 'leader_report' DMs WITHOUT a meeting_id
    return r.w.rows("SELECT d.id,d.transport_kind,a.destination_kind,a.destination_id,a.content,a.purpose,a.meeting_id FROM deliveries d "
                    "JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose IN ('summary','leader_report') ORDER BY d.created_at,d.id")


def claimed(r, delivery_id):
    """What the outbox's claim says now: a lease (truthy) or nothing (a stale / stopped delivery is never claimable)."""
    try:
        return r.store.claim_delivery(delivery_id)
    except StorageError:
        return None


def delete_line(r, mid):
    """A message delete as the ingest records it: the row is soft-deleted and the source's history version moves."""
    with r.store.connection(write=True) as c:
        c.execute('UPDATE messages SET deleted_at=? WHERE message_id=?', (r.store.now(), int(mid)))
        r.store.invalidate_source_answers(c, r.world.source)


def public(r):
    return [d for d in deliveries(r) if d['destination_kind'] == 'channel']


def private(r):
    return [d for d in deliveries(r) if d['destination_kind'] == 'dm']


def counts(r):
    return {t: r.w.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n'] for t in ('tasks', 'task_proposals', 'meeting_summary_jobs')}


ASSIGN_LINE = (LEADER, f'<@{MEMBER}> 請在 2026-12-20 17:00 前{DESIGN}')
PROPOSE_LINE = (OTHER, '也許可以研究資料來源')
NEGATIVE_LINE = (LEADER, '報表不用做了')


def standard(P, E):
    return ([{'text': '決議：設計稿優先', 'evidence': [E(1)]}],
            [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00'),
             mk('propose_task', [E(2)], title='研究資料來源', note='主責與期限未定'),
             mk('dismissed', [E(3)], requested_by_ref=P(LEADER), note='明確不做')])


# ------------------------------------------------------------------------------------------------ scenarios

async def happy_path_creates_one_task_one_proposal_one_post_and_never_repeats(r):
    s, e, mids = await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    queued = job(r)
    meeting_before = r.w.rows('SELECT state,version FROM meetings')[0]
    # P57 receipt: separate short start / end lines in team local time (no raw instant), and the queued promise only when queued
    ack_ok = ('已排入背景整理' in e.text and '開始：' in e.text and '結束：' in e.text and '000Z' not in e.text and '尚未整理' not in e.text
              and '已在這個頻道開始文字會議' in s.text and '開始：' in s.text and '結束：' not in s.text and '000Z' not in s.text
              and queued.get('state') == 'queued' and queued.get('leader_user_id') == LEADER
              and queued.get('attempts') == 0 and meeting_before['state'] == 'ended')
    svc, adapter = services(r, plan_of(standard))
    first = await meeting_summary.run_one(r.store, svc)
    tasks, props, posts = r.tasks(), r.w.rows('SELECT * FROM task_proposals'), public(r)
    done = job(r)
    ok_rows = (first.get('state') == 'completed' and len(tasks) == 1 and tasks[0]['owner_user_id'] == MEMBER and tasks[0]['title'] == DESIGN
               and tasks[0]['activation_state'] == 'active' and tasks[0]['assigned_by'] == LEADER and tasks[0]['due_at'].startswith('2026-12-20T09:00'))
    ok_prop = (len(props) == 1 and props[0]['proposed_by'] == OTHER and props[0]['state'] == 'needs_clarification'
               and props[0]['meeting_id'] == done['meeting_id'] and props[0]['title'] == '研究資料來源')
    text = posts[0]['content'] if posts else ''
    ok_post = (len(posts) == 1 and DESIGN in text and '研究資料來源' in text and 'discord.com/channels' not in text and 'http' not in text and '依據' not in text
               and '報表' not in text and '@everyone' not in text and '<@everyone>' not in text and '權限' not in text and not private(r))
    # the ledger is the ONLY authority: the meeting row is untouched (state AND version) by the whole run
    ok_job = (done['state'] == 'completed' and done['delivery_id'] == posts[0]['id'] and done['attempts'] == 1 and adapter.calls == 1
              and r.w.rows('SELECT state,version FROM meetings')[0] == meeting_before and posts[0]['purpose'] == 'summary'
              and posts[0]['meeting_id'] == done['meeting_id'])
    claim = r.store.claim_delivery(posts[0]['id']) if posts else None
    again = await meeting_summary.run_one(r.store, services(r, plan_of(standard))[0])
    # P57-B: the post prints no link, but the evidence stays persisted (the stale-source check still reads it)
    ok_evidence = str(mids[0]) in {str(x['message_id']) for x in r.w.rows('SELECT message_id FROM source_refs')}
    ok_once = (again == {'idle': True} and len(r.tasks()) == 1 and len(public(r)) == 1 and counts(r)['task_proposals'] == 1
               and ok_evidence)
    return why(ack_ok and ok_rows and ok_prop and ok_post and ok_job and bool(claim) and ok_once, e.text, first, counts(r), text[:300])


async def explicit_assign_by_a_non_leader_is_only_a_proposal(r):
    await ended(r, [(MEMBER, f'<@{OTHER}> 請在 2026-12-20 17:00 前整理資料')])
    def plan(P, E):
        return [], [mk('assign', [E(1)], title='整理資料', owner_ref=P(OTHER), requested_by_ref=P(MEMBER), deadline_local='2026-12-20 17:00')]
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan))[0])
    props = r.w.rows('SELECT proposed_by,state FROM task_proposals')
    return why(out.get('state') == 'completed' and not r.tasks() and len(props) == 1 and props[0]['proposed_by'] == MEMBER,
               out, counts(r), props)


async def two_candidates_under_one_origin_message_ask_instead_of_guessing(r):
    await ended(r, [ASSIGN_LINE])
    def plan(P, E):
        return [], [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00'),
                    mk('propose_task', [E(1)], title='另一件事')]
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan))[0])
    text = (public(r) or [{'content': ''}])[0]['content']
    return why(out.get('state') == 'completed' and not r.tasks() and counts(r)['task_proposals'] == 0 and '同一則訊息' in text, out, counts(r), text[:200])


async def an_owner_without_source_access_pauses_the_task_and_only_the_leader_is_told(r):
    await ended(r, [ASSIGN_LINE])
    def plan(P, E):
        return [], [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00')]
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan), deny=(MEMBER,))[0])
    task = (r.tasks() or [{}])[0]
    pub, dm = public(r), private(r)
    claim = r.store.claim_delivery(dm[0]['id']) if dm else None
    return why(out.get('state') == 'completed' and task.get('activation_state') == 'awaiting_leader_decision'
               and task.get('activation_reason') == 'ACCESS_DENIED_USER' and len(pub) == 1 and len(dm) == 1 and dm[0]['destination_id'] == LEADER
               and '暫停' in dm[0]['content'] and f'<@{MEMBER}>' in dm[0]['content'] and bool(claim)
               and not any(w in pub[0]['content'] for w in ('權限', '存取', '拒絕', '暫停', '風險', '啟用', '提醒', '保留'))
               and DESIGN in pub[0]['content'] and '待組長確認' in pub[0]['content'] and dm[0]['purpose'] == 'leader_report'
               and not dm[0]['meeting_id'] and pub[0]['purpose'] == 'summary',
               out, task, [d['content'][:80] for d in deliveries(r)])


async def a_delete_anywhere_in_the_source_stops_the_unsent_post_and_notice(r):
    """The blocker: an UNCITED line (here the dismissed one) deleted after the commit and before the send."""
    _, _, mids = await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    def plan(P, E):
        return standard(P, E)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan), deny=(MEMBER,))[0])
    pub, dm = public(r), private(r)
    delete_line(r, mids[2])
    stopped = [claimed(r, d['id']) for d in (pub + dm)]
    return why(out.get('state') == 'completed' and len(pub) == 1 and len(dm) == 1 and not any(stopped), out, stopped)


async def an_append_or_a_still_current_source_keeps_the_post_deliverable(r):
    _, _, mids = await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    await meeting_summary.run_one(r.store, services(r, plan_of(standard))[0])
    r.message(OTHER, '之後的新訊息')                              # an ordinary append never moves the history version
    claim = claimed(r, public(r)[0]['id'])
    return why(bool(claim), claim)


async def an_earlier_meeting_post_without_a_sealed_version_keeps_its_old_checks(r):
    from team_storage.evidence import ProjectSnapshot
    from team_storage.tool_operations import user_scope
    s, e, _ = await ended(r, [ASSIGN_LINE], live=False)
    version = r.w.rows('SELECT history_version FROM sources WHERE id=?', r.world.source)[0]['history_version']
    scope = user_scope(r.store, guild_id=GUILD, actor_id=LEADER, event_key='message:' + e.mid, source_ids=(r.world.source,))
    queued = r.store.queue_source_summary(scope, 'legacy post', snapshot=ProjectSnapshot(scope.team_id, ((r.world.source, version),)),
                                          meeting_id=r.meetings()[0]['id'])
    with r.store.connection(write=True) as c:
        r.store.invalidate_source_answers(c, r.world.source)     # a delete does NOT stop a post that never sealed a version
    return why(bool(claimed(r, queued['delivery_id'])), queued)


async def a_deadline_that_passes_before_the_commit_never_becomes_a_task(r):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    await ended(r, [ASSIGN_LINE])
    soon = (datetime.fromisoformat(r.store.now().replace('Z', '+00:00')) + timedelta(minutes=2)).astimezone(ZoneInfo('Asia/Taipei'))
    def plan(P, E):
        return [], [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER),
                       deadline_local=soon.strftime('%Y-%m-%d %H:%M'))]
    svc, _ = services(r, plan_of(plan))
    inner = svc.member
    async def slow(uid):
        r.world.clock.advance(minutes=4)                          # time passes between the checks and the commit
        return await inner(uid)
    svc.member = slow
    out = await meeting_summary.run_one(r.store, svc)
    props = r.w.rows('SELECT proposed_due_at,state FROM task_proposals')
    return why(out.get('state') == 'completed' and not r.tasks() and len(props) == 1 and props[0]['proposed_due_at'] is None,
               out, props)


async def an_existing_proposal_is_reported_as_it_really_is_and_never_edited(r):
    _, _, mids = await ended(r, [PROPOSE_LINE])
    def first(P, E):
        return [], [mk('propose_task', [E(1)], title='原本的標題')]
    await meeting_summary.run_one(r.store, services(r, plan_of(first))[0])
    before = r.w.rows('SELECT * FROM task_proposals')
    # the SAME origin message is written again under a different model wording: the stored proposal is reported, never edited
    prep = await asyncio.to_thread(meeting_summary._prepare, r.store, services(r, plan_of(first))[0], job(r))
    with r.store.connection(write=True) as c:
        outcome = meeting_summary._write(r.store, c, SimpleNamespace(
            prep=prep, snapshot=SimpleNamespace(history_version=r.w.rows('SELECT history_version FROM sources')[0]['history_version']),
            eids={1: r.w.rows('SELECT id FROM source_refs')[0]['id']}),
            SimpleNamespace(index=0, route='proposal', owner_id=None, due_at=None, slot=None,
                            item=SimpleNamespace(title='另一個說法', evidence=[SimpleNamespace(line=1)]),
                            primary=SimpleNamespace(line=1, message_id=mids[0], author_id=OTHER)))
    after = r.w.rows('SELECT * FROM task_proposals')
    return why(outcome['state'] == 'existing_proposal' and outcome['p_title'] == '原本的標題' and before == after and len(after) == 1,
               outcome, after)


async def the_fixed_installed_module_runs_through_the_pipeline_or_its_absence_fails_closed(r):
    """The production loader (``load_fixed``: ``meeting_ai/meeting_tools/summarize_meeting.py``) with the injected structured adapter.
    Installed: the real module completes the same pipeline. Absent: the job fails closed (nothing written, nothing public, one
    private notice) and the model adapter is never called. The other scenarios inject a stand-in and do not depend on either state."""
    await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    svc, adapter = services(r, plan_of(standard))
    svc.loader = load_fixed
    installed = adapter_mod.candidate_installed()
    out = await meeting_summary.run_one(r.store, svc)
    if installed:
        return why(out.get('state') == 'completed' and adapter.calls >= 1 and len(r.tasks()) == 1 and counts(r)['task_proposals'] == 1
                   and len(public(r)) == 1, out, adapter.calls, counts(r))
    dm = private(r)
    return why(out.get('state') == 'failed' and out.get('code') == 'CANDIDATE_MISSING' and adapter.calls == 0 and not r.tasks()
               and counts(r)['task_proposals'] == 0 and not public(r) and len(dm) == 1 and dm[0]['destination_id'] == LEADER
               and job(r)['state'] == 'failed' and job(r)['last_error_code'] == 'CANDIDATE_MISSING', out, counts(r), job(r))


async def an_owner_who_is_not_a_present_human_member_never_gets_a_task(r):
    await ended(r, [ASSIGN_LINE])
    def plan(P, E):
        return [], [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00')]
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan), absent=(MEMBER,))[0])
    return why(out.get('state') == 'completed' and not r.tasks() and counts(r)['task_proposals'] == 1, out, counts(r))


async def a_leader_change_stops_the_job_before_any_model_call(r):
    await ended(r, [ASSIGN_LINE])
    r.store.configure_team(GUILD, MEMBER)
    svc, adapter = services(r, plan_of(standard))
    out = await meeting_summary.run_one(r.store, svc)
    return why(out.get('state') == 'stopped' and out.get('code') == 'LEADER_CHANGED' and adapter.calls == 0 and not r.tasks()
               and not deliveries(r) and job(r)['state'] == 'stopped', out, job(r))


async def an_edit_during_analysis_writes_nothing_and_the_job_retries(r):
    _, _, mids = await ended(r, [ASSIGN_LINE, PROPOSE_LINE])
    inner = plan_of(standard)
    def build(data):
        with r.store.connection(write=True) as c:               # the cited message is edited while the model "thinks"
            c.execute('UPDATE messages SET content=?,edited_at=? WHERE message_id=?', ('改了', r.store.now(), int(mids[0])))
        return inner(data)
    out = await meeting_summary.run_one(r.store, services(r, build)[0])
    return why(out.get('state') == 'retry_pending' and counts(r)['tasks'] == 0 and counts(r)['task_proposals'] == 0 and not deliveries(r)
               and job(r)['attempts'] == 1, out, counts(r), job(r).get('last_error_code'))


async def failures_back_off_retry_and_end_in_one_private_notice(r):
    await ended(r, [ASSIGN_LINE])
    def boom(data):
        raise RuntimeError('provider says secret-provider-text')
    svc, adapter = services(r, boom)
    one = await meeting_summary.run_one(r.store, svc)
    idle = await meeting_summary.run_one(r.store, svc)                  # still inside the 60 s backoff
    r.world.clock.advance(minutes=2)
    two = await meeting_summary.run_one(r.store, svc)
    r.world.clock.advance(minutes=6)
    three = await meeting_summary.run_one(r.store, svc)
    after = await meeting_summary.run_one(r.store, svc)
    row, dm = job(r), private(r)
    return why([one['state'], idle, two['state'], three['state'], after] == ['retry_pending', {'idle': True}, 'retry_pending', 'failed', {'idle': True}]
               and row['state'] == 'failed' and row['attempts'] == 3 and adapter.calls == 3 and not r.tasks() and not public(r)
               and len(dm) == 1 and dm[0]['destination_id'] == LEADER and '會議整理未完成' in dm[0]['content']
               and 'secret-provider-text' not in dm[0]['content'] and 'secret-provider-text' not in json.dumps([one, two, three])
               and r.w.rows('SELECT state FROM meetings')[0]['state'] == 'ended' and dm[0]['purpose'] == 'leader_report'
               and not dm[0]['meeting_id'] and claimed(r, dm[0]['id']), [one, idle, two, three, after], row)


async def a_crashed_worker_is_recovered_after_its_lease_expires(r):
    await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    first = jobs.claim(r.store)                                          # a worker that claimed and died
    same = jobs.claim(r.store)                                           # nobody else can take it while the lease holds
    r.world.clock.advance(seconds=jobs.LEASE_SECONDS + 5)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(standard))[0])
    return why(first['phase'] == 'run' and same is None and out.get('state') == 'completed' and job(r)['attempts'] == 2 and len(r.tasks()) == 1,
               first['phase'], same, out, job(r))


async def nothing_is_queued_when_the_feature_is_unavailable_and_old_meetings_are_never_swept(r):
    _, e, _ = await ended(r, [ASSIGN_LINE], live=False)
    svc, adapter = services(r, plan_of(standard))
    out = await meeting_summary.run_one(r.store, svc)
    with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'k', 'VOICE_BOT_TOKEN': 't'}), mock.patch.object(adapter_mod, 'candidate_installed', lambda: False):
        absent = adapter_mod.live_activation()
    with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'k', 'VOICE_BOT_TOKEN': 't'}), mock.patch.object(adapter_mod, 'candidate_installed', lambda: True):
        present = adapter_mod.live_activation()
        killed = adapter_mod.live_activation({**os.environ, 'MEETING_SUMMARY_DISABLED': '1'})
    return why('尚未整理摘要或建立任務' in e.text and '這次沒有排入背景整理' in e.text and '已排入' not in e.text and '開始：' in e.text
               and '結束：' in e.text and counts(r)['meeting_summary_jobs'] == 0 and out == {'idle': True}
               and adapter.calls == 0 and absent is False and present is True and killed is False, e.text, out)


async def the_end_reply_stays_truthful_when_replayed(r):
    s, e, _ = await ended(r, [ASSIGN_LINE])
    with mock.patch.object(adapter_mod, 'live_activation', lambda env=None: True):
        again = await turn(r, '結束', [END], mid=e.mid, post=False, ack=False, advance=False, extra={'meeting_summary': True})
    return why(again.text == e.text and counts(r)['meeting_summary_jobs'] == 1, again.text, e.text)


async def an_edit_after_queueing_stops_the_post_before_it_is_sent(r):
    _, _, mids = await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    await meeting_summary.run_one(r.store, services(r, plan_of(standard))[0])
    post = public(r)[0]
    with r.store.connection(write=True) as c:
        c.execute('UPDATE messages SET content=?,edited_at=? WHERE message_id=?', ('改了', r.store.now(), int(mids[0])))
    try:
        claim = r.store.claim_delivery(post['id'])
    except StorageError:
        claim = None
    return why(not claim, claim)


def rendering_is_inert_bounded_and_backend_authored():
    clock = SimpleNamespace(format=lambda v: str(v))
    entries = [{'title': '<@everyone> @here **x**', 'owner': MEMBER, 'due': '2026-12-20T09:00:00.000Z', 'lines': [1, 2, 3, 4]} for _ in range(900)]
    text = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary='<@&1> @everyone\n`code`', decisions=[('x', [1])] * 200,
                         formal=entries, pending=[], existing=[], changes=[], clarify=[])
    small = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary='s', decisions=[], formal=[], pending=[], existing=[],
                          changes=[], clarify=[{'title': None, 'reason': 'conflict', 'lines': [1]}])
    compact = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary='s', decisions=[('x', [1, 2])] * 400,
                            formal=[], pending=[], existing=[], changes=[], clarify=[])
    # P57-B: every section (decisions, tentative, questions, formal, pending, existing, changes, clarify) prints no link / evidence label
    every = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary='s', decisions=[('決', [1])], tentative=[('暫', [2])],
                          questions=[{'parts': '問', 'lines': [3], 'candidates': [{'parts': '甲', 'deadline_local': None}]}],
                          formal=[{'title': 'f', 'owner': MEMBER, 'due': 'd', 'lines': [4]}],
                          pending=[{'title': 'p', 'owner': None, 'due': None, 'missing': [], 'lines': [5]}],
                          existing=[{'title': 'e', 'status': 'in_progress', 'lines': [6]}],
                          changes=[{'title': 'c', 'action': 'cancel', 'owner': None, 'deadline_local': None, 'lines': [7]}],
                          clarify=[{'title': 'k', 'reason': 'conflict', 'lines': [8]}])
    no_links = 'http' not in every and 'discord.com' not in every and '依據' not in every and '<https' not in every
    pending = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary='s', decisions=[], formal=[],
                            pending=[{'title': '甲', 'owner': MEMBER, 'due': '2026-12-20T09:00:00.000Z', 'missing': [], 'lines': [1]}],
                            existing=[], changes=[], clarify=[{'title': '乙', 'reason': 'unprocessed', 'lines': [1]}])
    # P57: v2 parts. A person part prints the stable <@id> of the trusted id; text parts stay inert and are never searched or rewritten
    spoken = (Part('會議由'), Part(None, 'u1', MEMBER), Part(' 在 u2 的 @everyone <@&1> '), Part(None, 'u2', LEADER), Part('主持\n`code`'),
              Part(None, 'u3', 'not-a-snowflake'))
    shown = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary=spoken, decisions=[((Part(None, 'u1', MEMBER), Part(' 負責')), [1])],
                          formal=[], pending=[], existing=[], changes=[], clarify=[])
    mention ='<@%s>' % MEMBER
    skipped = render.prose((Part('字' * 30), Part(None, 'u1', MEMBER)), 30 + len(mention) - 1)         # the mention does not fit: dropped whole
    cut = render.prose((Part('字' * 30), Part(None, 'u1', MEMBER), Part('字' * 30)), 30 + len(mention) + 5)
    gap = render.prose((Part(None, 'u1', MEMBER), Part(' '), Part(None, 'u2', LEADER)), 100)
    empty = render.render(clock=clock, meeting={'started_at': 'a', 'ended_at': 'b'}, summary=(), decisions=[], formal=[], pending=[],
                          existing=[], changes=[], clarify=[])
    v2 =('會議由%s 在 u2 的 ' % mention) in shown and ('<@%s>主持\n' % LEADER) in shown        # the word "u2" in TEXT is left exactly as written
    mention_safe = ('<@&1>' not in shown and '@everyone' not in shown and '（成員）' in shown and '1. %s 負責' % mention in shown
                    and skipped == '字' * 30 + '…' and cut == '字' * 30 + mention + '字字字字…' and cut.count('<@') == 1
                    and gap == '%s <@%s>' % (mention, LEADER)
                    and '沒有可整理的成員文字訊息' in empty and '開始：a' in shown and '結束：b' in shown)
    return why(len(text) <= render.MAX_TEXT and '<@everyone>' not in text and '@everyone' not in text and '<@&1>' not in text and '未列出' in text
               and '接下來' in small and '先前已建立過內容不同的任務' in small
               and no_links and not hasattr(render, '_links') and 'http' not in text and 'http' not in compact
               and len(compact) <= render.MAX_TEXT and v2 and mention_safe
               and '待組長確認' in pending and not any(w in pending for w in ('權限', '存取', '暫停', '風險', '代碼', '提醒')),
               len(text), len(compact), shown[:200], cut, gap)


def said(text):
    return {'text': text, 'person_ref': None}


def who(ref):
    return {'text': None, 'person_ref': ref}


async def a_person_part_prints_the_trusted_mention_and_text_is_never_rewritten(r):
    """The user's bug: the public post showed raw u2/u3 codes. Now a person is a validated ref part; the backend prints the stable id."""
    await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])

    def plan(P, E):
        return ([{'parts': [who(P(OTHER)), said(' 提議研究資料來源，'), who(P(LEADER)), said(' 說先不做')], 'evidence': [E(2), E(3)]}],
                [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00')])
    summary = lambda P: [said('由 '), who(P(LEADER)), said(' 指派 '), who(P(MEMBER)), said(' 做設計；文字裡的 u2 與 u3 不會被改寫。')]
    # the stand-in AND the installed plugin file both carry the same strict schema through the same adapter
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan, summary))[0])
    posts = public(r)
    text = posts[0]['content'] if posts else ''
    ok = (out.get('state') == 'completed' and len(posts) == 1 and len(r.tasks()) == 1
          and '由 <@%s> 指派 <@%s> 做設計' % (LEADER, MEMBER) in text and '<@%s> 提議研究資料來源，<@%s> 說先不做' % (OTHER, LEADER) in text
          and 'u2 與 u3 不會被改寫' in text and '開始：' in text and '結束：' in text and '已建立 1' in text
          and '<@everyone>' not in text and 'null' not in text)
    return why(ok, out, text[:300])


# P58: ONE exact conversation, three opposite structured answers. The lines are only fixture text handed to the scripted model;
# the backend reads none of it (the three outcomes differ only through the model's structured classification).
TEAM_LINES = [(MEMBER, '我可以做海報'), (OTHER, '海報可以用逐字稿來做'), (LEADER, '停車券誰處理？'),
              (MEMBER, '名牌我明天16點前做好'), (OTHER, '這邊可能會在今天的22點弄好'), (LEADER, '好的')]
NAMETAG_DUE = '2026-12-20 16:00'


def cautious_answer(P, E):
    which = {'parts': [said('「這邊」指的是哪一項工作？')], 'item_index': 1, 'evidence': [E(4), E(5)],
             'candidates': [{'parts': [said('名牌')], 'deadline_local': '2026-12-19 22:00'},
                            {'parts': [said('停車券')], 'deadline_local': '2026-12-19 22:00'}]}
    owner = {'parts': [said('停車券由誰處理？')], 'item_index': None, 'evidence': [E(3), E(6)], 'candidates': []}
    return ([{'parts': [who(P(OTHER)), said(' 建議海報用逐字稿，尚未定案')], 'status': 'tentative', 'evidence': [E(2)]}],
            [mk('propose_task', [E(1)], title='海報', owner_ref=P(MEMBER), commitment='volunteer'),
             mk('propose_task', [E(4)], title='名牌', owner_ref=P(MEMBER), deadline_local=NAMETAG_DUE, commitment='volunteer')],
            [owner, which])


def firm_answer(commitment):
    def plan(P, E):
        return ([], [mk('assign', [E(4), E(6)], title='名牌', owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local=NAMETAG_DUE,
                        commitment=commitment)])
    return plan


async def a_tentative_conclusion_and_unsettled_references_become_discussion_and_questions_not_tasks(r):
    await ended(r, TEAM_LINES)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(cautious_answer))[0])
    posts = public(r)
    text = posts[0]['content'] if posts else ''
    props = r.w.rows('SELECT title,proposed_by FROM task_proposals')
    ok = (out.get('state') == 'completed' and not r.tasks() and sorted(p['title'] for p in props) == ['名牌', '海報'] and len(posts) == 1
          and '**討論中（尚未定案）**' in text and '<@%s> 建議海報用逐字稿，尚未定案' % OTHER in text and '**決議**' not in text
          and '**未解決的問題**' in text and '・停車券由誰處理？' in text and '選項：1) 名牌（2026-12-19 22:00）' in text
          and '2) 停車券（2026-12-19 22:00）' in text and '尚未套用到任何任務' in text and '待組長確認' in text
          and 'target' not in text and '<@everyone>' not in text)
    trace = json.loads(job(r)['result_json'])                                  # structure only: no meeting text
    traced = (trace['decisions'] == 0 and trace['tentative'] == 1 and trace['reasons'] == {}
              and trace['questions'] == [{'item_index': None, 'lines': [3, 6], 'candidates': 0},
                                         {'item_index': 1, 'lines': [4, 5], 'candidates': 2}]
              and '逐字稿' not in json.dumps(trace, ensure_ascii=False))
    return why(ok and traced, out, props, trace, text[:400])


async def an_explicit_assignment_linked_to_an_open_question_stays_a_review_proposal(r):
    """Same input, two explicit assignments by the leader: the one the MODEL linked (exact item_index) to an open question is NOT
    created; the other, with only an unlinked question around, is. A candidate time never becomes a deadline."""
    await ended(r, TEAM_LINES)

    def plan(P, E):
        free = mk('assign', [E(1), E(3)], title='海報', owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local=NAMETAG_DUE)
        linked = mk('assign', [E(4), E(6)], title='名牌', owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local=NAMETAG_DUE)
        unlinked_q = {'parts': [said('停車券由誰處理？')], 'item_index': None, 'evidence': [E(3), E(6)], 'candidates': []}
        linked_q = {'parts': [said('「這邊」指的是哪一項？')], 'item_index': 1, 'evidence': [E(4), E(5)],
                    'candidates': [{'parts': [said('名牌')], 'deadline_local': '2026-12-19 22:00'}]}
        return [], [free, linked], [unlinked_q, linked_q]
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan))[0])
    tasks = r.tasks()
    props = r.w.rows('SELECT title,proposed_due_at FROM task_proposals')
    text = (public(r) or [{'content': ''}])[0]['content']
    trace = json.loads(job(r)['result_json'])
    ok = (out.get('state') == 'completed' and [t['title'] for t in tasks] == ['海報'] and [p['title'] for p in props] == ['名牌']
          and trace['reasons'] == {'1': ['OPEN_QUESTION']} and '已建立的正式任務' in text and '待確認' in text
          and '待組長確認，尚有未解決的問題' in text and '2026-12-19 22:00' in text and '尚未套用到任何任務' in text
          and not any('22:00' in str(p['proposed_due_at']) or '14:00' in str(p['proposed_due_at']) for p in props)   # 22:00 local = 14:00Z
          and not any('22:00' in str(t['due_at']) or '14:00' in str(t['due_at']) for t in tasks))
    return why(ok, out, [t['title'] for t in tasks], props, trace.get('reasons'), text[:400])


async def only_a_model_explicit_assignment_with_the_existing_checks_creates_a_task(r):
    await ended(r, TEAM_LINES)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(firm_answer('explicit')))[0])
    tasks = r.tasks()
    # P59: the verified meeting label reaches the task through the EXISTING writer (a label only: identity stays the origin message)
    return why(out.get('state') == 'completed' and len(tasks) == 1 and tasks[0]['title'] == '名牌' and tasks[0]['owner_user_id'] == MEMBER
               and tasks[0]['meeting_id'] == job(r)['meeting_id'] and counts(r)['task_proposals'] == 0
               and r.w.rows('SELECT COUNT(*) AS n FROM meeting_questions')[0]['n'] == 0, out, tasks, counts(r))


async def full_assign_fields_with_a_volunteer_commitment_stay_a_proposal(r):
    await ended(r, TEAM_LINES)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(firm_answer('volunteer')))[0])
    props = r.w.rows('SELECT title,proposed_by FROM task_proposals')
    return why(out.get('state') == 'completed' and not r.tasks() and len(props) == 1 and props[0]['title'] == '名牌'
               and '待組長確認' in (public(r) or [{'content': ''}])[0]['content'], out, props, counts(r))


# ------------------------------------------------------------------------------------------------ P59: durable meeting questions

def lead_scope(r, actor=LEADER):
    return ExecutionScope(str(GUILD), r.world.team, 'user', actor, 'message:1', (r.world.source,))


def live_grant(r):
    return SourceAccessResult('allow', None, (r.world.source,))


def code_of(fn):
    try:
        fn()
    except StorageError as exc:
        return exc.error_code
    return 'no error'


def question_rows(r):
    return r.w.rows('SELECT * FROM meeting_questions ORDER BY ordinal')


async def stored_questions(r):
    """Run the cautious answer (one standalone question, one linked to a proposal) through the real pipeline."""
    _, _, mids = await ended(r, TEAM_LINES)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(cautious_answer))[0])
    return out, mids


async def questions_are_stored_scoped_linked_and_create_no_task(r):
    out, _ = await stored_questions(r)
    rows, evidence = question_rows(r), r.w.rows('SELECT * FROM meeting_question_evidence ORDER BY question_id,ordinal')
    props = {p['title']: p['id'] for p in r.w.rows('SELECT id,title,state FROM task_proposals')}
    trace = json.loads(job(r)['result_json'])
    columns = {c['name'] for c in r.w.rows('PRAGMA table_info(meeting_questions)')}
    descriptor = json.loads(rows[0]['descriptor_json']) if rows else {}
    ok = (out.get('state') == 'completed' and len(rows) == 2 and [x['ordinal'] for x in rows] == [0, 1]
          and rows[0]['proposal_id'] is None and rows[1]['proposal_id'] == props.get('名牌')           # standalone vs the EXACT linked proposal
          and {x['status'] for x in rows} == {'pending'} and {x['version'] for x in rows} == {1}
          and {x['meeting_id'] for x in rows} == {job(r)['meeting_id']} and {x['source_id'] for x in rows} == {r.world.source}
          and {x['leader_epoch'] for x in rows} == {job(r)['leader_epoch']}
          and not columns & {'target_user_id', 'addressee', 'recipient', 'owner_user_id', 'user_id', 'task_id'}      # no person, no task copy
          and pc.valid(descriptor) and pc.pending(descriptor) and descriptor['epoch'] == job(r)['leader_epoch']
          and json.loads(rows[1]['candidates_json'])[0]['deadline_local'] == '2026-12-19 22:00'                       # inert candidate data
          and len(evidence) == 4 and {e['question_id'] for e in evidence} == {x['id'] for x in rows}
          and trace['question_ids'] == [x['id'] for x in rows] and trace['questions_dropped'] == 0
          and not r.tasks() and sorted(props) == ['名牌', '海報'])                                                   # no task, no extra proposal
    # the proposals keep their OWN honest states (a complete one is ready, an incomplete one needs clarification); none is assigned
    states = {p['title']: p['state'] for p in r.w.rows('SELECT title,state FROM task_proposals')}
    ok = ok and states.get('海報') == 'needs_clarification' and states.get('名牌') == 'ready' and 'assigned' not in states.values()
    return why(ok, out, [(x['ordinal'], x['proposal_id'], x['status']) for x in rows], columns, props)


async def questions_replay_is_idempotent_and_different_content_never_overwrites(r):
    out, _ = await stored_questions(r)
    before = question_rows(r)
    again = await meeting_summary.run_one(r.store, services(r, plan_of(cautious_answer))[0])
    evidence = r.w.rows('SELECT * FROM meeting_question_evidence ORDER BY question_id,ordinal')
    row = before[0]
    prepared = {'ordinal': 0, 'parts': json.loads(row['parts_json']), 'candidates': json.loads(row['candidates_json']),
                'evidence': [{'line': e['line'], 'source_ref_id': e['source_ref_id'], 'author_id': e['author_id']}
                             for e in evidence if e['question_id'] == row['id']],
                'proposal_id': row['proposal_id']}

    def persist(item, epoch=None):
        with r.store.connection(write=True) as c:
            return meeting_questions.persist(r.store, c, team=r.world.team, meeting_id=row['meeting_id'], source_id=row['source_id'],
                                             leader_epoch=epoch or row['leader_epoch'], questions=[item])
    same = persist(prepared)
    changed = code_of(lambda: persist({**prepared, 'parts': [{'text': '另一個問題', 'person_id': None}]}))
    # the proposal link and the epoch are part of the idempotency binding: the same ordinal with a divergent one never succeeds
    linked = before[1]
    prepared1 = {'ordinal': 1, 'parts': json.loads(linked['parts_json']), 'candidates': json.loads(linked['candidates_json']),
                 'evidence': [{'line': e['line'], 'source_ref_id': e['source_ref_id'], 'author_id': e['author_id']}
                              for e in evidence if e['question_id'] == linked['id']], 'proposal_id': linked['proposal_id']}
    same_link = persist(prepared1)
    no_link = code_of(lambda: persist({**prepared1, 'proposal_id': None}))
    other_epoch = code_of(lambda: persist(prepared1, linked['leader_epoch'] + 1))
    wrong_origin = code_of(lambda: persist({**prepared, 'proposal_id': linked['proposal_id']}))      # a proposal of ANOTHER origin message
    ok = (again == {'idle': True} and same == [row['id']] and changed == 'VERSION_CONFLICT' and question_rows(r) == before
          and same_link == [linked['id']] and linked['proposal_id'] and no_link == 'VERSION_CONFLICT' and other_epoch == 'VERSION_CONFLICT'
          and wrong_origin in ('INVALID_EVIDENCE', 'VERSION_CONFLICT')
          and len(r.w.rows('SELECT * FROM meeting_question_evidence')) == len(evidence) and len(public(r)) == 1)
    return why(ok, again, same, changed, no_link, other_epoch, wrong_origin)


async def a_rolled_back_commit_leaves_no_question_proposal_post_or_task(r):
    await ended(r, TEAM_LINES)
    with mock.patch.object(meeting_questions, 'persist', side_effect=StorageError('HISTORY_CHANGED')):
        out = await meeting_summary.run_one(r.store, services(r, plan_of(cautious_answer))[0])
    n = lambda t: r.w.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n']
    return why(out.get('state') == 'retry_pending' and not r.tasks() and n('task_proposals') == 0 and n('meeting_questions') == 0
               and n('meeting_question_evidence') == 0 and not deliveries(r), out, counts(r))


async def question_evidence_beyond_the_capture_bound_is_never_stored_or_shown(r):
    await ended(r, TEAM_LINES)
    with mock.patch.object(meeting_summary, 'MAX_CAPTURED', 2):
        out = await meeting_summary.run_one(r.store, services(r, plan_of(cautious_answer))[0])
    trace = json.loads(job(r)['result_json']) if job(r).get('result_json') else {}
    text = (public(r) or [{'content': ''}])[0]['content']
    # only the items' lines (1 and 4) are captured: both questions need an uncaptured line, so each is dropped whole (never
    # half-stored, never shown), while the proposals the captured items produced are still written
    ok = (out.get('state') == 'completed' and trace.get('questions_dropped') == 2 and trace.get('question_ids') == [] and trace.get('questions') == []
          and not question_rows(r) and not r.w.rows('SELECT 1 FROM meeting_question_evidence')
          and '**未解決的問題**' not in text and '停車券由誰處理' not in text and '選項：' not in text      # no question SECTION / content shown
          and counts(r)['task_proposals'] == 2 and not r.tasks())
    return why(ok, out, trace, text[:200])


async def reads_and_answers_are_gated_by_live_acl_role_version_and_never_touch_tasks(r):
    out, mids = await stored_questions(r)
    meeting = job(r)['meeting_id']
    scope, grant = lead_scope(r), live_grant(r)
    seen = meeting_questions.read(r.store, scope, grant, meeting)
    # the live source grant comes BEFORE any database read
    with mock.patch.object(r.store, 'connection', side_effect=AssertionError('read before the ACL check')):
        acl = [code_of(lambda g=g: meeting_questions.read(r.store, scope, g, meeting))
               for g in (SourceAccessResult('deny', 'ACCESS_DENIED_USER'), 'allow', SourceAccessResult('allow', None, ('another-source',)))]
        acl_answer = code_of(lambda: meeting_questions.answer(r.store, scope, SourceAccessResult('deny', 'ACCESS_DENIED_USER'),
                                                              seen[0]['id'], 1, 'resolved'))
    member = lead_scope(r, MEMBER)
    roles = [code_of(lambda: meeting_questions.read(r.store, member, grant, meeting)),
             code_of(lambda: meeting_questions.answer(r.store, member, grant, seen[0]['id'], 1, 'resolved'))]
    foreign = code_of(lambda: meeting_questions.read(r.store, scope, grant, 'no-such-meeting'))
    props_before = r.w.rows('SELECT * FROM task_proposals ORDER BY id')
    wrong = code_of(lambda: meeting_questions.answer(r.store, scope, grant, seen[0]['id'], 5, 'resolved'))
    bad_outcome = code_of(lambda: meeting_questions.answer(r.store, scope, grant, seen[0]['id'], 1, 'approved'))
    resolved = meeting_questions.answer(r.store, scope, grant, seen[0]['id'], 1, 'resolved')
    twice = code_of(lambda: meeting_questions.answer(r.store, scope, grant, seen[0]['id'], 2, 'dismissed'))
    dismissed = meeting_questions.answer(r.store, scope, grant, seen[1]['id'], 1, 'dismissed')
    after = meeting_questions.read(r.store, scope, grant, meeting)
    raw = []
    for sql in ("UPDATE meeting_questions SET parts_json='[]'", 'DELETE FROM meeting_questions', "UPDATE meeting_questions SET status='pending'",
                'UPDATE meeting_question_evidence SET line=9', 'DELETE FROM meeting_question_evidence'):
        try:
            with r.store.connection(write=True) as c:
                c.execute(sql)
            raw.append(False)
        except sqlite3.IntegrityError:
            raw.append(True)
    ok = (out.get('state') == 'completed' and [q['status'] for q in seen] == ['pending', 'pending'] and 'parts' in seen[0]
          and acl == ['ACCESS_DENIED_USER', 'PERMISSION_UNVERIFIED', 'PERMISSION_UNVERIFIED'] and acl_answer == 'ACCESS_DENIED_USER'
          and roles == ['ROLE_REQUIRED', 'ROLE_REQUIRED'] and foreign == 'INVALID_EVIDENCE'
          and wrong == 'VERSION_CONFLICT' and bad_outcome == 'INVALID_ARGUMENT' and twice == 'VERSION_CONFLICT'
          and resolved['status'] == 'resolved' and resolved['version'] == 2 and dismissed['status'] == 'dismissed'
          and [q['status'] for q in after] == ['resolved', 'dismissed'] and raw == [True] * 5
          and r.w.rows('SELECT * FROM task_proposals ORDER BY id') == props_before and not r.tasks())
    return why(ok, acl, acl_answer, roles, foreign, wrong, bad_outcome, twice, raw)


async def edited_or_deleted_evidence_makes_a_question_stale_and_unanswerable(r):
    out, mids = await stored_questions(r)
    meeting = job(r)['meeting_id']
    scope, grant = lead_scope(r), live_grant(r)
    first = meeting_questions.read(r.store, scope, grant, meeting)
    with r.store.connection(write=True) as c:                    # question 0 cites lines 3 and 6; question 1 cites lines 4 and 5
        c.execute('UPDATE messages SET content=?,edited_at=? WHERE message_id=?', ('改了', r.store.now(), int(mids[2])))
    edited = meeting_questions.read(r.store, scope, grant, meeting)
    edited_answer = code_of(lambda: meeting_questions.answer(r.store, scope, grant, edited[0]['id'], 1, 'resolved'))
    with r.store.connection(write=True) as c:
        c.execute('UPDATE messages SET deleted_at=? WHERE message_id=?', (r.store.now(), int(mids[4])))
        r.store.invalidate_source_answers(c, r.world.source)
    deleted = meeting_questions.read(r.store, scope, grant, meeting)
    deleted_answer = code_of(lambda: meeting_questions.answer(r.store, scope, grant, deleted[1]['id'], 1, 'dismissed'))
    ok = (out.get('state') == 'completed' and [q['status'] for q in first] == ['pending', 'pending']
          and [q['status'] for q in edited] == ['stale', 'pending'] and set(edited[0]) == {'id', 'meeting_id', 'ordinal', 'version', 'status'}
          and edited_answer == 'VERSION_CONFLICT' and [q['status'] for q in deleted] == ['stale', 'stale'] and deleted_answer == 'VERSION_CONFLICT'
          and {q['status'] for q in question_rows(r)} == {'pending'} and not r.tasks())          # nothing was written to learn that
    return why(ok, [q['status'] for q in edited], edited_answer, [q['status'] for q in deleted], deleted_answer)


def shared_message_answer(P, E):
    def ask(text):
        return {'parts': [said(text)], 'item_index': None, 'evidence': [E(3)], 'candidates': [{'parts': [said('選項')], 'deadline_local': None}]}
    return [], [mk('propose_task', [E(1)], title='海報', owner_ref=P(MEMBER), commitment='volunteer')], [ask('問題一'), ask('問題二'), ask('問題三')]


async def finished_questions_are_hidden_too_once_their_shared_evidence_is_deleted(r):
    """Regression: three questions cite the SAME message; one is dismissed and one resolved, then that message is deleted. The finished
    ones must not disclose their content any more (a pending one never did); their history stays in the table."""
    _, _, mids = await ended(r, TEAM_LINES)
    out = await meeting_summary.run_one(r.store, services(r, plan_of(shared_message_answer))[0])
    meeting, scope, grant = job(r)['meeting_id'], lead_scope(r), live_grant(r)
    ids = [x['id'] for x in question_rows(r)]
    dismissed = meeting_questions.answer(r.store, scope, grant, ids[0], 1, 'dismissed')
    resolved = meeting_questions.answer(r.store, scope, grant, ids[1], 1, 'resolved')
    before = meeting_questions.read(r.store, scope, grant, meeting)
    with r.store.connection(write=True) as c:
        c.execute('UPDATE messages SET deleted_at=? WHERE message_id=?', (r.store.now(), int(mids[2])))
        r.store.invalidate_source_answers(c, r.world.source)
    after = meeting_questions.read(r.store, scope, grant, meeting)
    hidden = {'id', 'meeting_id', 'ordinal', 'version', 'status'}
    kept = question_rows(r)
    ok = (out.get('state') == 'completed' and len(ids) == 3 and dismissed['status'] == 'dismissed' and resolved['status'] == 'resolved'
          and [q['status'] for q in before] == ['dismissed', 'resolved', 'pending'] and all('parts' in q for q in before)
          and [q['status'] for q in after] == ['dismissed', 'resolved', 'stale'] and all(set(q) == hidden for q in after)
          and [x['status'] for x in kept] == ['dismissed', 'resolved', 'pending'] and all(json.loads(x['parts_json']) for x in kept)   # history kept
          and code_of(lambda: meeting_questions.answer(r.store, scope, grant, ids[2], 1, 'dismissed')) == 'VERSION_CONFLICT' and not r.tasks())
    return why(ok, [q['status'] for q in after], [sorted(q) for q in after][:1])


async def an_unprovable_existing_proposal_link_is_stored_unlinked_and_never_aborts_the_job(r):
    """Producer fallback: an existing proposal that does not share a message with the question's evidence (or lives in another
    source) must not be linked, and must not make the strict ``persist`` refuse the whole summary."""
    out, mids = await stored_questions(r)
    refs = {x['message_id']: x for x in r.w.rows('SELECT id,message_id,author_id FROM source_refs')}
    proposal = r.w.rows("SELECT id FROM task_proposals WHERE title='名牌'")[0]['id']      # its evidence is line 4 only
    team, source = r.world.team, r.world.source

    def ctx_for(*lines):
        authors = {3: LEADER, 4: MEMBER, 5: OTHER}
        return SimpleNamespace(
            prep=SimpleNamespace(scope=SimpleNamespace(team_id=team, source_ids=(source,))),
            eids={n: refs[mids[n - 1]]['id'] for n in lines},
            analysis=SimpleNamespace(questions=[SimpleNamespace(
                item_index=1, parts=(Part('問題'),), candidates=(),
                evidence=[SimpleNamespace(line=n, author_id=authors[n]) for n in lines])]))
    outcome = {1: {'state': 'existing_proposal', 'proposal_id': proposal}}

    def link(*lines):
        with r.store.connection() as c:
            _, rows = meeting_summary._prepare_questions(r.store, c, ctx_for(*lines), outcome)
        return rows[0]['proposal_id']
    shared, unshared = link(4, 5), link(3, 5)                  # line 4 is the proposal's origin message; lines 3, 5 are not
    with r.store.connection(write=True) as c:                  # the same proposal now also lives in ANOTHER source: never linked
        c.execute("INSERT INTO sources(id,team_id,channel_id,kind,availability,created_at) VALUES('other-src',?,'999','text_channel','present',?)",
                  (team, r.store.now()))
        c.execute('INSERT INTO resource_sources(resource_id,team_id,source_id) VALUES (?,?,?)', (proposal, team, 'other-src'))
    moved = link(4, 5)
    # what the producer prepared is always accepted by the strict persist (no abort), unlinked or not
    row = {'ordinal': 7, 'parts': [{'text': '問題', 'person_id': None}], 'candidates': [], 'proposal_id': None,
           'evidence': [{'line': 3, 'source_ref_id': refs[mids[2]]['id'], 'author_id': LEADER}]}
    with r.store.connection(write=True) as c:
        stored = meeting_questions.persist(r.store, c, team=team, meeting_id=job(r)['meeting_id'], source_id=source,
                                           leader_epoch=job(r)['leader_epoch'], questions=[row])
    ok = (out.get('state') == 'completed' and shared == proposal and unshared is None and moved is None and len(stored) == 1
          and not r.tasks())
    return why(ok, shared, unshared, moved, stored)


async def a_missing_source_or_a_relocated_proposal_link_fails_closed(r):
    await stored_questions(r)
    meeting, scope, grant = job(r)['meeting_id'], lead_scope(r), live_grant(r)
    rows = question_rows(r)
    link = rows[1]['proposal_id']
    # a link that no longer lives in exactly this source is never disclosed: the question is hidden / stale, the other one is untouched
    with r.store.connection(write=True) as c:
        c.execute("INSERT INTO sources(id,team_id,channel_id,kind,availability,created_at) VALUES('other-src',?,'999','text_channel','present',?)",
                  (r.world.team, r.store.now()))
        c.execute('INSERT INTO resource_sources(resource_id,team_id,source_id) VALUES (?,?,?)', (link, r.world.team, 'other-src'))
    moved = meeting_questions.read(r.store, scope, grant, meeting)
    moved_answer = code_of(lambda: meeting_questions.answer(r.store, scope, grant, rows[1]['id'], 1, 'resolved'))
    # a missing / non-present source refuses reads and answers whole
    with r.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='deleted' WHERE id=?", (r.world.source,))
    gone_read = code_of(lambda: meeting_questions.read(r.store, scope, grant, meeting))
    gone_answer = code_of(lambda: meeting_questions.answer(r.store, scope, grant, rows[0]['id'], 1, 'resolved'))

    def persist(item):
        with r.store.connection(write=True) as c:
            return meeting_questions.persist(r.store, c, team=r.world.team, meeting_id=meeting, source_id=r.world.source,
                                             leader_epoch=rows[0]['leader_epoch'], questions=[item])
    gone_persist = code_of(lambda: persist({'ordinal': 5, 'parts': [{'text': 'x', 'person_id': None}], 'candidates': [], 'proposal_id': None,
                                            'evidence': [{'line': 1, 'source_ref_id': 'x', 'author_id': LEADER}]}))
    with r.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='present' WHERE id=?", (r.world.source,))
    empty = code_of(lambda: persist({'ordinal': 6, 'parts': [{'text': 'x', 'person_id': None}], 'candidates': [], 'proposal_id': None, 'evidence': []}))
    ok = ([q['status'] for q in moved] == ['pending', 'stale'] and 'parts' in moved[0] and set(moved[1]) == {'id', 'meeting_id', 'ordinal', 'version', 'status'}
          and moved_answer == 'VERSION_CONFLICT' and gone_read == 'INVALID_EVIDENCE' and gone_answer == 'VERSION_CONFLICT'
          and gone_persist == 'INVALID_EVIDENCE' and empty == 'INVALID_ARGUMENT' and {x['status'] for x in question_rows(r)} == {'pending'}
          and not r.tasks())
    return why(ok, [q['status'] for q in moved], moved_answer, gone_read, gone_answer, gone_persist, empty)


async def a_leader_handover_makes_every_open_question_stale_even_when_the_first_leader_returns(r):
    out, _ = await stored_questions(r)
    meeting = job(r)['meeting_id']
    grant = live_grant(r)
    qid = question_rows(r)[0]['id']
    closed = meeting_questions.answer(r.store, lead_scope(r), grant, question_rows(r)[1]['id'], 1, 'dismissed')     # a FINISHED one too
    r.store.configure_team(GUILD, MEMBER)
    old_leader = code_of(lambda: meeting_questions.read(r.store, lead_scope(r), grant, meeting))
    new_view = meeting_questions.read(r.store, lead_scope(r, MEMBER), grant, meeting)
    new_answer = code_of(lambda: meeting_questions.answer(r.store, lead_scope(r, MEMBER), grant, qid, 1, 'resolved'))
    r.store.configure_team(GUILD, LEADER)                                   # A -> B -> A
    back = meeting_questions.read(r.store, lead_scope(r), grant, meeting)
    back_answer = code_of(lambda: meeting_questions.answer(r.store, lead_scope(r), grant, qid, 1, 'resolved'))
    hidden = {'id', 'meeting_id', 'ordinal', 'version', 'status'}                     # a stale epoch hides finished content as well
    ok = (out.get('state') == 'completed' and closed['status'] == 'dismissed' and 'parts' in closed and old_leader == 'ROLE_REQUIRED'
          and [q['status'] for q in new_view] == ['stale', 'dismissed'] and all(set(q) == hidden for q in new_view)
          and new_answer == 'VERSION_CONFLICT' and [q['status'] for q in back] == ['stale', 'dismissed'] and all(set(q) == hidden for q in back)
          and back_answer == 'VERSION_CONFLICT' and [x['status'] for x in question_rows(r)] == ['pending', 'dismissed'] and not r.tasks())
    return why(ok, old_leader, [q['status'] for q in new_view], new_answer, [q['status'] for q in back], back_answer)


async def production_refuses_v1_and_malformed_v2_whole_and_writes_nothing(r):
    await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])     # `standard` cites lines 1-3
    inner = plan_of(standard)
    good = inner

    def v1(data):                         # the OLD plain-string shape: never accepted in production
        out = good(data)
        return {'contract_version': 1, 'summary': '舊摘要', 'decisions': [{'text': '舊決議', 'evidence': d['evidence']} for d in out['decisions']],
                'items': out['items']}

    def raw_token(data):                  # a v2 object whose TEXT carries a raw mention token: refused whole, never printed or patched
        out = good(data)
        out['summary_parts'] = [said('請 <@%s> 處理' % MEMBER)]
        return out

    def dup(data):                        # a plain summary beside the parts (a second source of free text)
        out = good(data)
        out['summary'] = '重複的文字'
        return out
    states, codes = [], []
    for build in (v1, raw_token, dup):
        states.append((await meeting_summary.run_one(r.store, services(r, build)[0])).get('state'))
        codes.append(job(r).get('last_error_code'))                 # every refusal is the structural OUTPUT_INVALID, not a provider/adapter error
        r.world.clock.advance(minutes=10)
    return why(states == ['retry_pending', 'retry_pending', 'failed'] and codes == ['OUTPUT_INVALID'] * 3 and not r.tasks()
               and counts(r)['task_proposals'] == 0 and not public(r), states, codes, counts(r))


async def the_openai_adapter_uses_a_strict_schema_and_reports_codes_only(r):
    calls = []

    def response(status='completed', refusal=False, text='{"a": 1}'):
        block = SimpleNamespace(type='refusal') if refusal else SimpleNamespace(type='output_text')
        return SimpleNamespace(status=status, output=[SimpleNamespace(type='message', content=[block])], output_text=text)
    outcomes = iter([response(), response('incomplete'), response(refusal=True), response(text='not json'), response(text='[1]')])

    def create(**kw):
        calls.append(kw)
        return next(outcomes)
    ad = adapter_mod.OpenAIAnalysisAdapter(client=SimpleNamespace(responses=SimpleNamespace(create=create)), model='m')
    value = await ad.complete(instructions='i', data={'k': 'v'}, schema=ANALYSIS_SCHEMA)
    codes = []
    for _ in range(4):
        try:
            await ad.complete(instructions='i', data={}, schema=ANALYSIS_SCHEMA)
        except adapter_mod.AdapterError as exc:
            codes.append(exc.code)
    first = calls[0]
    sent, original = first['text']['format']['schema'], json.dumps(ANALYSIS_SCHEMA, sort_keys=True)
    # wire-only relaxation: no string-length keyword reaches the provider, every other bound and key stays, and the plugin's own
    # schema object is untouched (the strict backend validator keeps enforcing the lengths)
    wire_ok = ('minLength' not in json.dumps(sent) and 'maxLength' not in json.dumps(sent) and 'maxItems' in json.dumps(sent)
               and sent == adapter_mod.wire_schema(ANALYSIS_SCHEMA) and 'minLength' in original and 'maxLength' in original
               and json.dumps(ANALYSIS_SCHEMA, sort_keys=True) == original and sent['additionalProperties'] is False)
    return why(value == {'a': 1} and codes == ['MODEL_INCOMPLETE', 'MODEL_REFUSED', 'MODEL_NOT_JSON', 'MODEL_NOT_JSON'] and wire_ok
               and first['store'] is False and first['text']['format']['strict'] is True
               and first['model'] == 'm' and ad.version == 'openai-responses:m' and inspect.iscoroutinefunction(ad.complete), codes)


async def the_ledger_is_immutable_and_static_boundaries_hold(r):
    await ended(r, [ASSIGN_LINE, PROPOSE_LINE, NEGATIVE_LINE])
    await meeting_summary.run_one(r.store, services(r, plan_of(standard))[0])
    blocked = []
    for sql in ("UPDATE meeting_summary_jobs SET state='queued'", 'DELETE FROM meeting_summary_jobs'):
        try:
            with r.store.connection(write=True) as c:
                c.execute(sql)
            blocked.append(False)
        except sqlite3.IntegrityError:
            blocked.append(True)
    root = Path(__file__).resolve().parent.parent
    sources = {n: (root / n).read_text(encoding='utf-8') for n in ('meeting_ai/meeting_summary.py', 'meeting_ai/meeting_summary_render.py',
                                                                  'meeting_ai/meeting_summary_adapter.py', 'team_storage/meeting_summary_jobs.py')}
    banned = {'difflib', 'fnmatch', 'unicodedata', 'jieba', 'opencc', 'nltk'}
    imports = {name for src in sources.values() for name in re.findall(r'^\s*(?:from|import)\s+([A-Za-z_][\w]*)', src, re.M)}
    regex_free = not any(re.search(r'^\s*(import re\b|from re import)', src, re.M) for src in sources.values())
    codes = [jobs.safe_code(x) for x in ('TIMED_OUT', 'RuntimeError', 'provider said 余額不足', '', None, 'x' * 60)]
    return why(blocked == [True, True] and regex_free and not imports & banned and codes == ['TIMED_OUT', 'ERROR', 'ERROR', 'ERROR', 'ERROR', 'ERROR']
               and not inspect.iscoroutinefunction(meeting_summary._commit)          # the commit transaction body can not await any I/O
               and inspect.iscoroutinefunction(meeting_summary.run_one) and meeting_runtime.MeetingControl.LIVE == 'live',
               blocked, sorted(imports & banned))


SCENARIOS = (
    ('happy_path_one_task_one_proposal_one_post_no_repeat', happy_path_creates_one_task_one_proposal_one_post_and_never_repeats),
    ('non_leader_assign_is_only_a_proposal', explicit_assign_by_a_non_leader_is_only_a_proposal),
    ('same_origin_collision_asks_and_writes_nothing', two_candidates_under_one_origin_message_ask_instead_of_guessing),
    ('owner_without_access_pauses_and_only_leader_is_told_privately', an_owner_without_source_access_pauses_the_task_and_only_the_leader_is_told),
    ('owner_not_a_present_human_gets_no_task', an_owner_who_is_not_a_present_human_member_never_gets_a_task),
    ('leader_change_stops_before_any_model_call', a_leader_change_stops_the_job_before_any_model_call),
    ('edit_during_analysis_writes_nothing_and_retries', an_edit_during_analysis_writes_nothing_and_the_job_retries),
    ('failures_back_off_and_end_in_one_private_notice', failures_back_off_retry_and_end_in_one_private_notice),
    ('crashed_worker_recovers_after_lease', a_crashed_worker_is_recovered_after_its_lease_expires),
    ('no_job_when_unavailable_and_no_historic_sweep', nothing_is_queued_when_the_feature_is_unavailable_and_old_meetings_are_never_swept),
    ('end_reply_truthful_on_replay', the_end_reply_stays_truthful_when_replayed),
    ('edit_after_queueing_stops_the_post', an_edit_after_queueing_stops_the_post_before_it_is_sent),
    ('delete_anywhere_stops_unsent_post_and_private_notice', a_delete_anywhere_in_the_source_stops_the_unsent_post_and_notice),
    ('append_keeps_post_deliverable', an_append_or_a_still_current_source_keeps_the_post_deliverable),
    ('earlier_meeting_post_keeps_old_checks', an_earlier_meeting_post_without_a_sealed_version_keeps_its_old_checks),
    ('deadline_passed_before_commit_is_not_a_task', a_deadline_that_passes_before_the_commit_never_becomes_a_task),
    ('existing_proposal_reported_as_is_never_edited', an_existing_proposal_is_reported_as_it_really_is_and_never_edited),
    ('fixed_installed_module_runs_or_absence_fails_closed', the_fixed_installed_module_runs_through_the_pipeline_or_its_absence_fails_closed),
    ('person_parts_print_trusted_mentions_text_never_rewritten', a_person_part_prints_the_trusted_mention_and_text_is_never_rewritten),
    ('production_refuses_v1_and_malformed_v2_writes_nothing', production_refuses_v1_and_malformed_v2_whole_and_writes_nothing),
    ('tentative_and_unsettled_become_discussion_and_questions_not_tasks', a_tentative_conclusion_and_unsettled_references_become_discussion_and_questions_not_tasks),
    ('only_model_explicit_assignment_creates_a_task', only_a_model_explicit_assignment_with_the_existing_checks_creates_a_task),
    ('explicit_assign_linked_to_open_question_stays_a_review_proposal', an_explicit_assignment_linked_to_an_open_question_stays_a_review_proposal),
    ('full_assign_fields_with_volunteer_commitment_stay_a_proposal', full_assign_fields_with_a_volunteer_commitment_stay_a_proposal),
    ('p59_questions_stored_scoped_linked_no_task', questions_are_stored_scoped_linked_and_create_no_task),
    ('p59_questions_replay_idempotent_never_overwritten', questions_replay_is_idempotent_and_different_content_never_overwrites),
    ('p59_rolled_back_commit_leaves_nothing', a_rolled_back_commit_leaves_no_question_proposal_post_or_task),
    ('p59_evidence_beyond_capture_bound_fails_closed', question_evidence_beyond_the_capture_bound_is_never_stored_or_shown),
    ('p59_reads_answers_gated_acl_role_cas_no_task_effect', reads_and_answers_are_gated_by_live_acl_role_version_and_never_touch_tasks),
    ('p59_edit_delete_makes_questions_stale', edited_or_deleted_evidence_makes_a_question_stale_and_unanswerable),
    ('p59_finished_questions_hidden_when_shared_evidence_deleted', finished_questions_are_hidden_too_once_their_shared_evidence_is_deleted),
    ('p59_unprovable_existing_link_stored_unlinked_no_abort', an_unprovable_existing_proposal_link_is_stored_unlinked_and_never_aborts_the_job),
    ('p59_missing_source_or_relocated_link_fails_closed', a_missing_source_or_a_relocated_proposal_link_fails_closed),
    ('p59_handover_makes_questions_stale_even_a_to_b_to_a', a_leader_handover_makes_every_open_question_stale_even_when_the_first_leader_returns),
    ('openai_adapter_strict_schema_codes_only', the_openai_adapter_uses_a_strict_schema_and_reports_codes_only),
    ('ledger_immutable_and_static_boundaries', the_ledger_is_immutable_and_static_boundaries_hold),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('render_is_inert_bounded_and_backend_authored', rendering_is_inert_bounded_and_backend_authored())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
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
