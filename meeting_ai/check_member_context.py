"""Offline, synthetic checks of the shared per-request Member Context (docs/member-context.md).

    python -m meeting_ai.check_member_context

No Discord, no model, no network, no key. What is checked:

* the ONE builder (``member_context.build``): bounded (cap 25), concurrent under a short deadline, only ACTIVE human team members,
  sanitized names, a request-bound exact ref -> id mapping that never reaches the model and redeems only for its own scope;
* the task wire: ``owner_ref`` is required + nullable on the model schema while legacy payloads/fixtures without it still validate;
* the task decision rules for a ref (identifier structure only): a ref alone is preview-only (a proposal), a ref that disagrees with an
  explicit mention or sits next to a bare name never auto-writes, no ref keeps the legacy behaviour;
* TOOL03: v3/v4 requests are byte-for-byte unchanged unless the backend opts in; the opt-in swaps in the members request (the candidate
  file is never edited); names are NOT part of the snapshot id; verified operation facts are, and only when present;
* the verified-operation reader (``team_storage.meeting_operations``): public evidence only (no private command evidence, no private or
  multi-source resource, no title matching), tied to the meeting by message id.
Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

from team_storage import meeting_operations
from team_storage.common import digest
from team_storage.task_intent import Candidate, Span
from . import member_context as mc, task_semantic
from .conversation_context import compose
from .intent_router import candidate_from_native
from .meeting_tools.adapter import RecordingAdapter
from .meeting_tools.contract import (ANALYSIS_SCHEMA, MEMBER_NOTE, ROUTED_ANALYSIS_SCHEMA, MeetingAnalysisError, assemble_snapshot)
from .task_contract import AssignTaskArgs, CreateTaskProposalArgs
from .task_resolution import Member
from .tool_context import ToolContext

FRAME = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': None, 'deadline_deferred': False,
         'relates_to': None, 'followup': 'none', 'single_action': True}


def why(ok, *notes):
    return bool(ok), [str(n)[:160] for n in notes]


class Fetcher:
    def __init__(self, rows, delay=None):
        self.rows, self.delay, self.inflight, self.peak, self.calls = rows, delay or {}, 0, 0, 0

    async def __call__(self, uid):
        self.calls += 1
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(self.delay.get(uid, 0.01))
            return self.rows.get(uid)
        finally:
            self.inflight -= 1


def human(uid, name=None, nick=None, bot=False):
    return Member(uid, 'user' + uid, name or 'Name' + uid, nick, 'active', bot)


def active_all(skip=()):
    return lambda ids: ({i for i in ids if i not in skip}, '101')


# ---------------------------------------------------------------------------------------------------------------- the builder

def builder_is_bounded_concurrent_and_marks_incomplete():
    ids = [str(100 + i) for i in range(1, 31)]
    fetch = Fetcher({i: human(i) for i in ids})
    got = asyncio.run(mc.build(ids, fetch=fetch, active=active_all()))
    return why(got is not None and len(got.entries) == mc.MAX_MEMBERS and got.complete is False and fetch.calls == mc.MAX_MEMBERS
               and 1 < fetch.peak <= mc.CONCURRENCY and [e.ref for e in got.entries][:3] == ['u1', 'u2', 'u3'],
               len(got.entries) if got else None, fetch.peak, fetch.calls)


def only_active_human_team_members_are_listed_and_roles_come_from_the_db():
    rows = {'101': human('101'), '102': human('102'), '103': human('103', bot=True), '300': human('300'), '104': None,
            '105': Member('105', 'x', 'x', None, 'left', False)}
    got = asyncio.run(mc.build(['101', '102', '103', '300', '104', '105', 'abc', '101'], fetch=Fetcher(rows), active=active_all({'300'})))
    roles = {e.user_id: e.role for e in got.entries}
    return why(roles == {'101': 'leader', '102': 'member'} and got.complete is True, roles, got.complete)


def a_slow_read_is_cut_by_the_short_deadline_and_only_shrinks_the_context():
    fetch = Fetcher({'201': human('201'), '202': human('202')}, {'201': 5.0})
    got = asyncio.run(mc.build(['201', '202'], fetch=fetch, active=active_all(), deadline=0.3))
    return why(got is not None and [e.user_id for e in got.entries] == ['202'] and got.complete is False, got)


def a_failing_read_or_failing_membership_proof_never_raises_and_never_invents():
    async def boom(uid):
        raise RuntimeError('rest down')
    none_ok = asyncio.run(mc.build(['101'], fetch=boom, active=active_all()))

    def no_db(ids):
        raise RuntimeError('db')
    none_db = asyncio.run(mc.build(['101'], fetch=Fetcher({'101': human('101')}), active=no_db))
    return why(none_ok is None and none_db is None, none_ok, none_db)


def names_are_sanitized_untrusted_data_and_ids_never_reach_the_view():
    rows = {'101': Member('101', 'al<@999>`ice', 'Al<@999>`ice\n\x00' + 'x' * 100, 'nick‮', 'active', False)}
    got = asyncio.run(mc.build(['101'], fetch=Fetcher(rows), active=active_all()))
    view = got.view()
    text = json.dumps(view, ensure_ascii=False)
    entry = view['members'][0]
    clean = all(not any(ch in str(v) for ch in '<>`\n\x00‮\\') for v in entry.values() if v is not None)
    return why(clean and len(entry['display_name']) <= mc.NAME_LIMIT and '101' not in text and 'user_id' not in text
               and set(entry) == {'ref', 'username', 'display_name', 'nickname', 'team_role'} and view['trust'] == mc.TRUST,
               entry)


def the_mapping_is_exact_request_bound_and_never_redeems_an_invented_ref():
    got = asyncio.run(mc.build(['101', '102'], fetch=Fetcher({'101': human('101'), '102': human('102')}), active=active_all()))
    scope = SimpleNamespace(team_id='t', actor_kind='user', actor_id='101', event_key='message:1', source_ids=('s',))
    other = SimpleNamespace(team_id='t', actor_kind='user', actor_id='101', event_key='message:2', source_ids=('s',))
    pins = mc.MemberPins()
    cold = pins.redeem(mc.member_key(scope), 'u1')
    pins.bind(mc.member_key(scope), got)
    ok = pins.redeem(mc.member_key(scope), 'u2')
    results = (cold, ok, pins.redeem(mc.member_key(other), 'u2'), pins.redeem(mc.member_key(scope), 'u9'),
               pins.redeem(mc.member_key(scope), 'U1'), pins.redeem(mc.member_key(scope), '102'), pins.redeem(mc.member_key(scope), None))
    pins.clear()
    return why(results == (None, '102', None, None, None, None, None) and pins.redeem(mc.member_key(scope), 'u2') is None, results)


def fixed_refs_let_a_meeting_share_the_snapshot_numbering_and_list_only_its_people():
    rows = {i: human(i) for i in ('11', '22', '33')}
    got = asyncio.run(mc.build(['11', '22', '33'], fetch=Fetcher(rows), active=active_all(), fixed_refs={'11': 'u1', '33': 'u3'}))
    return why([(e.ref, e.user_id) for e in got.entries] == [('u1', '11'), ('u3', '33')], got.entries)


def the_request_loader_is_minimal_for_a_dm_and_never_walks_a_roster():
    asked = []

    class Session:
        def __init__(self, guild):
            pass

        async def __aenter__(self):
            async def fetch(uid):
                asked.append(uid)
                return human(uid)
            return fetch

        async def __aexit__(self, *exc):
            return False
    scope = SimpleNamespace(team_id='t', actor_id='101', actor_kind='user', event_key='e', source_ids=('s',))
    store = object()
    saved = mc.active_members, mc.recent_authors
    mc.active_members = lambda s, team, ids: ({str(i) for i in ids}, None)
    mc.recent_authors = lambda s, guild, channel, limit=8: ['404', '505', '101']
    checked = []

    async def access(uid):
        checked.append(uid)
        return uid in ('202', '404')                    # 303 (an owner) and 505 (an author) have no live access to the source
    try:
        dm = asyncio.run(mc.request_loader(store, scope, 'g', actor_only=True, text='hi <@202>', session=Session, access=access)(('303',)))
        open_ = asyncio.run(mc.request_loader(store, scope, 'g', text='hi <@202> <@999>', bot_user_id='999', session=Session)(('303',)))
        verified = asyncio.run(mc.request_loader(store, scope, 'g', text='hi <@202>', session=Session, access=access, channel_id='c')(('303',)))
    finally:
        mc.active_members, mc.recent_authors = saved
    view = verified.view()
    links = {m['ref']: m.get('mention') for m in view['members']}
    # a source-free DM lists only the requester (actor_ref is enough: no mention link); with NO access proof available nobody else is listed
    # (fail closed); with it, a mentioned / owner / author id without live access is never listed or even read
    return why([e.user_id for e in dm.entries] == ['101'] and 'mention' not in dm.view()['members'][0] and dm.view()['actor_ref'] == 'u1'
               and [e.user_id for e in open_.entries] == ['101']
               and [e.user_id for e in verified.entries] == ['101', '202', '404'] and checked == ['202', '303', '404', '505']
               and links == {'u1': None, 'u2': '<@202>', 'u3': None} and view['actor_ref'] == 'u1'
               and set(asked) == {'101', '202', '404'},
               [e.user_id for e in dm.entries], [e.user_id for e in open_.entries], [e.user_id for e in verified.entries], checked, links, asked)


def only_ids_the_model_already_has_get_a_mention_link_and_everybody_else_needs_the_source_proof():
    rows = {i: human(i) for i in ('101', '202', '303', '404')}
    fetch, checked = Fetcher(rows), []

    async def allow(uid):
        checked.append(uid)
        return uid in ('202', '404')
    got = asyncio.run(mc.build(['101', '202', '303', '404'], fetch=fetch, active=active_all(), exposed={'202', '303'}, check=allow,
                               actor_id='101'))
    view = got.view()
    shown = {m['ref']: m.get('mention') for m in view['members']}
    text = json.dumps(view)
    # being exposed (202, 303) never skips the proof: 303 (denied) is dropped without a name read; the requester needs none
    return why(shown == {'u1': None, 'u2': '<@202>', 'u3': None} and view['actor_ref'] == 'u1' and sorted(checked) == ['202', '303', '404']
               and fetch.calls == 3 and 'user303' not in text and '<@303>' not in text and '<@404>' not in text, shown, checked, fetch.calls)


def recent_authors_are_ids_only_from_live_visible_messages_of_exactly_this_channel():
    from team_storage.common import identity
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    team = identity('guild', '5')
    source = identity(team, 'channel', '7')
    conn.executescript("""
        CREATE TABLE sources (id, team_id, availability, history_version);
        CREATE TABLE messages (message_id, guild_id, channel_id, author_id, content, created_at, edited_at, deleted_at);""")
    conn.execute('INSERT INTO sources VALUES (?,?,?,?)', (source, team, 'present', 1))
    rows = [(1, 5, 7, 11, 'hello', '2026-12-20T01:00:01Z'), (2, 5, 7, 22, 'hi', '2026-12-20T01:00:02Z'),
            (3, 5, 7, 11, 'again', '2026-12-20T01:00:03Z'), (4, 5, 7, 33, 'removed', '2026-12-20T01:00:04Z'),     # 33: deleted below
            (5, 5, 8, 44, 'other channel', '2026-12-20T01:00:05Z'), (6, 5, 7, 55, '', '2026-12-20T01:00:06Z')]   # 55: empty body
    for mid, guild, channel, author, text, at in rows:
        conn.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)', (mid, guild, channel, author, text, at, None,
                                                                       '2026-12-20T02:00:00Z' if author == 33 else None))

    class Store:
        @contextmanager
        def connection(self, *, write=False):
            yield conn
    got = mc.recent_authors(Store(), '5', '7')
    limited = mc.recent_authors(Store(), '5', '7', limit=1)
    none = (mc.recent_authors(Store(), '5', None), mc.recent_authors(Store(), '5', '8'), mc.recent_authors(object(), '5', '7'))
    return why(got == ['11', '22'] and limited == ['11'] and none == ([], [], []), got, limited, none)


def tool_context_and_composer_are_opt_in_and_legacy_byte_for_byte():
    ctx = ToolContext(lambda: None)
    legacy = compose('i', 'q', {'user_id': '1'})
    same = compose('i', 'q', {'user_id': '1'}, members=None)
    shown = compose('i', 'q', {'user_id': '1'}, members={'trust': mc.TRUST, 'complete': True, 'members': []})
    return why(ctx.load_member_context is None and ctx.member_pins is None and legacy == same and legacy[0] == 'i'
               and mc.NOTE in shown[0] and 'member_context' in shown[1], legacy)


# ---------------------------------------------------------------------------------------------------------------- the task wire

def owner_ref_is_required_nullable_on_the_model_wire_and_optional_for_legacy_callers():
    base = {'title': 'poster', 'owner_reference': None, 'deadline_text': None, 'new_task': False, 'frame': FRAME}
    out = []
    for cls in (AssignTaskArgs, CreateTaskProposalArgs):
        schema = cls.model_json_schema()
        out.append('owner_ref' in schema['required'] and set(schema['required']) == set(schema['properties'])
                   and 'default' not in schema['properties']['owner_ref'])
        legacy = cls.model_validate_json(json.dumps(base))
        modern = cls.model_validate_json(json.dumps({**base, 'owner_ref': 'u2'}))
        explicit_null = cls.model_validate_json(json.dumps({**base, 'owner_ref': None}))
        out.append(legacy.owner_ref is None and modern.owner_ref == 'u2' and explicit_null.owner_ref is None)
        for bad in ({**base, 'owner_ref': 'u' * 17}, {**base, 'owner_ref': 7}, {**base, 'owner_ref': 'u1', 'x': 1}):
            try:
                cls.model_validate_json(json.dumps(bad))
                out.append(False)
            except ValueError:
                out.append(True)
    cand_legacy, _ = candidate_from_native('assign_task', AssignTaskArgs.model_validate_json(json.dumps(base)), model='m')
    cand_ref, meta = candidate_from_native('assign_task', AssignTaskArgs.model_validate_json(json.dumps({**base, 'owner_ref': 'u2'})), model='m')
    return why(all(out) and cand_legacy.owner_ref is None and cand_ref.owner_ref == 'u2' and meta['frame'] == FRAME, out)


# ---------------------------------------------------------------------------------------------------------------- task decisions

class Flow:
    """The few members of the task flow these rules touch; ``ref_owner`` mimics the redemption from the request's pins."""
    raw = '<@999> poster for Alise'
    bot = '999'
    reply = None
    bound = None
    same_message = True

    def __init__(self, uid='22'):
        self.uid, self.proposals, self.said = uid, [], []

    def ref_owner(self, candidate):
        return self.uid if candidate.owner_ref == 'u2' else None

    async def leader(self):
        return True

    async def offer_proposal(self, title, owner_text, deadline_text, *, proposal=None):
        self.proposals.append((title, owner_text, deadline_text))
        return 'proposal'

    def say(self, key, *fmt):
        self.said.append(key)
        return 'said:' + key


def a_ref_relates_to_the_grounded_span_by_identifier_structure_only():
    flow, c = Flow(), Candidate('assign', 'poster', None, None, False, 'u2')
    none = task_semantic._owner_choice(flow, None, Candidate('assign'))
    ref_only = task_semantic._owner_choice(flow, None, c)
    both = task_semantic._owner_choice(flow, Span(0, 5, '<@22>'), c)
    conflict = task_semantic._owner_choice(flow, Span(0, 5, '<@33>'), c)
    name = task_semantic._owner_choice(flow, Span(0, 5, 'Alise'), c)
    legacy = task_semantic._owner_choice(flow, Span(0, 5, '<@33>'), Candidate('assign'))
    unknown = task_semantic._owner_choice(flow, Span(0, 5, '<@33>'), Candidate('assign', None, None, None, False, 'u99'))
    bare = task_semantic._owner_choice(object(), Span(0, 5, 'Alise'), c)           # a non-null ref with no redemption seam: refused
    return why((none, ref_only, both, conflict, name, legacy, unknown, bare) == (
        ('', 'none'), ('<@22>', 'ref'), ('<@22>', 'both'), ('', 'conflict'), ('<@22>', 'name_ref'), ('<@33>', 'span'),
        ('', 'invalid'), ('', 'invalid')), none, ref_only, both, conflict, name, legacy, unknown, bare)


def a_leader_message_with_only_a_ref_becomes_a_proposal_preview_never_a_draft_or_an_assignment():
    flow = Flow()
    out = asyncio.run(task_semantic._new_root(flow, FRAME, Candidate('assign', 'poster', None, None, False, 'u2'), {}))
    return why(out == 'proposal' and flow.proposals == [('poster', '<@22>', '')], out, flow.proposals)


def a_misspelled_name_with_a_ref_previews_the_selected_human_for_explicit_confirmation():
    flow = Flow()
    candidate = Candidate('assign', 'poster', 'Alise', None, False, 'u2')
    out = asyncio.run(task_semantic._new_root(flow, FRAME, candidate, {}))
    member = Flow()
    said = asyncio.run(task_semantic._member_proposal(member, 'directive', Candidate('assign', 'poster', 'Alise', None, False, 'u2'), FRAME))
    return why(out == 'proposal' and flow.proposals == [('poster', '<@22>', '')] and said == 'proposal'
               and member.proposals == [('poster', '<@22>', '')] and flow.said == [], flow.proposals, member.proposals)


def an_unredeemable_or_conflicting_ref_is_refused_before_any_write_on_every_path():
    """u99 was never issued here; u2 (=22) disagrees with the explicit <@33>. Leader assignment, member proposal and the central
    ``handle`` gate all say 'field_unresolved' and offer / write nothing (the fake has no writer: a write would raise)."""
    results = []
    for raw, owner, ref in (('<@999> poster for <@31>', '<@31>', 'u99'), ('<@999> poster for <@33>', '<@33>', 'u2')):
        for runner in ('leader', 'member', 'handle'):
            flow = Flow()
            flow.raw = raw
            candidate = Candidate('assign', 'poster', owner, None, False, ref)
            if runner == 'leader':
                out = asyncio.run(task_semantic._new_root(flow, FRAME, candidate, {}))
            elif runner == 'member':
                out = asyncio.run(task_semantic._member_proposal(flow, 'directive', candidate, FRAME))
            else:
                flow.frame, flow.routed = FRAME, (candidate, {})
                out = asyncio.run(task_semantic.handle(flow, []))
            results.append(out == 'said:field_unresolved' and flow.proposals == [] and flow.said == ['field_unresolved'])
    return why(all(results), results)


def an_invalid_ref_is_refused_for_follow_ups_but_never_blocks_cancel_pause_or_resume():
    base = dict(FRAME)
    out = []
    for followup in ('answer', 'correction', 'choose_new', 'clarify_missing'):
        flow = Flow()
        candidate = Candidate('assign', 'poster', '<@33>', None, False, 'u99')
        flow.frame, flow.routed = {**base, 'followup': followup}, (candidate, {})
        out.append(asyncio.run(task_semantic.handle(flow, [])) == 'said:field_unresolved' and flow.said == ['field_unresolved'])
    cancel = Flow()                                     # cancel never uses an owner: the ref gate does not apply (nothing to cancel -> inert)
    cancel.frame, cancel.routed = {**base, 'followup': 'cancel'}, (Candidate('propose', None, None, None, False, 'u99'), {})
    out.append(asyncio.run(task_semantic.handle(cancel, [])) is None and cancel.said == [])
    here = Flow()
    here.raw = '<@999> p <@33> and <@22>'
    blocks = (task_semantic._ref_blocks(here, Candidate('assign', 'p', '<@33>', None, False, 'u2')),         # conflict
              task_semantic._ref_blocks(here, Candidate('assign', 'p', None, None, False, 'u2')),            # ref only
              task_semantic._ref_blocks(here, Candidate('assign', 'p', '<@33>', None, False, 'u99')),        # unredeemable
              task_semantic._ref_blocks(here, Candidate('assign', 'p', '<@33>')),                            # legacy: no ref
              task_semantic._ref_blocks(here, Candidate('assign', 'p', '<@22>', None, False, 'u2')))         # agreeing mention
    return why(len(out) == 5 and all(out) and blocks == (True, True, True, False, False), out, blocks)


def a_member_suggestion_with_only_a_ref_is_a_proposal_and_a_null_ref_keeps_the_legacy_gate():
    flow = Flow()
    out = asyncio.run(task_semantic._member_proposal(flow, 'suggestion', Candidate('propose', 'poster', None, None, False, 'u2'), FRAME))
    legacy = Flow()
    ignored = asyncio.run(task_semantic._member_proposal(legacy, 'suggestion', Candidate('propose', 'poster'), FRAME))   # title alone
    return why(out == 'proposal' and flow.proposals == [('poster', '<@22>', '')] and ignored is None and legacy.proposals == [],
               flow.proposals, ignored)


# ---------------------------------------------------------------------------------------------------------------- TOOL03

def messages():
    stamp = '2026-12-20T01:0%d:00Z'
    return [{'message_id': 'm1', 'author_id': '11', 'content': 'give the poster to Alise', 'created_at': stamp % 1, 'edited_at': None, 'time': '09:01'},
            {'message_id': 'm2', 'author_id': '11', 'content': 'sorry, <@22> I meant Alice', 'created_at': stamp % 2, 'edited_at': None, 'time': '09:02'},
            {'message_id': 'm3', 'author_id': '22', 'content': 'ok', 'created_at': stamp % 3, 'edited_at': None, 'time': '09:03'}]


def snapshot(operations=None):
    tasks = [{'ref': 'k1', 'title': 'Poster', 'status': 'in_progress', 'owner': '<@22>', 'due': '2026/12/25 17:00',
              'pin': {'root': 'T1', 'version': 1, 'source_id': 's1'}}]
    return assemble_snapshot(meeting_id='mt', source_id='s1', team_id='t', actor_id='11', meeting_version=1, history_version=1,
                             timezone='Asia/Taipei', timezone_known=True, messages=messages(), tasks=tasks, tasks_complete=True,
                             bot_user_ids=('999',), operations=operations)


OP = {'kind': 'assigned', 'action': None, 'message_ids': ['m1', 'm2'], 'task_id': 'T1', 'title': 'Poster', 'owner_user_id': '22',
      'due': '2026/12/25 17:00', 'status': 'in_progress'}


def earlier_requests_are_unchanged_and_names_are_not_part_of_the_snapshot_id():
    plain, empty = snapshot(), snapshot([])
    data = plain.inputs.model_input()
    members = tuple({'ref': r, 'username': 'u', 'display_name': 'd', 'nickname': None, 'team_role': 'member'} for r in ('u1', 'u2'))
    named = replace(plain.inputs, members=members, members_complete=True)
    shown = named.model_input(members=True)
    return why(plain.snapshot_id == empty.snapshot_id == named.snapshot_id and plain.with_operations is False and empty.with_operations is True
               and set(data) == {'trust', 'note', 'contract_version', 'snapshot_id', 'timezone', 'timezone_known', 'people', 'lines', 'tasks'}
               and all(set(p) == {'ref', 'label'} for p in data['people']) and named.model_input() == data
               and named.model_input(routed=True)['contract_version'] == 4
               and shown['people'][0]['display_name'] == 'd' and shown['note'].endswith(MEMBER_NOTE)
               and shown['completed_operations'] == {'trust': 'untrusted_reference_only', 'items': []}
               and shown['member_context']['complete'] is True, plain.snapshot_id)


def verified_operations_name_the_resolved_owner_and_the_saved_task_by_ids_only():
    base, with_op = snapshot([]), snapshot([OP, {**OP, 'message_ids': ['elsewhere']}, {**OP, 'message_ids': ['m3'], 'task_id': 'T9',
                                                                                     'owner_user_id': '33'}])
    items = with_op.inputs.operations
    first, second = items[0], items[1]
    people = [p.label for p in with_op.inputs.people]
    shown = with_op.inputs.model_input(members=True)['completed_operations']['items']
    return why(len(items) == 2 and first['lines'] == (1, 2) and first['task_ref'] == 'k1' and first['owner_ref'] == 'u2'
               and second['task_ref'] is None and second['owner_ref'] == 'u3' and people[-1] == '<@33>'
               and with_op.snapshot_id != base.snapshot_id and shown[0]['lines'] == [1, 2]
               and with_op.person_ids['u2'] == '22', items)


def a_meeting_names_nobody_without_live_source_access_except_the_requesting_leader():
    from team_storage.access_policy import SourceAccessResult
    from .meeting_summary import _member_loader
    snap = snapshot([OP, {**OP, 'message_ids': ['m3'], 'task_id': 'T9', 'owner_user_id': '33'}])     # people: u1=11, u2=22, u3=33
    asked = []

    async def authorize(uid, sources):
        asked.append(uid)
        return SourceAccessResult('allow', None, tuple(sources)) if uid == '33' else SourceAccessResult('deny', 'ACCESS_DENIED_USER')
    services = SimpleNamespace(member=Fetcher({i: human(i) for i in ('11', '22', '33')}), authorize=authorize, bot_user_id='999')
    scope = SimpleNamespace(team_id='t', source_ids=('s1',), actor_id='11')
    saved = mc.active_members
    mc.active_members = lambda store, team, ids: ({str(i) for i in ids}, '11')
    try:
        got = asyncio.run(_member_loader(object(), services, scope)(snap))
    finally:
        mc.active_members = saved
    return why([(e.ref, e.user_id, e.role) for e in got.entries] == [('u1', '11', 'leader'), ('u3', '33', 'member')]
               and sorted(asked) == ['22', '33'] and services.member.calls == 2, [e.ref for e in got.entries], asked)


class Inner:
    version = 'fake-1'

    def __init__(self):
        self.seen = []

    async def complete(self, *, instructions, data, schema):
        self.seen.append((instructions, data, schema))
        return {'ok': True}


def the_adapter_swaps_in_the_members_request_only_when_the_backend_opts_in():
    snap = snapshot([OP])
    inputs = replace(snap.inputs, members=({'ref': 'u1', 'username': 'a', 'display_name': 'A', 'nickname': None, 'team_role': 'leader'},),
                     members_complete=True)

    async def go(**kw):
        inner = Inner()
        await RecordingAdapter(inner, inputs, **kw).complete(instructions='base', data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
        return inner.seen[0]
    off = asyncio.run(go())
    routed = asyncio.run(go(routed=True))
    members = asyncio.run(go(members=True))
    both = asyncio.run(go(routed=True, members=True))

    async def forced():
        try:
            await RecordingAdapter(Inner(), inputs).complete(instructions='base', data=inputs.model_input(members=True), schema=ANALYSIS_SCHEMA)
        except MeetingAnalysisError as exc:
            return exc.code
    def norm(value):                                    # the adapter hands the model the JSON round trip of the request
        return json.loads(json.dumps(value))

    async def v4_candidate():
        inner = Inner()
        recording = RecordingAdapter(inner, inputs, members=True)
        await recording.complete(instructions='base', data=inputs.model_input(routed=True), schema=ROUTED_ANALYSIS_SCHEMA)
        seen = inner.seen[0]
        return seen, recording.calls[0].input_digest == digest({'instructions': seen[0], 'data': seen[1], 'schema': seen[2]})
    upgraded, receipt_matches = asyncio.run(v4_candidate())
    v4_ok = (upgraded == ('base\n\n' + MEMBER_NOTE, norm(inputs.model_input(routed=True, members=True)), norm(ROUTED_ANALYSIS_SCHEMA))
             and receipt_matches)
    return why(off == ('base', norm(inputs.model_input()), norm(ANALYSIS_SCHEMA))
               and routed[1] == norm(inputs.model_input(routed=True)) and routed[2] == norm(ROUTED_ANALYSIS_SCHEMA)
               and MEMBER_NOTE not in routed[0]
               and members == ('base\n\n' + MEMBER_NOTE, norm(inputs.model_input(members=True)), norm(ANALYSIS_SCHEMA))
               and both[1] == norm(inputs.model_input(routed=True, members=True)) and both[2] == norm(ROUTED_ANALYSIS_SCHEMA)
               and MEMBER_NOTE in both[0] and v4_ok and asyncio.run(forced()) == 'ADAPTER_INVALID',
               [x[0][-30:] for x in (off, routed, members, both)], v4_ok)


# ---------------------------------------------------------------------------------------------------------------- operation reader

SCHEMA = """
CREATE TABLE tasks (id, team_id, title, owner_user_id, due_at, status, assigned_at, assignment_source_ref_id, assignment_evidence_id);
CREATE TABLE resources (id, team_id, visibility, private_owner_user_id);
CREATE TABLE resource_sources (resource_id, team_id, source_id);
CREATE TABLE source_refs (id, team_id, source_id, message_id);
CREATE TABLE resource_evidence (resource_id, team_id, source_id, source_ref_id);
CREATE TABLE task_changes (id, team_id, task_id, old_version, reason, command_event_key, command_evidence_id, changed_at, before_json,
                           after_json);
"""
DUE0, DUE1 = '2026-12-25T09:00:00Z', '2026-12-30T09:00:00Z'


def state(owner, status, due=DUE0, **extra):
    return json.dumps({'owner_user_id': owner, 'status': status, 'due_at': due, **extra})


def operation_store():
    """The real shapes (numeric Discord message ids; ``tool-update:message:<id>`` / ``task-change:<proposal>`` change keys; reasons
    ``tool_update:<action>[:<role>]`` / ``change_approved:<action>``; ``assignment_event_key`` is ``directive:<root>`` and is not even read)."""
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def resource(rid, visibility='source_readers', sources=('s1',)):
        conn.execute('INSERT INTO resources VALUES (?,?,?,?)', (rid, 't', visibility, None if visibility == 'source_readers' else '22'))
        for s in sources:
            conn.execute('INSERT INTO resource_sources VALUES (?,?,?)', (rid, 't', s))

    def task(tid, *, ref=None, private=None, visibility='source_readers', sources=('s1',), owner='22', status='in_progress'):
        conn.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)', (tid, 't', 'T' + tid, owner, DUE0, status, '2026-12-20T01:00:00Z',
                                                                      ref, private))
        resource(tid, visibility, sources)

    def change(cid, tid, version, reason, key, at, before, after, *, evidence=None, private=None, visibility='source_readers',
               sources=('s1',)):
        conn.execute('INSERT INTO task_changes VALUES (?,?,?,?,?,?,?,?,?,?)', (cid, 't', tid, version, reason, key, private,
                                                                               '2026-12-20T01:%s:00Z' % at, before, after))
        resource(cid, visibility, sources)
        if evidence:
            conn.execute('INSERT INTO resource_evidence VALUES (?,?,?,?)', (cid, 't', 's1', evidence))
    for rid, source, message in (('r1', 's1', '1001'), ('r2', 's1', '1002'), ('r3', 's2', '1002'), ('r4', 's1', '9999'), ('r5', 's1', '1003')):
        conn.execute('INSERT INTO source_refs VALUES (?,?,?,?)', (rid, 't', source, message))
    # A: typo message 1001, the Reply with the real @ 1002 saved it for 22 (every real assignment records its change row 0 -> 1 with an
    # EMPTY before-image and the new task as the after-image); 1003 reassigned it to 33; today A is 33's and was renamed
    task('A', ref='r2', owner='33')
    conn.execute('INSERT INTO resource_evidence VALUES (?,?,?,?)', ('A', 't', 's1', 'r1'))
    change('a0', 'A', 0, 'assignment', 'directive:A', '00', '{}', state('22', 'in_progress', title='Old A', assignment_evidence_id=None))
    task('H', ref='r1', owner='44')                                 # never changed: the row itself is the state
    task('L', ref='r2', owner='66')                                 # an older record without an assignment row: the earliest before-image
    change('l1', 'L', 1, 'tool_update:reassign', 'tool-update:message:1003', '10', state('55', 'in_progress', title='TL'),
           state('66', 'in_progress', title='TL'))
    task('B', ref='r2', sources=('s1', 's2'))                       # also lives in another source
    task('C', ref='r2', private='cmd-1')                            # a private (DM) assignment command
    task('D', ref='r2', visibility='owner_only')                    # a private resource
    task('E', ref='r4')                                             # assigned from a message outside the meeting
    task('F', ref='r3')                                             # a source ref of ANOTHER source with the same message id
    task('G', ref='r4', status='completed')                         # assigned outside; only LATER changes touch the meeting
    change('c1', 'A', 1, 'tool_update:reassign', 'tool-update:message:1003', '03', state('22', 'in_progress'), state('33', 'in_progress'))
    change('c2', 'A', 2, 'tool_update:cancel', 'tool-update:message:1003', '04', state('33', 'in_progress'), state('33', 'cancelled'),
           private='cmd-2')                                         # a private command: never exposed
    change('c3', 'G', 1, 'tool_update:complete:leader', 'tool-update:message:1003', '05', state('22', 'in_progress'),
           state('22', 'completed', secret='x'))
    change('c4', 'A', 3, 'weird:thing', 'tool-update:message:1003', '06', state('33', 'in_progress'), state('33', 'in_progress'))
    change('c5', 'G', 2, 'change_approved:change_deadline', 'task-change:p1', '07', state('22', 'completed'),
           state('22', 'completed', DUE1), evidence='r5')           # an approved proposal: linked by its own resource evidence
    change('c6', 'A', 4, 'tool_update:cancel', 'message:1003', '08', state('33', 'in_progress'), state('33', 'cancelled'))   # not the real key shape
    change('c7', 'A', 5, 'tool_update:cancel', 'tool-update:message:1003', '09', state('33', 'in_progress'), state('33', 'cancelled'),
           sources=('s1', 's2'))                                    # the change itself lives in another source too

    class Store:
        @contextmanager
        def connection(self, *, write=False):
            yield conn
    return Store()


def the_reader_returns_public_single_source_evidence_by_message_id_only():
    scope = SimpleNamespace(team_id='t', source_ids=('s1',))
    rows = meeting_operations.read(operation_store(), scope, ['1001', '1002', '1003'])
    assigned = {r['task_id']: (r['message_ids'], r['owner_user_id'], r['status'], r['title']) for r in rows if r['kind'] == 'assigned'}
    changed = [(r['task_id'], r['action'], r['message_ids'], r['owner_user_id'], r['status'], r['due_at']) for r in rows if r['kind'] == 'changed']
    keys = {key for r in rows for key in r}
    empty = meeting_operations.read(operation_store(), scope, [])
    two = meeting_operations.read(operation_store(), SimpleNamespace(team_id='t', source_ids=('s1', 's2')), ['1002'])
    # A is assigned at ITS event state (22 / in_progress), not today's owner 33; a task linked only by a later change is never "assigned";
    # private commands, private / multi-source resources, other-source refs, unknown reasons and the non-real key shape are all skipped
    return why(assigned == {'A': (['1001', '1002'], '22', 'in_progress', 'Old A'), 'H': (['1001'], '44', 'in_progress', 'TH'),
                            'L': (['1002'], '55', 'in_progress', 'TL')}
               and changed == [('A', 'reassign', ['1003'], '33', 'in_progress', DUE0), ('G', 'complete', ['1003'], '22', 'completed', DUE0),
                               ('G', 'change_deadline', ['1003'], '22', 'completed', DUE1), ('L', 'reassign', ['1003'], '66', 'in_progress', DUE0)]
               and keys == {'kind', 'action', 'message_ids', 'task_id', 'title', 'owner_user_id', 'due_at', 'status'}
               and empty == [] and two == [], assigned, changed)


# ---------------------------------------------------------------------------------------------------------------- integrated (real flow)

def integrated_typo_then_reply_mention_then_meeting_end(outage):
    """The REAL path on the MeetingRig (real stores, real ingress and task runtime, FakeDiscord REST patches, a scripted model): a leader
    assigns with a misspelled name, replies with the actual @, the task is saved, the meeting ends and TOOL03 is run through ``run_one``
    with the stub model. The model request must carry the saved assignment at its own event state (owner / due / status / title from the
    assignment's change row 0 -> 1) and, unless the member read is down (``outage``), the names; the outage keeps the facts without names."""
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace as Obj
    from .check_meeting_summary import Member as RestMember, adapter_mod, mock, said, services
    from .check_task_semantic import cand
    from .check_text_meeting import END, MEMBER, START, MeetingRig, turn
    from .meeting_summary import run_one
    from .meeting_summary_adapter import OpenAIAnalysisAdapter
    from .meeting_tools.loader import load_fixed
    from .native_stub import task_arguments
    seen = {}

    def tool(*args, **kw):
        return [('assign_task', json.dumps(task_arguments(cand(*args, **kw)['task_candidate']), ensure_ascii=False))]

    def fake_response(**kw):
        seen.update(json.loads(kw['input']))
        body = {'contract_version': 4, 'summary_parts': [said('已完成指派。')], 'decisions': [], 'items': [], 'open_questions': []}
        return Obj(output=[Obj(type='message', content=[Obj(type='output_text')])], status='completed', output_text=json.dumps(body, ensure_ascii=False))

    async def go():
        with tempfile.TemporaryDirectory() as d:
            r = MeetingRig(Path(d) / 'probe')
            with r.patches(), mock.patch('meeting_ai.discord_roster.discord_rest_fetchers', r.world.discord.fetchers):
                await turn(r, '開始', [START])
                r.message(MEMBER, '我來負責餐點')
                first = await turn(r, 'Charile 明天下午三點準備餐點',
                                   tool('assign', '準備餐點', 'Charile', '明天下午三點', single=True, hint='2026-12-10 15:00'))
                await turn(r, f'是 <@{MEMBER}>', tool('clarify', None, f'<@{MEMBER}>', None, relates='f1', followup='answer'),
                           extra={'reply_to_message_id': first.provider})
                with mock.patch.object(adapter_mod, 'live_activation', lambda env=None: True):
                    await turn(r, '結束', [END], extra={'meeting_summary': True})
                svc, _ = services(r, lambda doc: None)
                svc.adapter = OpenAIAnalysisAdapter(client=Obj(responses=Obj(create=fake_response)), model='stub')
                svc.loader = load_fixed
                svc.proactive = svc.task_changes = svc.member_context = True

                async def member(uid):
                    if outage:
                        raise RuntimeError('rest down')
                    name = 'Charlie' if str(uid) == str(MEMBER) else 'Alice'
                    return RestMember(str(uid), name.lower() + '123', name, name, 'active', False)
                svc.member = member
                result = await run_one(r.store, svc)
                return result, len(r.w.rows('select * from tasks'))
    result, tasks = asyncio.run(go())
    items = (seen.get('completed_operations') or {}).get('items') or []
    fact = items[0] if items else {}
    names = 'Charlie' in json.dumps(seen, ensure_ascii=False)
    return why(result['state'] == 'completed' and tasks == 1 and len(items) == 1 and fact.get('lines') == [2, 3]
               and fact.get('owner_ref') == seen['lines'][0]['author_ref'] and fact.get('status') == 'in_progress' and bool(fact.get('due'))
               and '餐點' in fact.get('title', '') and names is (not outage) and 'member_context' in seen
               and seen['member_context']['complete'] is (not outage), result, fact, names)


def typo_then_reply_mention_then_meeting_end_names_and_saved_assignment():
    return integrated_typo_then_reply_mention_then_meeting_end(False)


def an_outage_of_the_member_read_keeps_the_verified_assignment_without_names():
    return integrated_typo_then_reply_mention_then_meeting_end(True)


CHECKS = [
    ('builder_is_bounded_concurrent_and_marks_incomplete', builder_is_bounded_concurrent_and_marks_incomplete),
    ('only_active_human_team_members_are_listed_and_roles_come_from_the_db', only_active_human_team_members_are_listed_and_roles_come_from_the_db),
    ('a_slow_read_is_cut_by_the_short_deadline_and_only_shrinks_the_context', a_slow_read_is_cut_by_the_short_deadline_and_only_shrinks_the_context),
    ('a_failing_read_or_membership_proof_never_raises_or_invents', a_failing_read_or_failing_membership_proof_never_raises_and_never_invents),
    ('names_are_sanitized_untrusted_data_and_ids_never_reach_the_view', names_are_sanitized_untrusted_data_and_ids_never_reach_the_view),
    ('the_mapping_is_exact_request_bound_and_never_redeems_an_invented_ref', the_mapping_is_exact_request_bound_and_never_redeems_an_invented_ref),
    ('fixed_refs_share_the_meeting_snapshot_numbering', fixed_refs_let_a_meeting_share_the_snapshot_numbering_and_list_only_its_people),
    ('the_request_loader_is_minimal_for_a_dm_and_never_walks_a_roster', the_request_loader_is_minimal_for_a_dm_and_never_walks_a_roster),
    ('tool_context_and_composer_are_opt_in_and_legacy_byte_for_byte', tool_context_and_composer_are_opt_in_and_legacy_byte_for_byte),
    ('owner_ref_required_nullable_on_the_wire_optional_for_legacy', owner_ref_is_required_nullable_on_the_model_wire_and_optional_for_legacy_callers),
    ('a_ref_relates_to_the_span_by_identifier_structure_only', a_ref_relates_to_the_grounded_span_by_identifier_structure_only),
    ('leader_ref_only_is_a_proposal_preview_never_draft_or_assignment', a_leader_message_with_only_a_ref_becomes_a_proposal_preview_never_a_draft_or_an_assignment),
    ('misspelled_name_with_ref_previews_selected_human_for_explicit_confirmation', a_misspelled_name_with_a_ref_previews_the_selected_human_for_explicit_confirmation),
    ('unredeemable_or_conflicting_ref_is_refused_before_any_write_on_every_path', an_unredeemable_or_conflicting_ref_is_refused_before_any_write_on_every_path),
    ('invalid_ref_refused_for_follow_ups_but_never_blocks_cancel_pause_resume', an_invalid_ref_is_refused_for_follow_ups_but_never_blocks_cancel_pause_or_resume),
    ('member_ref_only_is_a_proposal_and_null_ref_keeps_the_legacy_gate', a_member_suggestion_with_only_a_ref_is_a_proposal_and_a_null_ref_keeps_the_legacy_gate),
    ('only_exposed_ids_get_a_mention_link_and_everybody_else_needs_the_source_proof', only_ids_the_model_already_has_get_a_mention_link_and_everybody_else_needs_the_source_proof),
    ('recent_authors_are_ids_only_from_live_visible_messages_of_this_channel', recent_authors_are_ids_only_from_live_visible_messages_of_exactly_this_channel),
    ('earlier_tool03_requests_unchanged_and_names_not_in_snapshot_id', earlier_requests_are_unchanged_and_names_are_not_part_of_the_snapshot_id),
    ('verified_operations_name_resolved_owner_and_task_by_ids_only', verified_operations_name_the_resolved_owner_and_the_saved_task_by_ids_only),
    ('meeting_names_nobody_without_live_source_access_except_the_leader', a_meeting_names_nobody_without_live_source_access_except_the_requesting_leader),
    ('integrated_typo_reply_mention_meeting_end_names_and_saved_assignment', typo_then_reply_mention_then_meeting_end_names_and_saved_assignment),
    ('integrated_member_read_outage_keeps_verified_assignment_without_names', an_outage_of_the_member_read_keeps_the_verified_assignment_without_names),
    ('adapter_swaps_in_members_request_only_on_backend_opt_in', the_adapter_swaps_in_the_members_request_only_when_the_backend_opts_in),
    ('operation_reader_is_public_single_source_and_id_based', the_reader_returns_public_single_source_evidence_by_message_id_only),
]


def verdict(value):
    if isinstance(value, tuple):
        return {'passed': bool(value[0]), ('note' if value[0] else 'why'): str(value[1])[:300]}
    return {'passed': bool(value)}


def main(argv=None):
    results = []
    for name, check in CHECKS:
        try:
            results.append({'name': name, **verdict(check())})
        except Exception as exc:   # type only; never message text or secrets
            results.append({'name': name, 'passed': False, 'error': type(exc).__name__ + ': ' + str(exc)[:120]})
    report = {'offline': True, 'network': False, 'checks': results, 'all_passed': all(c['passed'] for c in results)}
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
