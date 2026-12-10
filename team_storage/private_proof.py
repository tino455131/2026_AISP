"""Backend-only purpose/use/confirmation bindings for private command evidence."""
import json
from .common import StorageError, canonical, digest, identity

PURPOSES = frozenset({'team_settings','progress_share','announcement','task_assignment'})


def record(c, team, owner, key, payload, now, *, resource=None):
    previous=c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,key)).fetchone()
    fingerprint=digest(payload)
    if previous:
        if previous['actor_id']!=str(owner) or previous['request_digest']!=fingerprint:
            raise StorageError('INVALID_EVIDENCE')
        return
    c.execute('''INSERT INTO operation_requests(id,team_id,idempotency_key,tool_name,actor_kind,actor_id,
        request_digest,state,result_json,result_resource_id,created_at,completed_at)
        VALUES (?,?,?,'private_proof_v1','user',?,?,'completed',?,?,?,?)''',
        (identity(team,key),team,key,str(owner),fingerprint,canonical(payload),resource,now,now))


def purpose(c, team, evidence_id, owner, expected):
    row=c.execute("SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='private_proof_v1' AND state='completed'",
                  (team,'private-proof:'+evidence_id)).fetchone()
    if not row or row['actor_id']!=str(owner):raise StorageError('INVALID_EVIDENCE')
    payload=json.loads(row['result_json'])
    if payload['purpose']!=expected or row['request_digest']!=digest(payload):raise StorageError('INVALID_EVIDENCE')
    return payload


def bind_confirmation(c, pending, event, now, *, strict=False):
    evidence_id=pending['command_evidence_id']
    if not evidence_id:return
    exists=c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                     (pending['team_id'],'private-proof:'+evidence_id)).fetchone()
    if not exists and not strict:return  # Legacy trusted seed API only; native UI always strict.
    evidence=c.execute('SELECT * FROM command_evidence WHERE id=? AND team_id=?',(evidence_id,pending['team_id'])).fetchone()
    if (not evidence or evidence['owner_id']!=pending['required_confirmer'] or evidence['redacted_at']
            or evidence['expires_at']<=event['confirmed_at'] or evidence['captured_at']>event['confirmed_at']):
        raise StorageError('INVALID_EVIDENCE')
    payload=purpose(c,pending['team_id'],evidence_id,pending['required_confirmer'],pending['kind'])
    record(c,pending['team_id'],pending['required_confirmer'],'private-proof-use:'+evidence_id,
           {'evidence_id':evidence_id,'purpose':pending['kind'],'resource_id':pending['id']},now,resource=pending['id'])
    record(c,pending['team_id'],pending['required_confirmer'],'private-proof-confirm:'+event['id'],
           {'evidence_id':evidence_id,'purpose':payload['purpose'],'pending_id':pending['id'],
            'version':pending['version'],'payload_digest':pending['payload_digest'],'confirmation_event_id':event['id'],
            'event_key':event['event_key']},now,resource=pending['id'])
