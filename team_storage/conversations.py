"""Scoped, expiring conversation memory; assistant output is never a project evidence source."""
import json
import uuid

from .common import StorageError, canonical, digest, identity
from .settings_lifecycle import RETAINED_SQL

def _complete_pairs(kept):
    """[(row, item)] -> only questions whose answer is also kept, and answers whose question is."""
    questions={row['id'] for row,item in kept if item['role']=='user'}
    answered={row['in_reply_to_id'] for row,item in kept if item['role']=='assistant'}
    return [(row,item) for row,item in kept
            if (row['id'] in answered if item['role']=='user' else row['in_reply_to_id'] in questions)]


def _message_text(c,row,team):
    """Text of one already-authorized row (answer artifact or own question), re-checked live."""
    if row['role']=='assistant':
        found=c.execute('SELECT content FROM artifacts WHERE id=? AND team_id=? AND redacted_at IS NULL AND deleted_at IS NULL AND invalidated_at IS NULL',
                        (row['artifact_id'],team)).fetchone()
    else:
        found=c.execute('SELECT user_content FROM conversation_messages WHERE id=? AND team_id=? AND deleted_at IS NULL',
                        (row['id'],team)).fetchone()
    return found[0] if found else None


class ConversationMixin:
    def conversation_metadata(self,guild_id,channel_id,owner_id,*,private=False,limit=8):
        """Only source metadata, not content. The adapter must verify these sources live."""
        with self.connection() as c:
            team=identity('guild',str(guild_id))
            session=identity(team,'conversation',str(owner_id),str(channel_id),'private' if private else 'channel')
            rows=c.execute('''SELECT DISTINCT s.id,s.channel_id,s.kind,s.parent_channel_id FROM conversation_messages m
                JOIN resource_sources rs ON rs.resource_id=m.resource_id AND rs.team_id=m.team_id
                JOIN sources s ON s.id=rs.source_id AND s.team_id=rs.team_id
                JOIN conversation_sessions cs ON cs.id=m.conversation_id AND cs.team_id=m.team_id
                WHERE m.conversation_id=? AND cs.owner_user_id=? AND m.memory_expires_at>? AND cs.memory_expires_at>? AND m.deleted_at IS NULL''',
                (session,str(owner_id),self.now(),self.now())).fetchall()
            return [dict(row) for row in rows]

    def memory_channel_sources(self,guild_id,channel_id,owner_id,*,private=False):
        """Context Builder probe (no text, no other channel's metadata): IDs of present sources
        of exactly this channel/thread that label live memory of this owner's active session.
        Empty means nothing eligible, so the ingress makes no network call."""
        with self.connection() as c:
            team=identity('guild',str(guild_id))
            session=identity(team,'conversation',str(owner_id),str(channel_id),'private' if private else 'channel')
            rows=c.execute('''SELECT DISTINCT s.id FROM conversation_sessions cs
                JOIN conversation_messages m ON m.conversation_id=cs.id AND m.team_id=cs.team_id
                JOIN resource_sources rs ON rs.resource_id=m.resource_id AND rs.team_id=m.team_id
                JOIN sources s ON s.id=rs.source_id AND s.team_id=rs.team_id
                WHERE cs.id=? AND cs.owner_user_id=? AND cs.state='active' AND cs.memory_expires_at>?
                  AND m.memory_expires_at>? AND m.deleted_at IS NULL AND m.redacted_at IS NULL
                  AND s.channel_id=? AND s.availability='present' ORDER BY s.id''',
                (session,str(owner_id),self.now(),self.now(),str(channel_id))).fetchall()
            return [row[0] for row in rows]

    def conversation_context(self,guild_id,channel_id,owner_id,allowed_source_ids,*,private=False,limit=8,provenance=None,strict=False):
        """Called only after trusted live access checks; does not accept model-supplied grants.

        strict (Context Builder ingress): a row must carry at least one source and all of
        them must be granted; a question and its answer enter only together (no orphan
        question or answer when the other half is restricted, unsent, invalidated or cut
        by the limit), closed sessions, redacted messages and superseded answers are excluded.
        Metadata (no text) is filtered first; text is read only for rows that passed.
        Provenance observes only the rows actually returned."""
        with self.connection() as c:
            team=identity('guild',str(guild_id))
            session=identity(team,'conversation',str(owner_id),str(channel_id),'private' if private else 'channel')
            extra=(" AND cs.state='active' AND m.redacted_at IS NULL AND a.superseded_at IS NULL"
                   " AND (m.role='assistant' OR pa.superseded_at IS NULL)") if strict else ''
            rows=c.execute('''SELECT m.id,m.role,m.resource_id,m.in_reply_to_id,m.artifact_id,m.redacted_at,
                    a.redacted_at AS answer_redacted,a.deleted_at AS answer_deleted,a.invalidated_at AS answer_invalidated,d.state AS delivery_state,r.visibility,r.private_owner_user_id,
                    pa.id AS pair_id,pa.redacted_at AS pair_redacted,pa.deleted_at AS pair_deleted,pa.invalidated_at AS pair_invalidated,pd.state AS pair_state
                FROM conversation_messages m JOIN conversation_sessions cs ON cs.id=m.conversation_id AND cs.team_id=m.team_id
                JOIN resources r ON r.id=m.resource_id AND r.team_id=m.team_id
                LEFT JOIN artifacts a ON a.id=m.artifact_id AND a.team_id=m.team_id
                LEFT JOIN deliveries d ON d.id=m.delivery_id AND d.team_id=m.team_id
                LEFT JOIN conversation_messages reply ON reply.in_reply_to_id=m.id AND reply.role='assistant'
                LEFT JOIN artifacts pa ON pa.id=reply.artifact_id AND pa.team_id=m.team_id
                LEFT JOIN deliveries pd ON pd.id=reply.delivery_id AND pd.team_id=m.team_id
                WHERE m.conversation_id=? AND cs.owner_user_id=? AND m.memory_expires_at>? AND cs.memory_expires_at>? AND m.deleted_at IS NULL'''+extra+'''
                ORDER BY m.sequence_no DESC LIMIT ?''',(session,str(owner_id),self.now(),self.now(),min(max(int(limit),1),20))).fetchall()
            context=[];kept=[]
            for row in reversed(rows):
                required=self.source_ids(c,row['resource_id'],team)
                if not set(required).issubset(set(allowed_source_ids)) or (strict and not required):
                    continue
                if row['visibility']=='owner_only' and row['private_owner_user_id']!=str(owner_id):
                    continue
                if row['visibility']=='owner_and_leader':
                    continue
                if not private and row['role']=='assistant' and row['visibility']!='source_readers':
                    continue
                if row['role']=='assistant':
                    if row['delivery_state']!='sent' or row['answer_redacted'] or row['answer_deleted'] or row['answer_invalidated']:
                        continue
                else:
                    if row['redacted_at'] or not row['pair_id'] or row['pair_state']!='sent' or row['pair_redacted'] or row['pair_deleted'] or row['pair_invalidated']:
                        continue
                content=_message_text(c,row,team)
                if content:
                    kept.append((row,{'role':row['role'],'text':content[:4000],'kind':'assistant_output' if row['role']=='assistant' else 'prior_user_input','source_ids':required}))
            if strict:kept=_complete_pairs(kept)
            for row,item in kept:
                if provenance is not None:
                    provenance.observe_resource(self,c,row['resource_id'])
                    if private:provenance.observe_private(owner_id)
                context.append(item)
            return context

    def prepare_reply(self,request,answer,*,model_id=None,prompt_version=None,source_ids=(),memory_seconds=86400,delivery_seconds=86400,expected_history_version=None,retention_seconds=None,team_identity_answer=False,team_identity_self=False,expected_identity=None,provenance=None,bind=None):
        """Persist the answer, user input and outbox atomically before any Discord send.
        ``bind`` (TRUSTED callers only, never request data): ``bind(connection, delivery_id)`` runs inside THIS transaction right
        after the delivery is inserted; it may seal the delivery (P53 preview) or raise, which rolls the whole reply back. A replay
        of an already stored reply returns before it (the original transaction already carried the seal)."""
        if retention_seconds is not None: memory_seconds=retention_seconds  # compatibility: now memory only
        if not isinstance(answer,str) or not answer.strip() or memory_seconds<=0 or delivery_seconds<=0:
            raise StorageError('INVALID_ARGUMENT')
        guild=str(request['guild_id']);channel=str(request['channel_id']);owner=str(request['member_id'])
        event=str(request['event_key']);private=bool(request.get('private',False))
        transport=request.get('transport','reply')
        if transport not in ('reply','edit','dm','channel') or (private != (transport=='dm')):
            raise StorageError('INVALID_ARGUMENT')
        expected=identity(guild,'reply',event)
        with self.connection(write=True) as c:
            deleted_table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_messages'").fetchone()
            if request.get('message_id') and deleted_table and c.execute('SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?',(int(guild),int(request['message_id']))).fetchone():
                raise StorageError('STALE_JOB','Question was deleted before the answer was prepared')
            prior=c.execute('''SELECT d.id,d.requester_user_id,m.content_digest,cs.origin_channel_id,persisted.content AS persisted_answer
                FROM deliveries d JOIN conversation_messages a ON a.delivery_id=d.id
                JOIN artifacts persisted ON persisted.id=d.artifact_id AND persisted.team_id=d.team_id
                JOIN conversation_messages m ON m.id=a.in_reply_to_id
                JOIN conversation_sessions cs ON cs.id=m.conversation_id WHERE d.id=?''',(expected,)).fetchone()
            if prior:
                if prior['requester_user_id']!=owner or prior['origin_channel_id']!=channel or prior['content_digest']!=digest(request['question']):
                    raise StorageError('VERSION_CONFLICT')
                return {'delivery_id':expected,**({'text':prior['persisted_answer']} if expected_identity is not None or team_identity_answer else {})}
            team,source=self.scope(c,guild,channel,kind=request.get('source_kind','text_channel'),parent_channel_id=request.get('parent_channel_id'))
            if team_identity_answer:
                from .team_identity import read_identity,render_identity,BACKEND_MODEL
                answer=render_identity(read_identity(c,guild),requester_user_id=owner,about_requester=team_identity_self)
                model_id=BACKEND_MODEL
            elif expected_identity is not None:
                from .team_identity import read_identity
                if read_identity(c,guild)!=expected_identity:
                    raise StorageError('HISTORY_CHANGED','Team identity changed during generation')
            current=c.execute('SELECT history_version,availability FROM sources WHERE id=?',(source,)).fetchone()
            if current['availability']!='present' or (expected_history_version is not None and current['history_version']!=expected_history_version):
                raise StorageError('HISTORY_CHANGED','Source history changed during generation')
            required=sorted(set(source_ids)|{source}|(set(provenance.source_ids) if provenance is not None else set()))
            if any(c.execute('SELECT 1 FROM sources WHERE id=? AND team_id=?',(s,team)).fetchone() is None for s in required):
                raise StorageError('INVALID_EVIDENCE')
            session=identity(team,'conversation',owner,channel,'private' if private else 'channel')
            expiry=self.later(memory_seconds)
            c.execute('''INSERT INTO conversation_sessions(id,team_id,owner_user_id,scope_kind,origin_channel_id,source_id,state,created_at,memory_expires_at)
                VALUES (?,?,?,?,?,?,'active',?,?) ON CONFLICT(id) DO UPDATE SET memory_expires_at=excluded.memory_expires_at,state='active' ''',
                (session,team,owner,'dm' if private else 'channel',channel,None if private else source,self.now(),expiry))
            question_id=identity(team,'question',event)
            self.resource(c,question_id,team,'conversation_input',visibility='owner_only',owner=owner,sources=required,provenance=provenance)
            seq=c.execute('SELECT COALESCE(MAX(sequence_no),0)+1 FROM conversation_messages WHERE conversation_id=?',(session,)).fetchone()[0]
            self.insert(c,'conversation_messages',id=question_id,team_id=team,conversation_id=session,sequence_no=seq,role='user',author_user_id=owner,event_key='input:'+event,content_digest=digest(request['question']),resource_id=question_id,user_content=request['question'],reply_to_provider_message_id=request.get('reply_to_message_id'),created_at=self.now(),memory_expires_at=expiry)
            artifact=identity(team,'answer',event)
            self.resource(c,artifact,team,'artifact',visibility='owner_only' if private else 'source_readers',owner=owner if private else None,sources=required,provenance=provenance)
            self.insert(c,'artifacts',id=artifact,team_id=team,purpose='query_answer',content=answer,expires_at=self.later(delivery_seconds),destination_kind='dm' if private else 'channel',destination_id=owner if private else channel,content_digest=digest(answer),model_id=model_id,prompt_version=prompt_version)
            self.insert(c,'deliveries',id=expected,team_id=team,artifact_id=artifact,state='queued',available_at=self.now(),provider_nonce=uuid.uuid4().hex[:24],dedupe_key='answer:'+event,created_at=self.now(),transport_kind=transport,target_message_id=request.get('target_message_id'),requester_user_id=owner,reply_to_message_id=request.get('message_id'),contact_failure_reported=0)
            self.insert(c,'conversation_messages',id=identity(team,'answer-message',event),team_id=team,conversation_id=session,sequence_no=seq+1,role='assistant',author_user_id=str(request['bot_user_id']),event_key='output:'+event,content_digest=digest(answer),resource_id=artifact,artifact_id=artifact,delivery_id=expected,in_reply_to_id=question_id,created_at=self.now(),memory_expires_at=expiry)
            if bind is not None:bind(c,expected)
            return {'delivery_id':expected,**({'text':answer} if team_identity_answer else {})}

    def cleanup_expired(self):
        with self.connection(write=True) as c:
            now=self.now()
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE expires_at<=?)",(now,))
            # Delivery expiry stops sends; it never erases the archive.
            # Conversation memory expiry changes eligibility only; raw history remains.
            c.execute("UPDATE conversation_sessions SET state='closed' WHERE memory_expires_at<=?",(now,))
            c.execute("""UPDATE operation_requests SET result_json=NULL WHERE tool_name='settings_candidate_v1'
                AND result_json IS NOT NULL AND json_extract(result_json,'$.expires_at')<=?""",(now,))
            c.execute('''UPDATE pending_actions SET immutable_payload=NULL,redacted_at=?
                WHERE expires_at<=? AND immutable_payload IS NOT NULL
                AND (state<>'confirmed'
                  OR (kind='progress_share' AND EXISTS(SELECT 1 FROM tasks t WHERE t.id=pending_actions.task_id AND (t.version<>pending_actions.base_version OR t.status IN ('completed','cancelled'))))
                  OR (kind='team_settings' AND (SELECT COALESCE(MAX(ts.version),0) FROM team_settings ts WHERE ts.team_id=pending_actions.team_id)<>base_version)
                  OR EXISTS(SELECT 1 FROM confirmation_events ce WHERE ce.pending_action_id=pending_actions.id
                    AND (EXISTS(SELECT 1 FROM team_settings ts WHERE ts.confirmation_event_id=ce.id)
                      OR EXISTS(SELECT 1 FROM progress_updates p WHERE p.confirmation_event_id=ce.id)
                      OR EXISTS(SELECT 1 FROM artifacts a WHERE a.confirmation_event_id=ce.id))))
                AND NOT EXISTS(SELECT 1 FROM artifacts a JOIN deliveries d ON d.artifact_id=a.id WHERE a.pending_action_id=pending_actions.id AND d.processing_state='active' AND d.state<>'sent')
                AND NOT '''+RETAINED_SQL,(now,now))
            # P38-C: RETAINED_SQL keeps only the structured payload of still-eligible unfinished
            # settings drafts readable for an explicit resume. Their expires_at (authority),
            # previews, private excerpts and candidate ledgers keep their exact TTLs above/below.
            c.execute('UPDATE command_evidence SET evidence_excerpt=NULL,redacted_at=? WHERE expires_at<=? AND evidence_excerpt IS NOT NULL',(now,now))

    def history_version_snapshot(self,guild_id,channel_id,*,kind='text_channel',parent_channel_id=None):
        """Capture before loading memory/model input, so source deletion invalidates in-flight work."""
        with self.connection(write=True) as c:
            _,source=self.scope(c,guild_id,channel_id,kind=kind,parent_channel_id=parent_channel_id)
            row=c.execute('SELECT history_version,availability FROM sources WHERE id=?',(source,)).fetchone()
            if row['availability']!='present': raise StorageError('STALE_JOB')
            return row['history_version']

    def invalidate_source_answers(self,c,source,reason='source_message_deleted'):
        """Conservative channel-level provenance: also covers answers quoting earlier answers."""
        resources='SELECT resource_id FROM resource_sources WHERE source_id=?'
        c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,?) WHERE purpose='query_answer' AND id IN ("+resources+')',(self.now(),reason,source))
        c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE invalidated_at IS NOT NULL AND id IN ("+resources+'))',(source,))
        c.execute('UPDATE sources SET history_version=history_version+1 WHERE id=?',(source,))

    def redact_deleted_message(self,c,guild_id,message_id,*,channel_id=None):
        """Compatibility name: soft-delete history; never erase its original text."""
        team=identity('guild',str(guild_id));event='input:message:'+str(message_id)
        question=c.execute('SELECT id FROM conversation_messages WHERE team_id=? AND event_key=?',(team,event)).fetchone()
        if question:
            c.execute('UPDATE conversation_messages SET deleted_at=COALESCE(deleted_at,?) WHERE id=?',(self.now(),question[0]))
            outputs=[r[0] for r in c.execute("SELECT artifact_id FROM conversation_messages WHERE team_id=? AND in_reply_to_id=? AND role='assistant'",(team,question[0]))]
        else: outputs=[]
        deleted_outputs=[r[0] for r in c.execute("SELECT a.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE d.team_id=? AND a.purpose='query_answer' AND d.provider_message_id=?",(team,str(message_id)))]
        for artifact in deleted_outputs:
            c.execute('UPDATE artifacts SET deleted_at=COALESCE(deleted_at,?) WHERE id=?',(self.now(),artifact))
            c.execute('UPDATE conversation_messages SET deleted_at=COALESCE(deleted_at,?) WHERE artifact_id=?',(self.now(),artifact))
        for artifact in set(outputs+deleted_outputs):
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='cancelled' WHERE artifact_id=? AND state<>'sent'",(artifact,))
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'message_deleted') WHERE id=?",(self.now(),artifact))
        if channel_id is not None:
            source=identity(team,'channel',str(channel_id))
            if c.execute('SELECT 1 FROM sources WHERE id=?',(source,)).fetchone(): self.invalidate_source_answers(c,source)
