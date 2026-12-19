"""P59: durable, scoped OPEN QUESTIONS of one meeting (table ``meeting_questions``, migration 007).

What this is NOT: not a task store, not an addressee list, not a workflow. A question belongs to ``team + meeting + source``; it has
no ``target_user_id`` / recipient / default permission and nothing here pings, asks or follows up with anybody (that is P60+).
All task state stays in the shared task / proposal system: a question only keeps an OPTIONAL exact link to a ``task_proposals`` row,
and answering or dismissing it creates, changes or retargets nothing.

Content is the model's P58 structure kept as inert data (question parts, candidates with optional candidate times, real captured
evidence). The backend never reads wording, never picks a candidate and never copies a candidate time anywhere.

Lifecycle reuses the P56 descriptor (``pending_clarification``, adapter ``meeting``): ``{'adapter':'meeting','kind':'question',
'epoch': <teams.version>, 'choice': None | 'resolved' | 'dismissed'}``. A question is EFFECTIVELY ``stale`` (shown without content, never
answerable) when the leadership epoch changed (A -> B -> A included), any of its evidence message was edited or deleted, it has no
evidence, its source is not present, or its optional proposal link no longer lives in exactly its own source. The SAME conditions hide
the content of a finished question (its status and history stay in the row, but nothing is disclosed). Nothing is written to learn
that. Finished questions are final; every change is one compare-and-swap version step.

Writes: ``persist`` runs only inside the transaction of the meeting summary job (so questions, the post and the proposals commit or
roll back together). Reads and answers need a live ``SourceAccessResult`` for exactly the scope's source FIRST (before any read), then
the current leader of the team.
"""
import json

from . import pending_clarification as pc
from .access_policy import SourceAccessResult
from .common import StorageError, canonical, digest, identity
from .evidence import validate_current_ref
from .tool_operations import ExecutionScope

ADAPTER, KIND = 'meeting', 'question'
OUTCOMES = ('resolved', 'dismissed')
MAX_QUESTIONS, MAX_EVIDENCE, MAX_CANDIDATES = 10, 8, 4


def question_id(team, meeting_id, ordinal):
    """Stable id of the ``ordinal``-th open question of a meeting (never derived from any text)."""
    return identity(team, 'meeting-question', '%s:%d' % (meeting_id, ordinal))


def _prose_ok(parts, limit):
    if type(parts) is not list or not 1 <= len(parts) <= limit:
        return False
    for p in parts:
        if type(p) is not dict or set(p) != {'text', 'person_id'} or (p['text'] is None) == (p['person_id'] is None):
            return False
        if p['text'] is not None and type(p['text']) is not str:
            return False
        if p['person_id'] is not None and (type(p['person_id']) is not str or not p['person_id']):
            return False
    return True


def _clean(q):
    """Structural validation of one prepared question (the caller builds it from the validated analysis, never from model ids)."""
    if (type(q) is not dict or set(q) != {'ordinal', 'parts', 'candidates', 'evidence', 'proposal_id'} or type(q['ordinal']) is not int
            or q['ordinal'] < 0 or not _prose_ok(q['parts'], 16) or type(q['candidates']) is not list
            or len(q['candidates']) > MAX_CANDIDATES or type(q['evidence']) is not list or not 1 <= len(q['evidence']) <= MAX_EVIDENCE
            or not (q['proposal_id'] is None or (type(q['proposal_id']) is str and q['proposal_id']))):
        raise StorageError('INVALID_ARGUMENT')
    for cand in q['candidates']:
        if (type(cand) is not dict or set(cand) != {'parts', 'deadline_local'} or not _prose_ok(cand['parts'], 8)
                or not (cand['deadline_local'] is None or type(cand['deadline_local']) is str)):
            raise StorageError('INVALID_ARGUMENT')
    for e in q['evidence']:
        if (type(e) is not dict or set(e) != {'line', 'source_ref_id', 'author_id'} or type(e['line']) is not int or e['line'] < 1
                or type(e['source_ref_id']) is not str or type(e['author_id']) is not str):
            raise StorageError('INVALID_ARGUMENT')
    return q


def _source_present(c, team, source_id):
    row = c.execute('SELECT availability FROM sources WHERE id=? AND team_id=?', (source_id, team)).fetchone()
    return row is not None and row['availability'] == 'present'


def _link_ok(c, store, team, source_id, proposal_id, refs):
    """The optional proposal link is valid only for ONE proposal of this team that lives in exactly this source (no other source is
    ever disclosed through it) and shares an origin message with the question's evidence."""
    if proposal_id is None:
        return True
    if not c.execute('SELECT 1 FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone():
        return False
    if list(store.source_ids(c, proposal_id, team)) != [source_id]:
        return False
    mine = {r['message_id'] for ref in refs
            for r in c.execute('SELECT message_id FROM source_refs WHERE id=? AND team_id=? AND source_id=?', (ref, team, source_id))}
    theirs = {r['message_id'] for r in c.execute(
        'SELECT s.message_id FROM resource_evidence e JOIN source_refs s ON s.id=e.source_ref_id AND s.team_id=e.team_id '
        'WHERE e.resource_id=? AND e.team_id=? AND s.source_id=?', (proposal_id, team, source_id))}
    return bool(mine & theirs)


def link_provable(store, c, team, source_id, proposal_id, refs):
    """The ONE linkage rule (``persist`` and every read use it; a producer may preflight with it): ``proposal_id`` lives in exactly
    ``source_id`` and shares an origin message with the evidence ``refs``. ``None`` (no link) is always fine."""
    return _link_ok(c, store, team, source_id, proposal_id, refs)


def persist(store, c, *, team, meeting_id, source_id, leader_epoch, questions):
    """Write the prepared questions of ONE meeting inside the caller's transaction ``c`` -> the ids (replay: the same ids).

    Every evidence row must be a real, CURRENT capture of this source by its stated author (an edited / deleted message refuses the
    whole call: nothing partial). ``proposal_id`` (optional) must be an existing proposal of this team. Re-persisting the same
    content is a no-op; different content under the same stable id is a ``VERSION_CONFLICT`` (never an overwrite)."""
    if type(leader_epoch) is not int or leader_epoch < 1 or type(questions) is not list or len(questions) > MAX_QUESTIONS:
        raise StorageError('INVALID_ARGUMENT')
    if (not c.execute('SELECT 1 FROM meetings WHERE id=? AND team_id=? AND source_id=?', (meeting_id, team, source_id)).fetchone()
            or not _source_present(c, team, source_id)):
        raise StorageError('INVALID_EVIDENCE')
    now, ids, seen = store.now(), [], set()
    for raw in questions:
        q = _clean(raw)
        if q['ordinal'] in seen:
            raise StorageError('INVALID_ARGUMENT')
        seen.add(q['ordinal'])
        for e in q['evidence']:
            row = c.execute('SELECT source_id FROM source_refs WHERE id=? AND team_id=? AND author_id=?',
                            (e['source_ref_id'], team, e['author_id'])).fetchone()
            if row is None or row['source_id'] != source_id:
                raise StorageError('INVALID_EVIDENCE')
            validate_current_ref(c, team, e['source_ref_id'], e['author_id'])
        if not _link_ok(c, store, team, source_id, q['proposal_id'], [e['source_ref_id'] for e in q['evidence']]):
            raise StorageError('INVALID_EVIDENCE')
        qid = question_id(team, meeting_id, q['ordinal'])
        # the idempotency binding covers the scope (meeting, source), the epoch and the proposal link as well as the content: a
        # replay of the same ordinal with a divergent link / epoch / scope can never succeed
        content = digest({'meeting': meeting_id, 'source': source_id, 'epoch': leader_epoch, 'proposal': q['proposal_id'],
                          'parts': q['parts'], 'candidates': q['candidates'],
                          'evidence': [[e['line'], e['source_ref_id'], e['author_id']] for e in q['evidence']]})
        prior = c.execute('SELECT content_digest FROM meeting_questions WHERE id=? AND team_id=?', (qid, team)).fetchone()
        if prior is not None:
            if prior['content_digest'] != content:
                raise StorageError('VERSION_CONFLICT')
            ids.append(qid)
            continue
        store.insert(c, 'meeting_questions', id=qid, team_id=team, meeting_id=meeting_id, source_id=source_id, ordinal=q['ordinal'],
                     leader_epoch=leader_epoch, status='pending', version=1,
                     descriptor_json=canonical(pc.new(ADAPTER, KIND, leader_epoch)), parts_json=canonical(q['parts']),
                     candidates_json=canonical(q['candidates']), proposal_id=q['proposal_id'], content_digest=content,
                     created_at=now, updated_at=now)
        for n, e in enumerate(q['evidence']):
            store.insert(c, 'meeting_question_evidence', question_id=qid, team_id=team, ordinal=n, line=e['line'],
                         source_ref_id=e['source_ref_id'], author_id=e['author_id'])
        ids.append(qid)
    return ids


# ------------------------------------------------------------------------------------------------ gated reads / answers

def _gate(scope, grant):
    """Structure + the live source grant, BEFORE any database read."""
    if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or not scope.actor_id or not scope.source_ids
            or len(set(scope.source_ids)) != len(scope.source_ids)):
        raise StorageError('INVALID_EVIDENCE')
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(tuple(scope.source_ids))


def _evidence(c, row):
    return [dict(r) for r in c.execute('SELECT ordinal,line,source_ref_id,author_id FROM meeting_question_evidence WHERE question_id=? '
                                       'AND team_id=? ORDER BY ordinal', (row['id'], row['team_id'])).fetchall()]


def _current(c, row, evidence):
    """Every evidence row is a real, CURRENT message of THIS question's source by its stated author. No evidence at all is invalid."""
    if not evidence:
        return False
    for e in evidence:
        try:
            ref = c.execute('SELECT source_id FROM source_refs WHERE id=? AND team_id=? AND author_id=?',
                            (e['source_ref_id'], row['team_id'], e['author_id'])).fetchone()
            if ref is None or ref['source_id'] != row['source_id']:
                return False
            validate_current_ref(c, row['team_id'], e['source_ref_id'], e['author_id'])
        except StorageError:
            return False
    return True


def _effective(c, store, row, epoch):
    """-> (status, evidence rows, visible). ``visible`` is decided for EVERY status, finished ones included: the question's content
    may be shown only while its epoch is the current one, its source is present, ALL its evidence is current (not edited or
    deleted) and its optional proposal link still lives in exactly this source. Otherwise the content is hidden (the historical row
    is kept untouched) and a still-pending question is ``stale``. Nothing is written to learn any of that."""
    evidence = _evidence(c, row)
    try:
        descriptor = json.loads(row['descriptor_json'])
    except ValueError:
        descriptor = None
    visible = (pc.valid(descriptor) and not pc.stale(descriptor, epoch) and _source_present(c, row['team_id'], row['source_id'])
               and _current(c, row, evidence)
               and _link_ok(c, store, row['team_id'], row['source_id'], row['proposal_id'], [e['source_ref_id'] for e in evidence]))
    status = row['status']
    if status == 'pending' and (not visible or not pc.pending(descriptor)):
        status = 'stale'
    return status, evidence, visible


def _view(row, status, evidence, visible):
    base = {'id': row['id'], 'meeting_id': row['meeting_id'], 'ordinal': row['ordinal'], 'version': row['version'], 'status': status}
    if not visible:
        return base                                        # no content (and no proposal id) of a question that can no longer be trusted
    return {**base, 'parts': json.loads(row['parts_json']), 'candidates': json.loads(row['candidates_json']),
            'evidence': [{'line': e['line'], 'source_ref_id': e['source_ref_id'], 'author_id': e['author_id']} for e in evidence],
            'proposal_id': row['proposal_id']}


def _head(c, team, scope, store):
    store.leader(c, team, scope.actor_id)                  # ROLE_REQUIRED unless the CURRENT leader
    head = c.execute('SELECT version FROM teams WHERE id=?', (team,)).fetchone()
    if head is None:
        raise StorageError('INVALID_EVIDENCE')
    return head['version']


def pending_blockers(c, store, team, proposal_id, epoch):
    """P61: how many questions linked to ``proposal_id`` are STILL open and trustworthy right now (effective status ``pending`` with
    visible content: current epoch, current evidence, valid link). A stale / finished question blocks nothing. Pure DB proof on the
    caller's connection: it does not depend on what a bounded model context happened to show, and it reveals no question content."""
    return len(blocker_rows(c, store, team, proposal_id, epoch))


def blocker_rows(c, store, team, proposal_id, epoch):
    """P61: ``[(question id, version)]`` of the questions linked to ``proposal_id`` that are still open and trustworthy (see
    ``pending_blockers``). Ids and versions only: a scoped confirmation can be checked against them without disclosing any content."""
    rows = c.execute("SELECT * FROM meeting_questions WHERE team_id=? AND proposal_id=? AND status='pending' ORDER BY ordinal, id",
                     (team, proposal_id)).fetchall()
    found = []
    for row in rows:
        status, _evidence, visible = _effective(c, store, row, epoch)
        if status == 'pending' and visible:
            found.append((row['id'], row['version']))
    return found


def read(store, scope, grant, meeting_id):
    """The questions of ONE meeting of the scope's source, for the current leader after a live grant. A question whose epoch is not
    current, whose evidence was edited / deleted or whose source / proposal link is no longer valid carries NO content, whatever its
    status (finished ones keep their status and history, but are not disclosed). A missing or non-present source refuses the read."""
    _gate(scope, grant)
    team = scope.team_id
    with store.connection() as c:
        meeting = c.execute('SELECT source_id FROM meetings WHERE id=? AND team_id=? AND source_id IN (%s)' % ','.join('?' * len(scope.source_ids)),
                            (meeting_id, team, *scope.source_ids)).fetchone()
        if meeting is None or not _source_present(c, team, meeting['source_id']):
            raise StorageError('INVALID_EVIDENCE')
        epoch = _head(c, team, scope, store)
        rows = c.execute('SELECT * FROM meeting_questions WHERE team_id=? AND meeting_id=? ORDER BY ordinal', (team, meeting_id)).fetchall()
        return [_view(r, *_effective(c, store, r, epoch)) for r in rows]


def answer(store, scope, grant, question_id_, expected_version, outcome):
    """Close ONE pending question (``resolved`` | ``dismissed``). Compare-and-swap on ``expected_version``. Fails closed (nothing is
    written) for a stale epoch / edited or deleted evidence, a finished question, a version mismatch or a non-leader. It creates,
    changes and retargets no task or proposal."""
    _gate(scope, grant)
    with store.connection(write=True) as c:
        return answer_in_transaction(store, c, scope, question_id_, expected_version, outcome)


def answer_in_transaction(store, c, scope, question_id_, expected_version, outcome):
    """The CAS body of ``answer`` on the caller's write transaction ``c`` (the live grant is the caller's duty, as in ``answer``): the
    SAME checks and the same single version step, so P61 can close a question atomically with the proposal action that settles it."""
    if outcome not in OUTCOMES or type(expected_version) is not int or expected_version < 1 or type(question_id_) is not str:
        raise StorageError('INVALID_ARGUMENT')
    team = scope.team_id
    row = c.execute('SELECT * FROM meeting_questions WHERE id=? AND team_id=?', (question_id_, team)).fetchone()
    if row is None or row['source_id'] not in scope.source_ids:
        raise StorageError('INVALID_EVIDENCE')
    epoch = _head(c, team, scope, store)
    status, evidence, visible = _effective(c, store, row, epoch)
    if status != 'pending' or not visible or row['version'] != expected_version:
        raise StorageError('VERSION_CONFLICT')
    descriptor = pc.choose(json.loads(row['descriptor_json']), outcome)
    changed = c.execute("UPDATE meeting_questions SET status=?,descriptor_json=?,version=version+1,updated_at=? "
                        "WHERE id=? AND team_id=? AND version=? AND status='pending'",
                        (outcome, canonical(descriptor), store.now(), question_id_, team, expected_version)).rowcount
    if changed != 1:
        raise StorageError('VERSION_CONFLICT')
    return _view(c.execute('SELECT * FROM meeting_questions WHERE id=? AND team_id=?', (question_id_, team)).fetchone(),
                 outcome, evidence, True)
