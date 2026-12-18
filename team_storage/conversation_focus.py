"""Trusted DM turn/focus metadata; no model-owned IDs, archive text or schema change.

Existing operation_requests holds a finite conversation lease and immutable event
selection. Focus is reconstructed from *delivered* previews, not process memory.
Future workflow providers can return the same metadata contract as settings.
"""
import json
import uuid

from . import focus_policy as fp
from .common import StorageError, canonical, digest, identity
from .membership import require_member
from .private_chat import private_digest

LOCK_TOOL = 'dm_turn_lock_v1'
TURN_TOOL = 'dm_conversation_turn_v1'
# P50: pause / resume are chosen by the MODEL through the native ``conversation_control`` tool (action enum); the backend only
# validates and executes it against verified focus state. No phrase set exists here. ``CONTROL_ACTIONS`` is the schema enum.
CONTROL_ACTIONS = ('pause', 'resume')


def _ids(request):
    return identity('guild', request['guild_id']), request['member_id'], request['dm_channel_id']


def acquire_turn(store, request, *, lease_seconds=90):
    team, owner, dm = _ids(request)
    key = 'dm-turn-lock:' + identity(team, owner, dm)
    fingerprint = digest({'team': team, 'owner': owner, 'dm': dm})
    token = uuid.uuid4().hex
    with store.connection(write=True) as c:
        require_member(c, team, owner)
        active = c.execute('SELECT state FROM teams WHERE id=?', (team,)).fetchone()
        if not active or active['state'] != 'active': raise StorageError('ROLE_REQUIRED')
        row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if row:
            if row['tool_name'] != LOCK_TOOL or row['actor_id'] != owner or row['request_digest'] != fingerprint:
                raise StorageError('INVALID_EVIDENCE')
            if row['lease_token'] and row['lease_until'] and row['lease_until'] > store.now():
                raise StorageError('CONVERSATION_BUSY')
            c.execute("UPDATE operation_requests SET state='started',lease_token=?,lease_until=? WHERE id=?",
                      (token, store.later(lease_seconds), row['id']))
        else:
            store.insert(c, 'operation_requests', id=identity(team,key), team_id=team, idempotency_key=key,
                tool_name=LOCK_TOOL, actor_kind='user', actor_id=owner, request_digest=fingerprint, state='started',
                lease_token=token, lease_until=store.later(lease_seconds), created_at=store.now())
        c.execute('UPDATE operation_requests SET result_json=? WHERE team_id=? AND idempotency_key=?',
                  (canonical({'dm':dm,'event':request['event_key']}),team,key))
    return {'team_id': team, 'owner': owner, 'dm': dm, 'key': key, 'token': token,'event':request['event_key']}


def same_turn_busy(store,request):
    team,owner,dm=_ids(request)
    with store.connection() as c:
        row=c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
            (team,'dm-turn-lock:'+identity(team,owner,dm),LOCK_TOOL)).fetchone()
        return bool(row and row['result_json'] and json.loads(row['result_json']).get('event')==request['event_key'])


def guard_turn(store, lease, c):
    if lease.get('cancelled'):raise StorageError('CONVERSATION_STALE')
    row = c.execute('SELECT lease_token,lease_until,actor_id,tool_name FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                    (lease['team_id'], lease['key'])).fetchone()
    if (not row or row['actor_id'] != lease['owner'] or row['tool_name'] != LOCK_TOOL
            or row['lease_token'] != lease['token'] or not row['lease_until'] or row['lease_until'] <= store.now()):
        raise StorageError('CONVERSATION_STALE')
    if lease['event'].startswith('message:'):
        mid=lease['event'].split(':',1)[1]
        key='dm-input-invalidated:'+identity(lease['team_id'],lease['dm'],mid)
        if c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                     (lease['team_id'],key,'dm_input_invalidated_v1')).fetchone():raise StorageError('CONVERSATION_STALE')


def release_turn(store, lease):
    with store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET state='completed',lease_token=NULL,lease_until=NULL WHERE team_id=? AND idempotency_key=? AND lease_token=?",
                  (lease['team_id'], lease['key'], lease['token']))


def _fingerprint(store, request):
    return private_digest(store, canonical({key:request.get(key) for key in
        ('guild_id','member_id','dm_channel_id','event_key','bot_user_id','question','reply_to_message_id','source_channel_id')}))


def _prior_turn(c, team, owner, dm, current_event):
    rows = c.execute("""SELECT result_json FROM operation_requests WHERE team_id=? AND actor_id=?
        AND tool_name=? AND state='completed' AND json_extract(result_json,'$.dm')=?
        AND json_extract(result_json,'$.event')<>? ORDER BY created_at DESC,rowid DESC LIMIT 1""",
        (team, owner, TURN_TOOL, dm, current_event)).fetchall()
    return json.loads(rows[0]['result_json']) if rows else None


def _belongs_to_dm(c, team, owner, dm, pending_id):
    rows = c.execute("SELECT result_json,request_digest FROM operation_requests WHERE team_id=? AND actor_id=? AND tool_name='settings_draft_v1' AND result_resource_id=? AND state='completed'",
                     (team, owner, pending_id)).fetchall()
    for row in rows:
        value = json.loads(row['result_json'])
        if digest(value)!=row['request_digest']:raise StorageError('INVALID_EVIDENCE')
        bound = value['inputs'].get('dm_channel_id')
        if bound is not None:
            if bound == dm: return True
            continue
        # Pre-P38 drafts: recover real origin through the already saved DM input.
        event = value.get('event_key')
        if c.execute("""SELECT 1 FROM conversation_messages m JOIN conversation_sessions s ON s.id=m.conversation_id
            WHERE m.team_id=? AND m.author_user_id=? AND m.event_key=? AND s.scope_kind='dm'
            AND s.owner_user_id=? AND s.origin_channel_id=? AND m.deleted_at IS NULL AND m.redacted_at IS NULL""",
            (team, owner, 'dm-input:'+event, owner, dm)).fetchone(): return True
    return False


def _settings_candidates(store, c, request):
    team, owner, dm = _ids(request)
    rows = c.execute("""SELECT p.id,p.version,p.expires_at FROM pending_actions p JOIN resources r ON r.id=p.id
        WHERE p.team_id=? AND p.required_confirmer=? AND p.kind='team_settings'
        AND p.state IN ('needs_clarification','awaiting_confirmation') AND p.expires_at>?
        AND p.base_version=COALESCE((SELECT MAX(version) FROM team_settings WHERE team_id=p.team_id),0)
        AND p.redacted_at IS NULL AND p.immutable_payload IS NOT NULL
        AND r.visibility='owner_only' AND r.private_owner_user_id=?""", (team,owner,store.now(),owner)).fetchall()
    found, waiting, restricted = [], False, False
    leader = c.execute('SELECT leader_user_id FROM teams WHERE id=?', (team,)).fetchone()
    if not leader or leader['leader_user_id'] != owner: return found, waiting, restricted
    for p in rows:
        if not _belongs_to_dm(c,team,owner,dm,p['id']): continue
        # Phase 1 automatic focus is source-free. Source-bound drafts still require
        # an explicit preview reply and the existing full live authorization path.
        if store.source_ids(c,p['id'],team):
            restricted = True; continue
        previews = c.execute("""SELECT d.provider_message_id,d.sent_at,a.id AS artifact_id FROM deliveries d
            JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
            JOIN operation_requests op ON op.team_id=d.team_id AND op.idempotency_key='workflow-delivery:'||d.id
            WHERE d.team_id=? AND d.state='sent' AND a.purpose='confirmation_preview'
            AND a.destination_kind='dm' AND a.destination_id=? AND a.deleted_at IS NULL AND a.redacted_at IS NULL
            AND a.invalidated_at IS NULL AND a.superseded_at IS NULL AND (a.expires_at IS NULL OR a.expires_at>?)
            AND op.tool_name='workflow_delivery_v1' AND op.state='completed'
            AND json_extract(op.result_json,'$.pending_action_id')=? ORDER BY d.sent_at DESC,d.rowid DESC""",
            (team,owner,store.now(),p['id'])).fetchall()
        if not previews:
            waiting = True; continue
        preview = previews[0]
        if store.source_ids(c,preview['artifact_id'],team):
            restricted=True;continue
        found.append({'pending_id':p['id'],'pending_version':p['version'],
            'reply_to_message_id':preview['provider_message_id'],'sent_at':preview['sent_at'],'expires_at':p['expires_at']})
    return found, waiting, restricted


SETTINGS_HELP_MODEL = 'backend:settings-help'
# Backend-rendered numbered catalog offers (read-only dialogue state, independent of drafts).
OFFER_ACTS = {'menu': 'settings_menu', 'overview': 'settings_overview', 'detail': 'settings_detail'}


def _delivered_backend_answer(store, c, team, owner, dm, previous, model_id):
    """Turn metadata is never proof: the backend answer must have actually been delivered
    to this owner's DM and still be live (not deleted/redacted/invalidated/expired) and
    source-free. Hints derived from it only shape interpretation, never authority."""
    if not previous or previous.get('expires_at','') <= store.now(): return False
    did = (previous.get('result') or {}).get('delivery_id')
    if not did: return False
    row = c.execute("""SELECT a.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id
        JOIN conversation_messages m ON m.delivery_id=d.id JOIN conversation_sessions s ON s.id=m.conversation_id
        WHERE d.id=? AND d.team_id=? AND d.state='sent' AND a.destination_kind='dm' AND a.destination_id=?
        AND a.model_id=? AND a.deleted_at IS NULL AND a.redacted_at IS NULL
        AND a.invalidated_at IS NULL AND (a.expires_at IS NULL OR a.expires_at>?)
        AND m.memory_expires_at>? AND m.deleted_at IS NULL AND m.redacted_at IS NULL
        AND s.owner_user_id=? AND s.origin_channel_id=? AND s.scope_kind='dm' AND s.state='active' AND s.memory_expires_at>?""",
        (did,team,owner,model_id,store.now(),store.now(),owner,dm,store.now())).fetchone()
    return bool(row and not store.source_ids(c,row['id'],team))


def resolve_focus(store, c, request):
    team, owner, dm = _ids(request)
    previous = _prior_turn(c,team,owner,dm,request['event_key'])
    hint = {}
    if (previous and previous.get('topic') == 'team_identity'
            and _delivered_backend_answer(store,c,team,owner,dm,previous,'backend:team-identity')):
        hint['last_topic'] = 'team_identity'
    # Only the immediately previous completed turn of this owner+DM can carry an offer; any
    # other turn, a changed catalog, or a lost/unacked/deleted/expired delivery clears it.
    from .settings_glossary import CATALOG_REVISION
    # Offers are source-free and reply-free on both sides: a request naming a source channel or
    # replying to a message is never read against an earlier catalog list.
    if (previous and not request.get('reply_to_message_id') and not request.get('source_channel_id')
            and previous.get('topic') == 'general' and previous.get('act') in OFFER_ACTS.values()
            and previous.get('catalog') == CATALOG_REVISION
            and _delivered_backend_answer(store,c,team,owner,dm,previous,SETTINGS_HELP_MODEL)):
        hint['last_offer'] = previous['act']
    def follow_up(reply_id):
        # The backend's own which-question counts only if it was really delivered, is still
        # live, and asked about the very same preview the current focus selects.
        if (previous and previous.get('topic')=='settings' and previous.get('act')=='settings_which'
                and previous.get('focus',{}).get('reply_to_message_id')==reply_id
                and _delivered_backend_answer(store,c,team,owner,dm,previous,SETTINGS_HELP_MODEL)):
            return {'last_act':'settings_which'}
        return {}
    if request.get('reply_to_message_id'):
        return {'state':'explicit','reply_to_message_id':request['reply_to_message_id'],**hint,**follow_up(request['reply_to_message_id'])}
    candidates, waiting, restricted = _settings_candidates(store,c,request)
    # P42: the SAME select policy as the channel adapters over normalised targets: one eligible draft is the target;
    # more than one live target (or one that is restricted/undelivered next to it) is ambiguous.
    entries=[fp.Entry(('settings',x['pending_id'],x['pending_version']),None,(),None) for x in candidates]
    if waiting:entries.append(fp.Entry(('settings','?',0),None,(),'undelivered'))
    if restricted:entries.append(fp.Entry(('settings','!',0),None,(),'restricted'))
    decision=fp.decide(entries)
    if decision.kind=='ambiguous' or decision.reason=='restricted': return {'state':'selection_required',**hint}
    if decision.reason=='undelivered': return {'state':'awaiting_delivery',**hint}
    if decision.kind=='none':
        # P38-C: metadata-only expired lifecycle (no values read); never picks latest/first.
        from .settings_lifecycle import expired_focus
        return {**(expired_focus(store,c,team,owner,dm) or {'state':'none'}),**hint}
    focus = candidates[0]
    # P42 transition state: the PAUSED flag is carried by the previous completed turn (focus_policy.transition), so any
    # number of read-only turns keep it; a record from before P42 falls back to its old derivation.
    flag = previous.get('paused') if previous and 'paused' in previous else bool(previous and previous.get('topic') != 'settings')
    paused = bool(previous and flag and previous.get('completed_at','') >= focus['sent_at'])
    if paused:
        # backend-only target a model-chosen ``resume`` may re-open (never a Reply selection, never in public_hint)
        resumable = bool(focus.get('reply_to_message_id'))
        return {'state':'paused',**({'resume_reply_to_message_id':focus['reply_to_message_id']} if resumable else {}),**hint}
    return {'state':'active',**focus,**hint,**follow_up(focus['reply_to_message_id'])}


def pin_turn(store, request):
    team, owner, dm = _ids(request)
    key = 'dm-conversation-event:' + request['event_key']
    fingerprint = _fingerprint(store,request)
    with store.connection(write=True) as c:
        row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,key)).fetchone()
        if row:
            if row['actor_id']!=owner or row['tool_name']!=TURN_TOOL or row['request_digest']!=fingerprint:
                raise StorageError('VERSION_CONFLICT')
            fixed=json.loads(row['result_json'])
            return fixed, fixed.get('result') if row['state']=='completed' else None
        focus=resolve_focus(store,c,request)
        fixed={'dm':dm,'event':request['event_key'],'focus':focus,'expires_at':store.later(86400)}
        store.insert(c,'operation_requests',id=identity(team,key),team_id=team,idempotency_key=key,tool_name=TURN_TOOL,
            actor_kind='user',actor_id=owner,request_digest=fingerprint,state='started',result_json=canonical(fixed),created_at=store.now())
        return fixed,None


def event_kind(request, topic, *, read=False, control=None):
    """Event kind of a finished turn from TRUSTED signals (the backend-executed ``conversation_control`` outcome, an explicit
    Reply, the settings workflow outcome, the read/help/identity outcome); any other completed turn is a backend-judged switch.
    ``control`` is 'pause' / 'resume' only when the backend really executed that model-chosen tool; message text is never read."""
    return fp.classify(control=control if control in CONTROL_ACTIONS else None,
                       reply=bool(request.get('reply_to_message_id')),task=topic=='settings',read=read,switch=True)


def complete_turn(store, request, fixed, result, topic, *, act=None, catalog=None, kind='other'):
    team, owner, _ = _ids(request)
    paused=fp.transition(fixed.get('focus',{}).get('state')=='paused',kind)
    value={**fixed,'topic':topic,'completed_at':store.now(),'result':result,**({'act':act} if act else {}),
           **({'catalog':catalog} if catalog else {}),'kind':kind,'paused':paused}
    with store.connection(write=True) as c:
        c.execute('UPDATE operation_requests SET state=?,result_json=?,completed_at=? WHERE team_id=? AND actor_id=? AND idempotency_key=? AND tool_name=?',
            ('completed' if result.get('ok') else 'failed',canonical(value),store.now(),team,owner,
             'dm-conversation-event:'+request['event_key'],TURN_TOOL))


def public_hint(focus):
    """No hidden pending IDs, source names, counts, private digests or lease tokens."""
    hint={key:focus[key] for key in ('state','last_topic','last_act','last_offer') if key in focus}
    # Non-resumable expired lifecycle details stay backend-only (they behave as none).
    if hint.get('state') in ('expired_stale','expired_unavailable'):hint['state']='none'
    return hint
