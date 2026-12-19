"""P62 source adapter seam: everything the ask broker (``question_asks``) needs to know about WHERE a question comes from.

The broker owns the private workflow (roles, drafts, proofs, replay, sending, buttons, hooks) and is source-agnostic: it only sees an ask
row ``(source_kind, subject_id, subject_version, source_id, anchor_delivery_id, link_version)`` and calls the adapter registered for
``source_kind``. One adapter exists today (``meeting``, P59 questions); a later source implements the same four methods and registers
here, with its own nullable hard-FK columns in ``question_asks``. No task, proposal or question is ever created or changed by an
adapter except through the shared service it names (``close`` = the P59 CAS).

Adapter contract (all on the caller's connection ``c``; ``StorageError('STALE_JOB')`` = no longer valid, ``INVALID_EVIDENCE`` = malformed):

* ``plan(c, team, want)``      -> the source-specific columns of a NEW ask (validates the subject is pending and, for a speaker route,
                                  that the person really authored a cited evidence line)
* ``subject(c, ask)``          -> ``{'block', 'channel_id', 'linked'}``: the inert question text, the original channel, whether the
                                  subject hangs on a shared proposal (then it can only be settled through P61 in the original source)
* ``live(c, store, ask, epoch)`` -> the subject is still pending at its pinned version, all its evidence is current, its link is unchanged
* ``close(store, c, scope, ask, outcome)`` -> settle a standalone subject through the shared CAS
"""
import json

from . import meeting_questions as mq
from .common import StorageError
from .safe_text import safe_title


def _prose(parts, limit):
    """Model prose as inert text: a text part is escaped (``safe_title``), a person part prints the trusted ``<@id>`` (never pings)."""
    out, used = [], 0
    for p in parts:
        if p['text'] is None:
            who = str(p['person_id'])
            piece = '<@%s>' % who if who.isascii() and who.isdigit() else '（成員）'
        else:
            raw = str(p['text'])
            core = safe_title(raw, limit)
            piece = (' ' if core and raw[:1].isspace() else '') + core + (' ' if core and raw[-1:].isspace() else '')
        out.append(piece)
        used += len(piece)
        if used >= limit:
            break
    return ''.join(out).strip()


def _block(parts, candidates):
    rows = ['・' + _prose(parts, 300).replace('\n', ' ')]
    options = ['%d) %s%s' % (i, _prose(c['parts'], 120).replace('\n', ' '), '（%s）' % c['deadline_local'] if c.get('deadline_local') else '')
               for i, c in enumerate(candidates, 1)]
    if options:
        rows.append('　選項：' + '　'.join(options))
        if any(c.get('deadline_local') for c in candidates):      # presence only: the time is never read or converted
            rows.append('　選項中的時間為團隊當地時間，僅供釐清，尚未定案。')
    return '\n'.join(rows)


class MeetingSource:
    """P59 ``meeting_questions`` (a question of one ended meeting, optionally linked to ONE task proposal of the same source)."""
    kind = 'meeting'

    @staticmethod
    def _proposal(c, team, proposal_id):
        return c.execute('SELECT state,version FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()

    def plan(self, c, team, want):
        meeting_id = want['context']['meeting_id']
        row = c.execute('SELECT * FROM meeting_questions WHERE id=? AND team_id=? AND meeting_id=? AND source_id=?',
                        (want['subject_id'], team, meeting_id, want['source_id'])).fetchone()
        if row is None or row['status'] != 'pending':
            raise StorageError('INVALID_ARGUMENT')
        if want.get('speaker_id') and not c.execute(
                'SELECT 1 FROM meeting_question_evidence WHERE question_id=? AND team_id=? AND source_ref_id=? AND author_id=?',
                (row['id'], team, want['speaker_ref_id'], want['speaker_id'])).fetchone():
            raise StorageError('INVALID_EVIDENCE')           # the speaker must have really authored a cited line of THIS question
        link = None
        if row['proposal_id'] is not None:
            proposal = self._proposal(c, team, row['proposal_id'])
            if proposal is None or proposal['state'] not in ('needs_clarification', 'ready'):
                raise StorageError('INVALID_EVIDENCE')
            link = proposal['version']
        return {'subject_version': row['version'], 'meeting_id': meeting_id, 'meeting_question_id': row['id'], 'link_version': link}

    def subject(self, c, ask):
        q = c.execute('SELECT parts_json,candidates_json,proposal_id FROM meeting_questions WHERE id=? AND team_id=?',
                      (ask['subject_id'], ask['team_id'])).fetchone()
        source = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?', (ask['source_id'], ask['team_id'])).fetchone()
        if q is None or source is None:
            raise StorageError('INVALID_EVIDENCE')
        return {'block': _block(json.loads(q['parts_json']), json.loads(q['candidates_json'])), 'channel_id': source['channel_id'],
                'linked': q['proposal_id'] is not None}

    def live(self, c, store, ask, epoch):
        team = ask['team_id']
        q = c.execute('SELECT * FROM meeting_questions WHERE id=? AND team_id=?', (ask['subject_id'], team)).fetchone()
        if q is None or q['version'] != ask['subject_version'] or q['source_id'] != ask['source_id'] or q['meeting_id'] != ask['meeting_id']:
            raise StorageError('STALE_JOB')
        status, _evidence, visible = mq._effective(c, store, q, epoch)       # epoch, ALL evidence current, source present, link provable
        if status != 'pending' or not visible:
            raise StorageError('STALE_JOB')
        if ask['route'] == 'speaker' and not c.execute(
                'SELECT 1 FROM meeting_question_evidence WHERE question_id=? AND team_id=? AND source_ref_id=? AND author_id=?',
                (q['id'], team, ask['speaker_ref_id'], ask['speaker_id'])).fetchone():
            raise StorageError('STALE_JOB')
        if (q['proposal_id'] is not None) != (ask['link_version'] is not None):
            raise StorageError('STALE_JOB')
        if q['proposal_id'] is not None:                      # a changed or closed linked proposal ends the ask (the leader acts through P61)
            proposal = self._proposal(c, team, q['proposal_id'])
            if proposal is None or proposal['state'] not in ('needs_clarification', 'ready') or proposal['version'] != ask['link_version']:
                raise StorageError('STALE_JOB')

    def close(self, store, c, scope, ask, outcome):
        return mq.answer_in_transaction(store, c, scope, ask['subject_id'], ask['subject_version'], outcome)


ADAPTERS = {MeetingSource.kind: MeetingSource()}


def adapter(kind):
    found = ADAPTERS.get(kind)
    if found is None:
        raise StorageError('INVALID_ARGUMENT')
    return found
