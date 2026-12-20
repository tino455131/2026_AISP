"""Offline, isolated checks of the shared task SERVICE core (``team_storage.task_origin``).

    python -m meeting_ai.check_task_origin

No network, no model, no real database: a tiny in-memory SQLite holds only the tables the service reads, a fake store records the
single persistence call, and the currentness probe (which reads the message archive) is the one thing patched. This pins the
service contract in isolation (real ``ExecutionScope`` / ``ProjectSnapshot`` only, no private owner, leader + scope, evidence-derived
origin, currentness, apply / replay / conflict / ambiguous, multi-message provenance, label validation, no language, no injectable
bypass on the write path); the REAL-database, both-direction checks (meeting origin first / channel first, closed tasks, edited
evidence, same-title disambiguation) are in ``check_task_semantic``. Exit code 0 only if every fact holds.
"""
import inspect
import sqlite3
import sys
from unittest import mock

from team_storage import task_directive, task_origin as origin
from team_storage.common import StorageError, identity
from team_storage.evidence import ProjectSnapshot
from team_storage.tool_operations import ExecutionScope

TEAM, OTHER_TEAM = identity('guild', '10'), identity('guild', '11')
SRC, SRC2, FOREIGN = 'src-a', 'src-b', 'src-foreign'
ACTOR, OTHER_AUTHOR, MEMBER = '100', '200', '300'
DUE = '2026-12-10T07:00:00.000Z'
EVENT = 'message:555'


class FakeStore:
    """The few TeamStore methods the service uses: the leader check, the task sources and THE one persistence call."""

    def __init__(self):
        self.sources, self.writes = {}, []

    @staticmethod
    def leader(c, team, actor):
        if actor != ACTOR:
            raise StorageError('ROLE_REQUIRED')

    def source_ids(self, c, resource_id, team):
        return list(self.sources.get(resource_id, ()))

    def _assign_task_in_transaction(self, c, team, actor, title, description, owner, due, *, task_id, fingerprint, source_ids,
                                    assignment_event_key, source_ref_id, **kw):
        self.writes.append({'task_id': task_id, 'event_key': assignment_event_key, 'source_ref_id': source_ref_id,
                            'sources': tuple(source_ids), 'fingerprint': fingerprint, 'proposal_id': kw.get('proposal_id'),
                            'meeting_id': kw.get('meeting_id', 'NOT FORWARDED')})
        c.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?)', (task_id, team, title, owner, due, 'in_progress'))
        self.sources[task_id] = tuple(source_ids)
        return dict(c.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())


def database():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE tasks(id TEXT, team_id TEXT, title TEXT, owner_user_id TEXT, due_at TEXT, status TEXT)')
    c.execute('CREATE TABLE source_refs(id TEXT, team_id TEXT, source_id TEXT, message_id TEXT, author_id TEXT)')
    c.execute('CREATE TABLE meetings(id TEXT, team_id TEXT, source_id TEXT)')
    c.execute('CREATE TABLE sources(id TEXT, team_id TEXT, history_version INTEGER, availability TEXT)')
    c.execute('CREATE TABLE resource_evidence(resource_id TEXT, team_id TEXT, source_id TEXT, source_ref_id TEXT)')
    # P0-B: the shared writers look up the origin's (here: absent) batch manifest
    c.execute('CREATE TABLE operation_requests(id TEXT, team_id TEXT, idempotency_key TEXT, tool_name TEXT, actor_id TEXT, '
              'request_digest TEXT, result_json TEXT, created_at TEXT)')
    c.executemany('INSERT INTO sources VALUES (?,?,?,?)', [(s, TEAM, 1, 'present') for s in (SRC, SRC2, FOREIGN)])
    c.executemany('INSERT INTO source_refs VALUES (?,?,?,?,?)', [
        ('ev-channel', TEAM, SRC, '555', ACTOR),            # the channel capture of the origin message
        ('ev-meeting', TEAM, SRC, '555', ACTOR),            # a meeting capture of the SAME message (another evidence id)
        ('ev-other-msg', TEAM, SRC, '556', ACTOR),          # another message
        ('ev-other-src', TEAM, SRC2, '555', ACTOR),         # same message id in another source
        ('ev-quoted', TEAM, SRC, '540', OTHER_AUTHOR),      # supporting context written by someone else
        ('ev-foreign-author', TEAM, SRC, '557', OTHER_AUTHOR),
        ('ev-foreign-src', TEAM, FOREIGN, '558', ACTOR),
        ('ev-foreign-team', OTHER_TEAM, SRC, '559', ACTOR),
        ('ev-member', TEAM, SRC, '560', MEMBER)])
    c.executemany('INSERT INTO meetings VALUES (?,?,?)', [('meeting-7', TEAM, SRC), ('meeting-other-src', TEAM, SRC2),
                                                          ('meeting-other-team', OTHER_TEAM, SRC)])
    return c


def execution(actor=ACTOR, sources=(SRC, SRC2), team=TEAM):
    guild = '10' if team == TEAM else '11'
    return ExecutionScope(guild, team, 'user', actor, EVENT, tuple(sources))


ALL = ('ev-channel', 'ev-meeting', 'ev-other-msg', 'ev-other-src', 'ev-quoted', 'ev-foreign-author', 'ev-foreign-src',
       'ev-foreign-team', 'ev-member')
IN_SRC = ('ev-channel', 'ev-meeting', 'ev-other-msg', 'ev-quoted', 'ev-foreign-author', 'ev-member')   # evidence rows inside SRC


def snapshot(*captured, sources=(SRC,), evidence=None, team=TEAM, private=()):
    return ProjectSnapshot(team, tuple((s, 1) for s in sources), tuple(evidence if evidence is not None else captured), tuple(captured),
                           tuple(private))


def stale(*ids):
    """A fake currentness probe (the real one reads the message archive): the listed evidence ids were edited / deleted."""
    def probe(c, team, evidence_id, author):
        if evidence_id in ids:
            raise StorageError('INVALID_EVIDENCE')
    return probe


def refused(call, code='INVALID_EVIDENCE'):
    try:
        call()
    except StorageError as exc:
        return str(exc.error_code) == code
    return False


def facts_for(*, owner='32', due=DUE, title='整理逐字稿', sources=(SRC,), fingerprint='fp'):
    return origin.AssignmentFacts(title=title, owner=owner, due=due, fingerprint=fingerprint, sources=tuple(sources))


def main():
    facts = {}
    c, scope = database(), execution()
    snap = snapshot(*ALL, sources=(SRC, SRC2, FOREIGN))                  # identity checks only read the snapshot's captured set
    ok = stale()                                                         # every message is still current

    # ---- identity: ONE origin per authoring message, whatever the entry, the evidence row, the meeting or the wording
    channel = origin.origin_from_evidence(c, scope, snap, 'ev-channel', current=ok)
    meeting = origin.origin_from_evidence(c, scope, snap, 'ev-meeting', supporting=('ev-quoted', 'ev-channel'), meeting_id='meeting-7', current=ok)
    facts['same_message_same_root_event_key_and_task_id_across_entries_and_meetings'] = (
        channel.root == meeting.root and channel.event_key == meeting.event_key and channel.task_id == meeting.task_id
        and channel.meeting_id is None and meeting.meeting_id == 'meeting-7')
    facts['other_message_or_other_source_is_another_origin'] = (
        origin.origin_from_evidence(c, scope, snap, 'ev-other-msg', current=ok).root != channel.root
        and origin.origin_from_evidence(c, scope, snap, 'ev-other-src', current=ok).root != channel.root)
    facts['keys_equal_the_channel_flow_keys_so_one_task_row_guards_every_entry'] = (
        channel.root == task_directive.tp.command_key(TEAM, SRC, '555') and channel.event_key == 'directive:' + channel.root
        and channel.task_id == identity(TEAM, 'assignment', 'directive:' + channel.root)
        and task_directive.origin.assignment_task_id is origin.assignment_task_id)
    facts['multi_message_provenance_is_kept_primary_first_with_all_sources'] = (
        meeting.evidence_ids == ('ev-meeting', 'ev-quoted', 'ev-channel') and channel.evidence_ids == ('ev-channel',)
        and meeting.source_ids == (SRC,))
    facts['no_public_claim_no_injectable_bypass_on_the_write_path_and_no_origin_from_loose_parameters'] = (
        not hasattr(origin, 'claim') and 'current' not in inspect.signature(origin.commit_assignment).parameters
        and list(inspect.signature(origin.TaskOrigin).parameters)[:4] == ['team_id', 'source_id', 'message_id', 'root'])

    # ---- trusted, CURRENT evidence only: nothing a model could name is accepted
    facts['primary_evidence_must_be_captured_authored_by_the_actor_in_scope_and_current'] = (
        refused(lambda: origin.origin_from_evidence(c, scope, snapshot(), 'ev-channel', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-foreign-author', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-foreign-src', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-foreign-team', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'model-invented-id', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, None, current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', current=stale('ev-channel'))))
    facts['supporting_evidence_must_be_captured_same_team_in_scope_and_current'] = (
        refused(lambda: origin.origin_from_evidence(c, scope, snapshot('ev-channel'), 'ev-channel', supporting=('ev-quoted',), current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', supporting=('ev-foreign-team',), current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', supporting=('ev-foreign-src',), current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', supporting=('nope',), current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', supporting=('ev-quoted',), current=stale('ev-quoted'))))
    facts['meeting_label_is_bounded_printable_and_must_name_a_meeting_of_this_team_and_source'] = (
        refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='', current=ok), 'INVALID_ARGUMENT')
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='x' * 81, current=ok), 'INVALID_ARGUMENT')
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='a\nb', current=ok), 'INVALID_ARGUMENT')
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id=7, current=ok), 'INVALID_ARGUMENT')
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='unknown-meeting', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='meeting-other-src', current=ok))
        and refused(lambda: origin.origin_from_evidence(c, scope, snap, 'ev-channel', meeting_id='meeting-other-team', current=ok)))

    # ---- THE service: apply once, replay / conflict / ambiguous afterwards (open or closed), leader + scope on every write
    store = FakeStore()
    csnap = snapshot(*IN_SRC)                                           # the execution observed exactly the origin source

    def commit(evidence='ev-channel', *, scope_=None, snapshot_=None, facts_=None, probe=ok, **kw):
        with mock.patch.object(origin, 'validate_current_ref', probe):     # the ONLY way to swap the probe: patching the module
            return origin.commit_assignment(store, c, scope_ or execution(), snapshot_ or csnap, evidence_id=evidence,
                                            facts=facts_ or facts_for(), **kw)

    facts['only_the_current_leader_may_write'] = (
        refused(lambda: commit(scope_=execution(actor=MEMBER)), 'ROLE_REQUIRED')
        and refused(lambda: commit('ev-member', scope_=execution(actor=MEMBER)), 'ROLE_REQUIRED') and not store.writes)
    facts['complete_sources_are_checked_against_evidence_snapshot_and_scope_never_trusted'] = (
        refused(lambda: commit(facts_=facts_for(sources=(FOREIGN,))))                                  # outside the scope
        and refused(lambda: commit(facts_=facts_for(sources=(SRC, FOREIGN))))                           # outside the scope
        and refused(lambda: commit('ev-other-src', snapshot_=snapshot(*ALL[:5], sources=(SRC, SRC2), evidence=IN_SRC + ('ev-other-src',)),
                                   facts_=facts_for(sources=(SRC,))))                                   # evidence source not covered
        and refused(lambda: commit(snapshot_=snapshot(*IN_SRC, sources=(SRC, SRC2)), facts_=facts_for(sources=(SRC,))))   # snapshot source not covered
        and refused(lambda: commit(facts_=facts_for(sources=())), 'INVALID_ARGUMENT')
        and not store.writes)
    facts['a_stale_primary_or_supporting_evidence_writes_nothing'] = (
        refused(lambda: commit(probe=stale('ev-channel'))) and refused(lambda: commit(supporting=('ev-quoted',), probe=stale('ev-quoted')))
        and not store.writes)
    first = commit(supporting=('ev-quoted',), meeting_id='meeting-7', facts_=facts_for(title='標題甲'))
    write = store.writes[0] if store.writes else {}
    linked = {r['source_ref_id'] for r in c.execute('SELECT * FROM resource_evidence WHERE resource_id=?', (channel.task_id,))}
    facts['first_item_of_an_origin_is_applied_once_under_the_origin_keys_with_all_evidence_linked'] = (
        first.state == 'applied' and len(store.writes) == 1 and write.get('task_id') == channel.task_id
        and write.get('event_key') == channel.event_key and write.get('source_ref_id') == 'ev-channel'
        and linked == {'ev-channel', 'ev-quoted'} and first.task['title'] == '標題甲')

    # P59: the VERIFIED meeting label reaches the existing task writer for the task it newly creates (a label, never identity)
    facts['the_verified_meeting_label_is_forwarded_to_the_existing_writer_for_a_new_task'] = write.get('meeting_id') == 'meeting-7'

    # hard preconditions are refused BEFORE any lookup/replay (an existing task of this very origin exists now)
    facts['private_owner_snapshot_never_replays_or_creates'] = (
        refused(lambda: commit(snapshot_=snapshot(*IN_SRC, private=(ACTOR,)))) and refused(lambda: commit('ev-other-msg',
                snapshot_=snapshot(*IN_SRC, private=(ACTOR,)))) and len(store.writes) == 1)
    facts['mixed_team_or_invalid_execution_or_snapshot_is_refused_before_lookup'] = (
        refused(lambda: commit(snapshot_=snapshot(*IN_SRC, team=OTHER_TEAM)))                          # snapshot of another team
        and refused(lambda: commit(scope_=execution(team=OTHER_TEAM)))                                 # scope of another team
        and refused(lambda: commit(scope_=type('Loose', (), {'team_id': TEAM, 'actor_id': ACTOR, 'actor_kind': 'user',
                                                             'source_ids': (SRC,)})()))                 # not a real ExecutionScope
        and refused(lambda: commit(snapshot_=type('Loose', (), {'team_id': TEAM, 'source_ids': (SRC,), 'captured_ids': IN_SRC,
                                                                'private_owner_ids': ()})()))           # not a real ProjectSnapshot
        and refused(lambda: commit(scope_=execution(sources=())))                                      # no scope at all
        and refused(lambda: commit(snapshot_=snapshot(*IN_SRC, sources=(SRC, SRC2)), scope_=execution(sources=(SRC,))))  # snapshot beyond scope
        and len(store.writes) == 1)
    c.execute('UPDATE sources SET history_version=2 WHERE id=?', (SRC,))
    facts['a_changed_source_version_means_the_snapshot_is_no_longer_current'] = refused(lambda: commit(), 'HISTORY_CHANGED') and len(store.writes) == 1
    c.execute('UPDATE sources SET history_version=1 WHERE id=?', (SRC,))

    again = commit('ev-meeting', facts_=facts_for(title='完全不同的標題措辭'))
    facts['same_origin_same_owner_and_due_replays_whatever_the_title_wording_or_evidence_row'] = (
        again.state == 'replay' and again.task['id'] == channel.task_id and again.task['title'] == '標題甲' and len(store.writes) == 1
        and store.writes[0]['meeting_id'] == 'meeting-7')                  # a replay never relabels or edits the existing task
    facts['same_origin_different_owner_or_due_is_an_explicit_conflict_never_a_second_task'] = (
        commit(facts_=facts_for(owner='33')).state == 'conflict' and commit(facts_=facts_for(due='2026-12-11T07:00:00.000Z')).state == 'conflict'
        and commit(facts_=facts_for(owner='33')).task['id'] == channel.task_id and len(store.writes) == 1
        and c.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1)
    facts['several_items_under_one_origin_are_ambiguous_nothing_is_created'] = (
        commit(origin_items=2).state == 'ambiguous' and commit('ev-other-msg', origin_items=3).state == 'ambiguous'
        and refused(lambda: commit(origin_items=0), 'INVALID_ARGUMENT') and refused(lambda: commit(origin_items='2'), 'INVALID_ARGUMENT')
        and len(store.writes) == 1)
    for status in ('completed', 'cancelled'):
        c.execute('UPDATE tasks SET status=? WHERE id=?', (status, channel.task_id))
    facts['a_closed_task_is_still_replayed_for_the_same_origin_and_a_new_origin_is_applied'] = (
        commit().state == 'replay' and commit('ev-other-msg', facts_=facts_for(title='標題甲')).state == 'applied' and len(store.writes) == 2)
    store.sources[channel.task_id] = (SRC, FOREIGN)
    facts['a_task_with_sources_outside_the_scope_is_never_disclosed'] = refused(lambda: commit())

    # ---- no language on the boundary
    source = inspect.getsource(origin)
    facts['boundary_reads_no_text_no_regex_no_similarity'] = (
        not any(token in source for token in ('import re', ' re.', '(re.', 'difflib', 'fuzz', '.lower(', 'casefold', 'startswith',
                                              'title_key', "['title']", '["title"]')))
    facts['channel_flow_uses_the_shared_service_and_no_longer_writes_the_task_row_itself'] = (
        'origin.commit_assignment(' in inspect.getsource(task_directive.assign_from_directive)
        and '_assign_task_in_transaction' not in inspect.getsource(task_directive))

    bad = [name for name, ok_ in facts.items() if not ok_]
    for name, ok_ in facts.items():
        print(('PASS ' if ok_ else 'FAIL ') + name)
    print(f'{len(facts) - len(bad)}/{len(facts)} facts')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
