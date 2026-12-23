"""Private DM archive/memory with real DM origins and explicit project-source bounds."""
import hashlib
import hmac
import os
import secrets
import uuid

from .common import StorageError, canonical, digest, identity
from .evidence import validate_snapshot
from .membership import require_member
from .tool_operations import _validate_scope
from .workflow_delivery import _binding


def private_digest(store, value):
    """Key is kept next to the DB, outside its backups; never sent to models or logs."""
    path = store.path.with_name(store.path.name + '.private-digest.key')
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os,'O_BINARY',0), 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)  # Atomic publish, no overwrite of another worker's key.
            except FileExistsError:
                key = path.read_bytes()
        finally:
            temporary.unlink(missing_ok=True)
    if len(key) != 32:
        raise StorageError('INVALID_EVIDENCE')
    return 'hmac-sha256:' + hmac.new(key, value.encode('utf-8'), hashlib.sha256).hexdigest()


def _dm_id(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise StorageError('INVALID_ARGUMENT')
    return value


def _session(scope, channel, source_ids=None):
    selected=scope.source_ids if source_ids is None else tuple(sorted(set(source_ids)))
    if not set(selected).issubset(scope.source_ids):raise StorageError('INVALID_EVIDENCE')
    return identity(scope.team_id, 'dm-session-v1', scope.actor_id, _dm_id(channel), selected)


def private_delivery_authority(store, c, delivery, artifact, proof, fixed, sources):
    owner = proof['actor_id']
    require_member(c, delivery['team_id'], owner)
    resource = c.execute('SELECT * FROM resources WHERE id=? AND team_id=?', (artifact['id'], delivery['team_id'])).fetchone()
    if (not resource or proof['actor_kind'] != 'user' or delivery['job_id'] or artifact['purpose'] != 'query_answer'
            or artifact['destination_kind'] != 'dm' or artifact['destination_id'] != owner
            or delivery['requester_user_id'] != owner or resource['visibility'] != 'owner_only'
            or resource['private_owner_user_id'] != owner or sources != fixed['sources']):
        raise StorageError('INVALID_EVIDENCE')
    _dm_id(fixed['dm_channel_id'])
    team = c.execute("SELECT state FROM teams WHERE id=?", (delivery['team_id'],)).fetchone()
    if not team or team['state'] != 'active':raise StorageError('ROLE_REQUIRED')
    return 'private_chat' if not sources else 'project'


class PreviewUnavailable(StorageError):
    """The button-bearing progress preview could not be created inside ``prepare_dm_reply``'s transaction; nothing of that turn was
    stored (the caller falls back to the plain, truthful 'preview not sent' reply)."""


PREVIEW_BINDING_TOOL = 'dm_progress_preview_v1'   # operation_requests row (existing table) binding ONE DM event to its preview delivery


class PrivateChatMixin:
    def dm_memory_exists(self, scope, dm_channel_id):
        """Metadata only (no text): whether this owner's DM session has any live memory row.
        Lets the ingress skip a remote ACL check for an empty session."""
        with self.connection() as c:
            _validate_scope(c, self, scope, write=True)
            return c.execute('''SELECT 1 FROM conversation_messages m JOIN conversation_sessions cs ON cs.id=m.conversation_id AND cs.team_id=m.team_id
                WHERE cs.id=? AND cs.owner_user_id=? AND cs.scope_kind='dm' AND cs.state='active'
                  AND cs.memory_expires_at>? AND m.memory_expires_at>? AND m.deleted_at IS NULL AND m.redacted_at IS NULL LIMIT 1''',
                (_session(scope, dm_channel_id), scope.actor_id, self.now(), self.now())).fetchone() is not None

    def dm_context(self, scope, dm_channel_id, *, provenance, limit=8, strict=False):
        """Metadata (no text) is filtered first; text is read only for rows whose source
        labels are all within this scope. strict: also no superseded answer, and a question
        and its delivered answer enter only together. Provenance observes only returned rows."""
        if provenance.team_id != scope.team_id:raise StorageError('INVALID_EVIDENCE')
        from .conversations import _complete_pairs, _message_text
        with self.connection() as c:
            _validate_scope(c, self, scope, write=True)
            session = _session(scope, dm_channel_id)
            rows = c.execute('''SELECT m.id,m.role,m.resource_id,m.in_reply_to_id,m.artifact_id,a.redacted_at AS a_redacted,
                    a.deleted_at AS a_deleted,a.invalidated_at,a.superseded_at AS a_superseded,d.state AS delivery_state
                FROM conversation_messages m JOIN conversation_sessions cs ON cs.id=m.conversation_id AND cs.team_id=m.team_id
                LEFT JOIN artifacts a ON a.id=m.artifact_id AND a.team_id=m.team_id
                LEFT JOIN deliveries d ON d.id=m.delivery_id AND d.team_id=m.team_id
                WHERE cs.id=? AND cs.owner_user_id=? AND cs.scope_kind='dm' AND cs.state='active'
                  AND cs.memory_expires_at>? AND m.memory_expires_at>? AND m.deleted_at IS NULL AND m.redacted_at IS NULL
                ORDER BY m.sequence_no DESC LIMIT ?''', (session, scope.actor_id, self.now(), self.now(), min(max(limit, 1), 20))).fetchall()
            result = [];kept = []
            for row in reversed(rows):
                labels = self.source_ids(c, row['resource_id'], scope.team_id)
                if not set(labels).issubset(scope.source_ids):continue
                if row['role'] == 'assistant':
                    if row['delivery_state'] != 'sent' or row['a_redacted'] or row['a_deleted'] or row['invalidated_at']:continue
                    if strict and row['a_superseded']:continue
                    content = _message_text(c, row, scope.team_id)
                else:
                    paired = c.execute('''SELECT 1 FROM conversation_messages reply JOIN deliveries d ON d.id=reply.delivery_id
                        JOIN artifacts a ON a.id=reply.artifact_id WHERE reply.in_reply_to_id=? AND reply.team_id=? AND d.state='sent'
                        AND reply.redacted_at IS NULL AND reply.deleted_at IS NULL AND reply.memory_expires_at>?
                        AND a.redacted_at IS NULL AND a.deleted_at IS NULL AND a.invalidated_at IS NULL''',
                        (row['id'],scope.team_id,self.now())).fetchone()
                    if not paired:continue
                    content = _message_text(c, row, scope.team_id)
                if content:
                    kept.append((row, {'role':row['role'],'text':content[:4000], 'source_ids':labels,
                                       'kind':'assistant_output' if row['role']=='assistant' else 'prior_user_input'}))
            if strict:kept = _complete_pairs(kept)
            for row, item in kept:
                provenance.observe_resource(self, c, row['resource_id'])
                provenance.observe_private(scope.actor_id)
                result.append(item)
            return result

    def prepare_dm_reply(self, scope, request, answer, *, snapshot, model_id=None, prompt_version=None, memory_seconds=86400,reply_source_ids=None,session_source_ids=None,team_identity_answer=False,team_identity_self=False,expected_identity=None,commit_guard=None,progress_preview=None,settings_query=None):
        """settings_query (P40): optional trusted pin ``{'epoch','version','mode','fields','lineage'}`` made by the DM ingress for a
        leader's read-only "current settings" answer. ``answer`` is then NOT stored: the text is re-derived inside this transaction
        from the confirmed effective settings (and must match the pin, else HISTORY_CHANGED), the delivery carries a signed
        ``settings_query`` proof, and NO conversation memory rows are written. See ``settings_query``.

        commit_guard: optional trusted backend callable(c), never model input. It runs
        inside this write transaction after scope/snapshot validation and before the
        cached-replay return or any mutation; read-only checks raising StorageError roll
        back everything. Lets a workflow re-verify its selected state atomically.

        progress_preview: optional trusted pending-action id (storage-issued by TOOL07 for THIS event, never model input). The
        owner-only, button-bearing progress preview is then queued INSIDE this same transaction (same scope, same snapshot, the
        reply's real source set) and becomes this turn's ONE answer: the stored question/answer pair binds to that preview artifact
        and delivery, ``answer`` is not stored and no plain delivery is created. Returns ``preview_bound``. A preview that cannot be
        created raises ``PreviewUnavailable`` and stores nothing. An event already answered by a plain reply returns that reply
        with ``preview_bound`` False (replay compatibility: the caller then queues the preview the legacy way)."""
        if commit_guard is not None and not callable(commit_guard):raise StorageError('INVALID_ARGUMENT')
        channel = _dm_id(request['dm_channel_id'])
        if (scope.actor_kind != 'user' or request['event_key'] != scope.event_key
                or not isinstance(answer,str) or not answer.strip() or len(answer)>16000
                or not isinstance(request['question'],str) or not 0<len(request['question'])<=1000
                or type(memory_seconds) is not int or not 0<memory_seconds<=31536000):
            raise StorageError('INVALID_ARGUMENT')
        with self.connection(write=True) as c:
            _validate_scope(c, self, scope, write=True)
            validate_snapshot(c, scope.team_id, snapshot)
            if not set(snapshot.source_ids).issubset(scope.source_ids) or set(snapshot.private_owner_ids)!={scope.actor_id}:
                raise StorageError('INVALID_EVIDENCE')
            required=tuple(sorted(set(scope.source_ids if reply_source_ids is None else reply_source_ids)|set(snapshot.source_ids)))
            if not set(required).issubset(scope.source_ids):raise StorageError('INVALID_EVIDENCE')
            if commit_guard is not None:commit_guard(c)
            session = _session(scope, channel,session_source_ids)
            event = scope.event_key
            did = identity(scope.team_id, 'dm-answer', event)
            question_digest = private_digest(self, request['question'])
            import json
            # replay of an event whose ONE answer is its progress preview (the preview delivery is the reply delivery)
            bound_prior = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                                    (scope.team_id,'dm-progress-preview:'+event,PREVIEW_BINDING_TOOL)).fetchone()
            if bound_prior:
                fixed = json.loads(bound_prior['result_json'])
                if (fixed['session']!=session or fixed['question_digest']!=question_digest
                        or (progress_preview is not None and fixed['pending_id']!=progress_preview)):
                    raise StorageError('VERSION_CONFLICT')
                return {'delivery_id':fixed['delivery_id'],'preview_bound':True}
            prior = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                              (scope.team_id,'workflow-delivery:'+did)).fetchone()
            if prior:
                fixed = json.loads(prior['result_json'])
                if fixed['session']!=session or fixed['question_digest']!=question_digest:
                    raise StorageError('VERSION_CONFLICT')
                return {'delivery_id':did,**({'preview_bound':False} if progress_preview is not None else {})}
            if team_identity_answer:
                from .team_identity import read_identity,render_identity,BACKEND_MODEL
                guild=c.execute('SELECT guild_id FROM teams WHERE id=?',(scope.team_id,)).fetchone()[0]
                answer=render_identity(read_identity(c,guild),requester_user_id=scope.actor_id,about_requester=team_identity_self)
                model_id=BACKEND_MODEL
            elif expected_identity is not None:
                from .team_identity import read_identity
                guild=c.execute('SELECT guild_id FROM teams WHERE id=?',(scope.team_id,)).fetchone()[0]
                if read_identity(c,guild)!=expected_identity:raise StorageError('HISTORY_CHANGED')
            if settings_query is not None:
                if progress_preview is not None or team_identity_answer:raise StorageError('INVALID_ARGUMENT')
                from .settings_query import queue_reply
                return queue_reply(self,c,scope,request,snapshot,settings_query,session=session,question_digest=question_digest,
                                   did=did,prompt_version=prompt_version)
            queued = None
            if progress_preview is not None:
                # the preview is created FIRST, in this very transaction: any refusal aborts the whole turn before anything is stored
                try:
                    pending = c.execute('SELECT kind,required_confirmer FROM pending_actions WHERE id=? AND team_id=?',
                                        (progress_preview,scope.team_id)).fetchone()
                    if not pending or pending['kind']!='progress_share' or pending['required_confirmer']!=scope.actor_id:
                        raise StorageError('INVALID_EVIDENCE')
                    queued = self._queue_confirmation_preview_in_transaction(c,scope,progress_preview,snapshot=snapshot)
                except StorageError as exc:
                    raise PreviewUnavailable(exc.error_code) from None
            expiry = self.later(memory_seconds)
            c.execute('''INSERT INTO conversation_sessions(id,team_id,owner_user_id,scope_kind,origin_channel_id,source_id,state,created_at,memory_expires_at)
                VALUES (?,?,?,'dm',?,NULL,'active',?,?) ON CONFLICT(id) DO UPDATE SET memory_expires_at=excluded.memory_expires_at,state='active' ''',
                      (session,scope.team_id,scope.actor_id,channel,self.now(),expiry))
            question_id=identity(scope.team_id,'dm-input',event)
            self.resource(c,question_id,scope.team_id,'conversation_input',visibility='owner_only',owner=scope.actor_id,sources=required,provenance=snapshot)
            seq=c.execute('SELECT COALESCE(MAX(sequence_no),0)+1 FROM conversation_messages WHERE conversation_id=?',(session,)).fetchone()[0]
            self.insert(c,'conversation_messages',id=question_id,team_id=scope.team_id,conversation_id=session,sequence_no=seq,
                role='user',author_user_id=scope.actor_id,event_key='dm-input:'+event,content_digest=question_digest,
                resource_id=question_id,user_content=request['question'],created_at=self.now(),memory_expires_at=expiry)
            if queued is not None:
                # the ONE answer of this turn is the preview itself: bind the question/answer pair to its artifact and delivery
                # (no second artifact, no plain delivery); the event -> preview binding makes a replay return the same delivery
                self.insert(c,'conversation_messages',id=identity(queued['artifact_id'],'message'),team_id=scope.team_id,conversation_id=session,sequence_no=seq+1,
                    role='assistant',author_user_id=_dm_id(request['bot_user_id']),event_key='dm-output:'+event,
                    content_digest=c.execute('SELECT content_digest FROM artifacts WHERE id=?',(queued['artifact_id'],)).fetchone()[0],
                    resource_id=queued['artifact_id'],artifact_id=queued['artifact_id'],delivery_id=queued['delivery_id'],in_reply_to_id=question_id,
                    created_at=self.now(),memory_expires_at=expiry)
                binding={'session':session,'question_digest':question_digest,'pending_id':progress_preview,'delivery_id':queued['delivery_id'],
                         'artifact_id':queued['artifact_id']}
                self.insert(c,'operation_requests',id=identity(scope.team_id,'dm-progress-preview',event),team_id=scope.team_id,
                    idempotency_key='dm-progress-preview:'+event,tool_name=PREVIEW_BINDING_TOOL,actor_kind='user',actor_id=scope.actor_id,
                    request_digest=digest(binding),state='completed',result_json=canonical(binding),result_resource_id=queued['artifact_id'],
                    created_at=self.now(),completed_at=self.now())
                return {'delivery_id':queued['delivery_id'],'preview_bound':True}
            artifact=identity(scope.team_id,'dm-artifact',event)
            self.resource(c,artifact,scope.team_id,'artifact',visibility='owner_only',owner=scope.actor_id,sources=required,provenance=snapshot)
            self.insert(c,'artifacts',id=artifact,team_id=scope.team_id,purpose='query_answer',content=answer,content_digest=digest(answer),
                destination_kind='dm',destination_id=scope.actor_id,expires_at=self.later(86400),model_id=model_id,prompt_version=prompt_version)
            self.insert(c,'deliveries',id=did,team_id=scope.team_id,artifact_id=artifact,state='queued',available_at=self.now(),
                provider_nonce=uuid.uuid4().hex[:24],dedupe_key='dm-answer:'+event,created_at=self.now(),transport_kind='dm',requester_user_id=scope.actor_id)
            self.insert(c,'conversation_messages',id=identity(artifact,'message'),team_id=scope.team_id,conversation_id=session,sequence_no=seq+1,
                role='assistant',author_user_id=_dm_id(request['bot_user_id']),event_key='dm-output:'+event,content_digest=digest(answer),
                resource_id=artifact,artifact_id=artifact,delivery_id=did,in_reply_to_id=question_id,created_at=self.now(),memory_expires_at=expiry)
            delivery=c.execute('SELECT * FROM deliveries WHERE id=?',(did,)).fetchone()
            fixed={'kind':'private_chat','dm_channel_id':channel,'session':session,'question_digest':question_digest,'sources':list(required)}
            self.insert(c,'operation_requests',id=identity(did,'authority'),team_id=scope.team_id,idempotency_key='workflow-delivery:'+did,
                tool_name='workflow_delivery_v1',actor_kind='user',actor_id=scope.actor_id,request_digest=digest({'binding':_binding(self,c,delivery),'authority':fixed}),
                state='completed',result_json=canonical(fixed),result_resource_id=artifact,created_at=self.now(),completed_at=self.now())
            return {'delivery_id':did}
