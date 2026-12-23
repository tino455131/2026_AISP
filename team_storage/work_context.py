"""P60: the READ-ONLY work context of ONE public channel source (published P28 meeting posts, open proposals, pending meeting questions).

Rows only; no wording is ever read and nothing here writes. The caller (a public same-source mention/reply, after a fresh live grant for
exactly this source) decides what the model may see; this module decides what is TRUE right now:

* the actor is an active member; the leader is the CURRENT leader (``teams``); the epoch (``teams.version``) and the source's
  ``history_version`` are read first and re-read last (any movement in between = ``VERSION_CONFLICT``, no context at all);
* a meeting is listed only if its summary post was really ACKed (``deliveries.state='sent'`` + provider id) into THIS channel and its
  artifact is neither superseded, redacted, deleted nor invalidated. Its TEXT is offered only when the delivery's sealed proof is still
  current (``workflow_delivery.delivery_authority``: unchanged source history, unedited cited messages) AND the job receipt says the post
  carries no source link (``post_format`` 2, digest equal to the artifact's). Older posts are never stripped or parsed: no text. Every
  listed meeting (at most ``MAX_MEETINGS``) is proved on its own; how much of each text the model gets is decided by the caller's ONE
  shared character budget (``conversation_context.build_work_state``), never by a per-meeting grant here;
* a proposal is listed only while open, living in exactly this source, visible to its proposer or the current leader, and with every
  evidence message still current (the same ``validate_current_ref`` rule the other readers use);
* a question comes only from ``meeting_questions.read`` (current leader, live grant, epoch/evidence/link validity), pending and with content;
* the Reply selection is an EXACT provider message id match against ACKed deliveries (a summary post, or a sealed proposal preview via
  ``task_focus.reply_focus_in``). An evidence ref is never a provider id.
"""
import json

from . import meeting_questions as mq, task_focus as tf
from .access_policy import SourceAccessResult
from .authority import current_leader
from .common import StorageError
from .evidence import validate_current_ref
from .membership import require_member
from .time_display import clock_for
from .tool_operations import ExecutionScope

MAX_MEETINGS, MAX_PROPOSALS, MAX_QUESTIONS, SCAN = 3, 12, 12, 60
MAX_PRIORITY = 24      # the explicitly Replied preview / meeting's proposals may exceed MAX_PROPOSALS, but never this
_POSTS = """SELECT d.* FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
    JOIN meetings m ON m.id=a.meeting_id AND m.team_id=a.team_id
    WHERE d.team_id=? AND a.purpose='summary' AND a.destination_kind='channel' AND a.destination_id=? AND m.source_id=?
      AND d.state='sent' AND d.sent_at IS NOT NULL AND d.provider_message_id IS NOT NULL AND d.transport_kind='channel'
      AND a.redacted_at IS NULL AND a.superseded_at IS NULL AND a.deleted_at IS NULL AND a.invalidated_at IS NULL"""


def _gate(scope, grant, channel_id):
    if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or not scope.actor_id or len(scope.source_ids) != 1
            or type(channel_id) is not str or not channel_id.isascii() or not channel_id.isdecimal()):
        raise StorageError('INVALID_EVIDENCE')
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(tuple(scope.source_ids))


def _head(c, scope, channel_id):
    """(epoch, is_current_leader, history_version) of NOW; the actor must be an active member and the source present in this channel."""
    team, actor, source = scope.team_id, scope.actor_id, scope.source_ids[0]
    require_member(c, team, actor)
    head = c.execute('SELECT version FROM teams WHERE id=?', (team,)).fetchone()
    src = c.execute('SELECT channel_id,history_version,availability FROM sources WHERE id=? AND team_id=?', (source, team)).fetchone()
    if head is None or src is None or src['availability'] != 'present' or src['channel_id'] != channel_id:
        raise StorageError('INVALID_EVIDENCE')
    return head['version'], current_leader(c, team) == str(actor), src['history_version']


def _post_text(store, c, delivery, artifact):
    """The artifact text of one published post, only while its proof is current and it carries no link; else None."""
    from .workflow_delivery import delivery_authority
    try:
        if delivery_authority(store, c, delivery) != 'service':
            return None
    except StorageError:
        return None
    job = c.execute("SELECT result_json FROM meeting_summary_jobs WHERE team_id=? AND meeting_id=? AND state='completed' AND delivery_id=?",
                    (artifact['team_id'], artifact['meeting_id'], delivery['id'])).fetchone()
    try:
        receipt = json.loads(job['result_json']) if job and job['result_json'] else {}
    except ValueError:
        return None
    if (type(receipt) is not dict or receipt.get('post_format') != 2 or receipt.get('text_digest') != artifact['content_digest']
            or not isinstance(artifact['content'], str)):
        return None
    return artifact['content']


def _meetings(store, c, scope, channel_id, clock, reply):
    team, source = scope.team_id, scope.source_ids[0]
    rows = c.execute(_POSTS + ' ORDER BY d.sent_at DESC, d.id LIMIT ?', (team, channel_id, source, MAX_MEETINGS + 1)).fetchall()
    more = len(rows) > MAX_MEETINGS
    rows = list(rows[:MAX_MEETINGS])
    picked = None
    if reply:
        hit = c.execute(_POSTS + ' AND d.provider_message_id=?', (team, channel_id, source, reply)).fetchall()
        if len(hit) == 1:
            picked = hit[0]['id']
            if all(r['id'] != picked for r in rows):
                rows = [hit[0], *rows[:MAX_MEETINGS - 1]]
                more = True
    guild = c.execute('SELECT guild_id FROM teams WHERE id=?', (team,)).fetchone()
    tracked = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_messages'").fetchone() is not None
    out = []
    for n, d in enumerate(rows):
        if (tracked and guild is not None and str(d['provider_message_id']).isdecimal() and c.execute(
                'SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?', (int(guild[0]), int(d['provider_message_id']))).fetchone()):
            continue                                                  # the bot's own post was deleted in Discord: never published content now
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        m = c.execute('SELECT * FROM meetings WHERE id=? AND team_id=?', (a['meeting_id'], team)).fetchone() if a else None
        if a is None or m is None or m['source_id'] != source:
            continue
        # every listed post (at most MAX_MEETINGS) is proved on its own: the text is OFFERED when its sealed proof is current and it carries
        # no link; the caller shares ONE character budget across them (selected first, then newest, older ones as short extracts)
        text = _post_text(store, c, d, a)
        out.append({'meeting_id': m['id'], 'delivery_id': d['id'], 'posted': clock.format(d['sent_at'], missing=None),
                    'ended': clock.format(m['ended_at'], missing=None) if m['ended_at'] else None, 'selected': d['id'] == picked,
                    'summary': 'included' if text else 'unavailable', 'text': text,
                    'digest': a['content_digest']})
    return out, more, picked


def _proposals(store, c, scope, actor, is_leader, clock, shown, focus, picked_meeting, epoch):
    """``focus`` = (proposal id, version) of a VERIFIED explicit preview Reply, ``picked_meeting`` = the Replied meeting: their proposals
    are read FIRST and exempt from ``MAX_PROPOSALS`` (still bounded by ``MAX_PRIORITY``), but pass exactly the same visibility, source
    and evidence checks as every other row. The rest fills ``MAX_PROPOSALS``, newest first."""
    team, source = scope.team_id, scope.source_ids[0]
    focus_id, focus_version = focus if focus else ('', None)
    rows = c.execute("""SELECT p.* FROM task_proposals p JOIN resource_sources s ON s.resource_id=p.id AND s.team_id=p.team_id
        JOIN resources r ON r.id=p.id AND r.team_id=p.team_id
        WHERE p.team_id=? AND s.source_id=? AND p.state IN ('needs_clarification','ready')
          AND (?=1 OR p.proposed_by=?)
          AND NOT EXISTS (SELECT 1 FROM resource_sources o WHERE o.resource_id=p.id AND o.team_id=p.team_id AND o.source_id<>?)
        ORDER BY (p.id=?) DESC, (p.meeting_id IS NOT NULL AND p.meeting_id=?) DESC, r.created_at DESC, p.id LIMIT ?""",
                     (team, source, 1 if is_leader else 0, actor, source, focus_id, picked_meeting or '', SCAN + 1)).fetchall()
    # visibility (proposer or current leader) and "lives only in this source" are decided in SQL BEFORE the scan bound, so other
    # members' proposals and multi-source ones can neither fill the bound, starve this actor's own, nor change the incomplete flag
    complete = len(rows) <= SCAN
    out, normal, prio = [], 0, 0
    for p in rows[:SCAN]:
        priority = p['id'] == focus_id or bool(picked_meeting and p['meeting_id'] == picked_meeting)
        if not is_leader and p['proposed_by'] != actor:
            continue                                                  # the same visibility as the proposal commands
        if list(store.source_ids(c, p['id'], team)) != [source]:
            continue                                                  # never a proposal that also lives in another source
        refs = c.execute('SELECT r.id,r.author_id,r.source_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id '
                         'AND r.team_id=e.team_id WHERE e.resource_id=? AND e.team_id=?', (p['id'], team)).fetchall()
        try:
            if not refs or any(r['source_id'] != source for r in refs):
                raise StorageError('INVALID_EVIDENCE')
            for r in refs:
                validate_current_ref(c, team, r['id'], r['author_id'])
        except StorageError:
            continue                                                  # an edited / deleted origin message: not current
        if priority:
            if prio >= MAX_PRIORITY:
                complete = False
                continue
            prio += 1
        else:
            if normal >= MAX_PROPOSALS:
                complete = False
                break                                                 # every priority row came first: nothing later is exempt
            normal += 1
        owner = p['proposed_owner_user_id']
        active = bool(owner) and c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                                           (team, owner)).fetchone() is not None
        out.append({'id': p['id'], 'version': p['version'], 'source_id': source, 'title': p['title'], 'state': p['state'],
                    'missing': list(json.loads(p['missing_fields'] or '[]')), 'owner': owner, 'owner_active': active if owner else None,
                    'due': clock.format(p['proposed_due_at'], missing=None) if p['proposed_due_at'] else None,
                    'origin': 'meeting' if p['meeting_id'] else 'direct', 'meeting_id': p['meeting_id'] if p['meeting_id'] in shown else None,
                    # P61: exact DB proof that an unresolved question still hangs on this proposal (no content, whoever reads it)
                    'open_question': mq.pending_blockers(c, store, team, p['id'], epoch) > 0,
                    'selected': bool(picked_meeting and p['meeting_id'] == picked_meeting)
                    or (p['id'] == focus_id and p['version'] == focus_version)})
    return out, complete


# a refusal that says nothing about the data (the leader changed meanwhile / the live grant is gone): no question and no hint of one
_SILENT = ('ROLE_REQUIRED', 'PERMISSION_UNVERIFIED')


def _questions(store, scope, grant, meetings, picked):
    """Leader only (``meeting_questions.read`` is the one authority; the Replied meeting is read first and is exempt from the cap).
    A role / permission refusal shows nothing and hints nothing; any OTHER failure of the authorized read marks the list incomplete
    (never what it would have held), so the model does not conclude "there is no question"."""
    out, complete = [], True
    for m in sorted(meetings, key=lambda x: x['meeting_id'] != picked):
        try:
            views = mq.read(store, scope, grant, m['meeting_id'])
        except StorageError as exc:
            complete = complete and exc.error_code in _SILENT
            continue
        except Exception:
            complete = False
            continue
        for v in views:
            if v['status'] != 'pending' or 'parts' not in v:
                continue
            if len(out) >= MAX_QUESTIONS and m['meeting_id'] != picked:
                complete = False
                break
            out.append({'id': v['id'], 'version': v['version'], 'meeting_id': m['meeting_id'], 'parts': v['parts'],
                        'candidates': v['candidates'], 'proposal_id': v['proposal_id'], 'selected': m['meeting_id'] == picked})
    return out, complete


def read(store, scope, grant, *, channel_id, reply_to_message_id=None):
    """-> the facts of NOW for this actor in this channel (see the module doc); StorageError = no context at all."""
    _gate(scope, grant, channel_id)
    team, actor, source = scope.team_id, scope.actor_id, scope.source_ids[0]
    clock = clock_for(store, scope)
    reply = str(reply_to_message_id or '')
    reply = reply if reply.isascii() and reply.isdecimal() else ''
    with store.connection() as c:
        epoch, is_leader, history = _head(c, scope, channel_id)
        meetings, more, picked_delivery = _meetings(store, c, scope, channel_id, clock, reply)
        picked_meeting = next((m['meeting_id'] for m in meetings if m['delivery_id'] == picked_delivery), None) if picked_delivery else None
        focus = {'state': 'none'}
        if picked_meeting is None and reply:
            if len(c.execute('SELECT 1 FROM deliveries WHERE team_id=? AND provider_message_id=?', (team, reply)).fetchall()) == 1:
                try:
                    focus = tf.reply_focus_in(store, c, scope, channel_id=channel_id, reply_to_message_id=reply)
                except StorageError:
                    focus = {'state': 'none'}
        verified = (focus['proposal_id'], focus['version']) if focus.get('state') == 'proposal' else None
        proposals, p_complete = _proposals(store, c, scope, str(actor), is_leader, clock, {m['meeting_id'] for m in meetings},
                                           verified, picked_meeting, epoch)
        selected = {'kind': None, 'id': None}
        if picked_meeting is not None:
            selected = {'kind': 'meeting', 'id': picked_meeting}
        elif any(p['selected'] for p in proposals):
            selected = {'kind': 'proposal', 'id': next(p['id'] for p in proposals if p['selected'])}
        elif focus.get('state') in ('stale', 'proposal'):
            # a Reply to a preview that is outdated (version moved on, closed) or whose proposal cannot be shown now: it says SO and
            # selects nothing; it is never redirected to a newer or other proposal
            selected = {'kind': None, 'id': None, 'state': 'stale'}
    questions, q_complete = _questions(store, scope, grant, meetings, picked_meeting) if is_leader else ([], True)
    with store.connection() as c:                                      # nothing moved while we were reading: else no context at all
        if _head(c, scope, channel_id) != (epoch, is_leader, history):
            raise StorageError('VERSION_CONFLICT')
    return {'team_id': team, 'actor_id': str(actor), 'source_id': source, 'epoch': epoch, 'history': history, 'selected': selected,
            'meetings': meetings, 'proposals': proposals, 'questions': questions,
            'complete': bool(p_complete and q_complete and not more)}
