"""Formal task/settings operations. Discord adapters validate sources before calling these APIs."""
import json
import uuid
from .common import StorageError, canonical, digest, identity, utc

class TaskMixin:
    def apply_settings(self,team,actor,confirmation_event_id,*,effective_at=None):
        with self.connection(write=True) as c:
            return self._apply_settings_in_transaction(c,team,actor,confirmation_event_id,effective_at=effective_at)

    def _apply_settings_in_transaction(self, c,team,actor,confirmation_event_id,*,effective_at=None,strict=False):
        self.leader(c,team,actor)
        e=c.execute('''SELECT ce.*,pa.immutable_payload,pa.base_version,pa.state AS pending_state FROM confirmation_events ce
            JOIN pending_actions pa ON pa.id=ce.pending_action_id AND pa.team_id=ce.team_id
            WHERE ce.id=? AND ce.team_id=? AND ce.action_kind='team_settings' ''',(confirmation_event_id,team)).fetchone()
        if not e or e['confirmer_user_id']!=str(actor):
            raise StorageError('CONFIRMATION_REQUIRED')
        previous=c.execute('SELECT version FROM team_settings WHERE confirmation_event_id=?',(confirmation_event_id,)).fetchone()
        if previous: return previous[0]
        if not e['immutable_payload'] or e['pending_state']!='confirmed':
            raise StorageError('CONFIRMATION_REQUIRED')
        current=c.execute('SELECT COALESCE(MAX(version),0) FROM team_settings WHERE team_id=?',(team,)).fetchone()[0]
        if current!=e['base_version']: raise StorageError('VERSION_CONFLICT')
        config=self.validate_settings(json.loads(e['immutable_payload'])['data'])
        if strict:
            from .team_settings import validate_candidate
            checked=validate_candidate(config)
            if checked['missing_fields'] or checked['validation_issues']:raise StorageError('INVALID_ARGUMENT')
        now=self.now()
        effective=utc(effective_at) if effective_at else now
        if effective<now: raise StorageError('INVALID_ARGUMENT','Settings cannot apply retroactively')
        latest=c.execute('SELECT MAX(effective_at) FROM team_settings WHERE team_id=?',(team,)).fetchone()[0]
        if latest and effective<=latest: raise StorageError('VERSION_CONFLICT')
        high=c.execute("SELECT MAX(window_end) FROM daily_summary_windows WHERE team_id=? AND state<>'superseded'",(team,)).fetchone()[0]
        if high and effective<high: raise StorageError('VERSION_CONFLICT','Settings overlap sealed summary windows')
        values={key:config.get(key) for key in ['timezone','followup_interval_minutes','max_followups','leader_report_mode','no_response_report_after_minutes','daily_summary_time','contact_failed_after_minutes']}
        values.update({key:canonical(config[key]) for key in ['remind_before_minutes','leader_report_events','delivery_windows']})
        values['leader_report_schedule']=canonical(config['leader_report_schedule']) if config.get('leader_report_schedule') else None
        self.insert(c,'team_settings',team_id=team,version=current+1,confirmation_event_id=e['id'],confirmed_by=str(actor),effective_at=effective,**values)
        # P30: the job of a planner WINDOW belongs to an interval that already closed (its window row pins the settings version that governed
        # it); a settings change never stales it - it only splits the FUTURE interval at ``effective``. A daily job without a window keeps the guard.
        c.execute("UPDATE scheduled_jobs SET state='stale' WHERE team_id=? AND state IN ('queued','retry_pending') AND settings_version<>? AND scheduled_at>=? "
                  "AND NOT EXISTS (SELECT 1 FROM daily_summary_windows w WHERE w.id=scheduled_jobs.id AND w.team_id=scheduled_jobs.team_id)",(team,current+1,effective))
        return current+1

    def assign_task(self,team,actor,title,description,owner,due_at,*,source_ids,assignment_event_key,source_ref_id=None,private_evidence=None,collaborators=(),proposal_id=None,owner_source_access='unknown',provenance=None,private_evidence_ref=None,operation_digest=None):
        declared_sources=tuple(sorted(set(source_ids)))
        if operation_digest is not None and (provenance is None or not isinstance(operation_digest,str) or len(operation_digest)!=64):
            raise StorageError('INVALID_ARGUMENT')
        if provenance is not None:
            if provenance.team_id!=team:raise StorageError('INVALID_EVIDENCE')
            source_ids=tuple(sorted(set(source_ids)|set(provenance.source_ids)))
        if private_evidence is not None and private_evidence_ref is not None:raise StorageError('INVALID_ARGUMENT')
        collaborators=tuple(map(str,collaborators))
        if not title.strip() or not assignment_event_key or not source_ids or owner_source_access not in ('allow','deny','unknown'):
            raise StorageError('INVALID_ARGUMENT')
        due=utc(due_at); task_id=identity(team,'assignment',assignment_event_key)
        fingerprint=digest({'actor':str(actor),'title':title,'description':description,'owner':str(owner),'due':due,'sources':sorted(set(source_ids)),'source_ref_id':source_ref_id,'collaborators':sorted(set(map(str,collaborators))),'proposal_id':proposal_id,**({'evidence_ids':provenance.evidence_ids} if provenance else {}),**({'private_evidence_ref':private_evidence_ref.id} if private_evidence_ref else {})})
        if operation_digest is not None:
            # The named plan binds semantic input. Incidental memory/evidence reads
            # can grow on a retry without changing an already committed command.
            fingerprint=digest({'operation_digest':operation_digest,'actor':str(actor),'title':title,
                'description':description,'owner':str(owner),'due':due,'sources':declared_sources,
                'source_ref_id':source_ref_id,'collaborators':sorted(set(collaborators)),'proposal_id':proposal_id,
                'private_evidence_ref':private_evidence_ref.id if private_evidence_ref else None})
        with self.connection(write=True) as c:
            return self._assign_task_in_transaction(c,team,actor,title,description,owner,due,task_id=task_id,fingerprint=fingerprint,
                source_ids=source_ids,assignment_event_key=assignment_event_key,source_ref_id=source_ref_id,
                private_evidence=private_evidence,collaborators=collaborators,proposal_id=proposal_id,
                owner_source_access=owner_source_access,provenance=provenance,private_evidence_ref=private_evidence_ref)

    def _assign_task_in_transaction(self,c,team,actor,title,description,owner,due,*,task_id,fingerprint,source_ids,assignment_event_key,
                                    source_ref_id,private_evidence,collaborators,proposal_id,owner_source_access,provenance,private_evidence_ref,
                                    meeting_id=None):
        """Pure extraction of assign_task's transaction body; callers own the transaction. ``meeting_id`` (P59): an optional,
        already VERIFIED label (``task_origin.origin_from_evidence`` checked it names a meeting of this team and source) written
        ONLY into a task this call newly creates. It is never identity or dedupe, and an existing task (the replay branch below)
        is returned untouched, so a replay never edits or labels it."""
        self.leader(c,team,actor)
        old=c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',(task_id,team)).fetchone()
        if old:
            operation=c.execute('SELECT request_digest FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,'assignment:'+assignment_event_key)).fetchone()
            if not operation or operation[0]!=fingerprint: raise StorageError('VERSION_CONFLICT')
            return dict(old)
        if not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",(team,str(owner))).fetchone():
            raise StorageError('INVALID_ARGUMENT','Owner must be a current team member')
        if any(not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                             (team,user)).fetchone() for user in set(map(str,collaborators))):
            raise StorageError('INVALID_ARGUMENT','Collaborators must be current team members')
        if source_ref_id and not c.execute('SELECT 1 FROM source_refs WHERE id=? AND team_id=? AND author_id=?',(source_ref_id,team,str(actor))).fetchone():
            raise StorageError('INVALID_EVIDENCE')
        if source_ref_id:
            from .evidence import validate_current_ref
            if provenance is None or source_ref_id not in provenance.captured_ids:
                raise StorageError('INVALID_EVIDENCE')
            validate_current_ref(c,team,source_ref_id,actor)
            evidence_source=c.execute('SELECT source_id FROM source_refs WHERE id=?',(source_ref_id,)).fetchone()[0]
            if evidence_source not in source_ids: raise StorageError('INVALID_EVIDENCE')
        evidence=self._private_evidence(c,team,actor,**private_evidence) if private_evidence else None
        if private_evidence_ref is not None:
            from .evidence import validate_private_ref
            evidence=validate_private_ref(c,team,actor,private_evidence_ref,self.now(),purpose='task_assignment',resource_id=task_id)
        # Event IDs without content proof may only be used by a trusted interaction adapter.
        self.resource(c,task_id,team,'task',sources=source_ids,provenance=provenance)
        label={} if meeting_id is None else {'meeting_id':meeting_id}
        self.insert(c,'tasks',**label,id=task_id,team_id=team,proposal_id=proposal_id,title=title,description=description,owner_user_id=str(owner),due_at=due,status='in_progress',activation_state='active' if owner_source_access=='allow' else 'awaiting_leader_decision',activation_reason=None if owner_source_access=='allow' else ('ACCESS_DENIED_USER' if owner_source_access=='deny' else 'PERMISSION_UNVERIFIED'),assigned_by=str(actor),assigned_at=self.now(),assignment_source_ref_id=source_ref_id,assignment_event_key=assignment_event_key,assignment_evidence_id=evidence,version=1)
        if source_ref_id:
            c.execute('INSERT OR IGNORE INTO resource_evidence(resource_id,team_id,source_id,source_ref_id) VALUES (?,?,?,?)',(task_id,team,evidence_source,source_ref_id))
        for user in sorted(set(map(str,collaborators))):
            if user!=str(owner): self.insert(c,'task_collaborators',team_id=team,task_id=task_id,user_id=user)
        self._change(c,team,task_id,actor,0,1,{},dict(c.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()),'assignment',source_ids,provenance=provenance,command_event_key=assignment_event_key,command_evidence_id=evidence)
        self.insert(c,'operation_requests',id=identity(team,'operation','assignment:'+assignment_event_key),team_id=team,idempotency_key='assignment:'+assignment_event_key,tool_name='assign_task',actor_kind='user',actor_id=str(actor),request_digest=fingerprint,state='completed',result_resource_id=task_id,resource_kind='task',created_at=self.now(),completed_at=self.now())
        return dict(c.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone())

    def get_task_progress(self,team,task_id,actor,allowed_source_ids):
        """Low-level trusted adapter API: allowed_source_ids MUST come from live checks. Readers: the current leader or the live
        owner of this task; the latest update is returned only when ``authority.progress_visible`` allows THIS reader."""
        from .authority import progress_visible, task_reader
        with self.connection() as c:
            row=task_reader(c,team,str(actor),task_id)
            required=set(self.source_ids(c,task_id,team))
            if not required.issubset(set(allowed_source_ids)): raise StorageError('ACCESS_DENIED_USER')
            progress=c.execute('SELECT * FROM progress_updates WHERE task_id=? AND team_id=? ORDER BY confirmed_at DESC,id DESC LIMIT 1',(task_id,team)).fetchone()
            if progress and not set(self.source_ids(c,progress['id'],team)).issubset(set(allowed_source_ids)):
                raise StorageError('ACCESS_DENIED_USER')
            if progress and not progress_visible(c,team,progress,row,actor): progress=None
            return {'task':dict(row),'progress':{k:progress[k] for k in ('status','shared_text','blockers','estimated_completion_at','confirmed_at')} if progress else None}

    def _change(self,c,team,task_id,actor,old_version,new_version,before,after,reason,sources,*,provenance=None,**evidence):
        rid=str(uuid.uuid4());self.resource(c,rid,team,'task_change',sources=sources,provenance=provenance)
        self.insert(c,'task_changes',id=rid,team_id=team,task_id=task_id,old_version=old_version,new_version=new_version,actor_id=str(actor),reason=reason,before_json=canonical(before),after_json=canonical(after),changed_at=self.now(),**evidence)

    def update_task(self,team,task_id,actor,expected_version,changes,*,event_key,reason):
        allowed={'title','description','owner_user_id','due_at','status','activation_state'}
        if not changes or set(changes)-allowed: raise StorageError('INVALID_ARGUMENT')
        with self.connection(write=True) as c:
            return self._update_task_in_transaction(c,team,task_id,actor,expected_version,changes,event_key=event_key,reason=reason)

    def _update_task_in_transaction(self,c,team,task_id,actor,expected_version,changes,*,event_key,reason,provenance=None,owner_access=None,pause_reason=None):
        """Body of update_task; the caller owns the transaction. ``owner_access`` (allow|deny|unknown, a FRESH live decision
        for a NEW owner), ``pause_reason`` (the task's lineage grew and its CURRENT owner was not cleared on it: pause until a
        leader decision) and ``provenance`` are only passed by the checked task_ops service; low-level callers keep the
        original behaviour (an owner change always pauses until a separate leader decision)."""
        allowed={'title','description','owner_user_id','due_at','status','activation_state'}
        if not changes or set(changes)-allowed: raise StorageError('INVALID_ARGUMENT')
        if 'status' in changes and changes['status'] not in ('in_progress','blocked','completed','cancelled'): raise StorageError('INVALID_ARGUMENT')
        normalized={k:utc(v) if k=='due_at' else str(v) if k=='owner_user_id' else v for k,v in changes.items()}
        request_digest=digest({'task_id':task_id,'actor':str(actor),'version':expected_version,'changes':normalized,'reason':reason})
        self.leader(c,team,actor)
        previous=c.execute('SELECT actor_id,task_id,before_json,after_json,reason FROM task_changes WHERE team_id=? AND command_event_key=?',(team,event_key)).fetchone()
        if previous:
            after=json.loads(previous['after_json'])
            operation=c.execute('SELECT request_digest FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,'update:'+event_key)).fetchone()
            if not operation or operation[0]!=request_digest: raise StorageError('VERSION_CONFLICT')
            if previous['actor_id']!=str(actor) or previous['task_id']!=task_id or previous['reason']!=reason:
                raise StorageError('VERSION_CONFLICT')
            for key,value in changes.items():
                wanted=utc(value) if key=='due_at' else str(value) if key=='owner_user_id' else value
                if after.get(key)!=wanted: raise StorageError('VERSION_CONFLICT')
            return after
        old=c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',(task_id,team)).fetchone()
        if not old: raise StorageError('NOT_FOUND')
        if old['version']!=expected_version: raise StorageError('VERSION_CONFLICT')
        values=dict(changes)
        if 'status' in values and old['status'] not in ('completed','cancelled') and values['status'] not in (old['status'],'cancelled'):
            raise StorageError('ROLE_REQUIRED','Only the owner may publish a progress status')
        if 'due_at' in values: values['due_at']=utc(values['due_at'])
        if 'owner_user_id' in values:
            values['owner_user_id']=str(values['owner_user_id'])
            if not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",(team,values['owner_user_id'])).fetchone():
                raise StorageError('INVALID_ARGUMENT','Owner must be a current team member')
            values['activation_state']='awaiting_leader_decision'
            values['activation_reason']='PERMISSION_UNVERIFIED'
            if owner_access is not None:
                if owner_access not in ('allow','deny','unknown'): raise StorageError('INVALID_ARGUMENT')
                if owner_access=='allow': values['activation_state'],values['activation_reason']='active',None
                elif owner_access=='deny': values['activation_reason']='ACCESS_DENIED_USER'
        if pause_reason is not None:
            if pause_reason not in ('ACCESS_DENIED_USER','PERMISSION_UNVERIFIED'): raise StorageError('INVALID_ARGUMENT')
            values['activation_state'],values['activation_reason']='awaiting_leader_decision',pause_reason
        if values.get('activation_state')=='active' and owner_access is None:
            # Re-activation requires a separate live authorization decision at the adapter.
            raise StorageError('PERMISSION_UNVERIFIED')
        if old['status'] in ('completed','cancelled') and values.get('status') not in (None,old['status']):
            if values['status']!='in_progress' or 'due_at' not in values:
                raise StorageError('INVALID_ARGUMENT','Reopening goes to in_progress and requires an explicit deadline')
            values['completed_at']=None
            values['cancelled_at']=None
        if values.get('status')=='completed': values['completed_at']=self.now()
        if values.get('status')=='cancelled': values['cancelled_at']=self.now()
        values['version']=expected_version+1
        query=','.join(k+'=?' for k in values)
        c.execute('UPDATE tasks SET '+query+' WHERE id=? AND team_id=? AND version=?',(*values.values(),task_id,team,expected_version))
        new=dict(c.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone())
        self._change(c,team,task_id,actor,expected_version,expected_version+1,dict(old),new,reason,self.source_ids(c,task_id,team),provenance=provenance,command_event_key=event_key)
        self.insert(c,'operation_requests',id=identity(team,'update-operation',event_key),team_id=team,idempotency_key='update:'+event_key,tool_name='update_task',actor_kind='user',actor_id=str(actor),request_digest=request_digest,state='completed',result_resource_id=task_id,resource_kind='task',created_at=self.now(),completed_at=self.now())
        if set(changes)&{'title','owner_user_id','due_at','status','activation_state'}:
            c.execute("UPDATE scheduled_jobs SET state='stale' WHERE task_id=? AND state IN ('queued','retry_pending')",(task_id,))
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND (artifact_id IN (SELECT id FROM artifacts WHERE task_id=?) OR job_id IN (SELECT id FROM scheduled_jobs WHERE task_id=?))",(task_id,task_id))
            c.execute("UPDATE inquiries SET state='closed',version=version+1 WHERE task_id=? AND state<>'closed'",(task_id,))
        else:
            # Description-only edits do not alter addressee, schedule or inquiry message.
            c.execute("UPDATE scheduled_jobs SET task_version=? WHERE task_id=? AND task_version=? AND state IN ('queued','retry_pending')",(new['version'],task_id,expected_version))
            c.execute("UPDATE inquiries SET task_version=?,version=version+1 WHERE task_id=? AND state<>'closed'",(new['version'],task_id))
        return new

    def activate_task(self,team,task_id,actor,expected_version,*,owner_access,event_key):
        """Trusted adapter passes the result of a fresh source check AND a leader decision."""
        if owner_access!='allow': raise StorageError('PERMISSION_UNVERIFIED')
        with self.connection(write=True) as c:
            self.leader(c,team,actor)
            prior=c.execute('SELECT actor_id,task_id,old_version,after_json,reason FROM task_changes WHERE team_id=? AND command_event_key=?',(team,event_key)).fetchone()
            if prior:
                if prior['actor_id']!=str(actor) or prior['task_id']!=task_id or prior['old_version']!=expected_version or prior['reason']!='leader_activation':
                    raise StorageError('VERSION_CONFLICT')
                return json.loads(prior['after_json'])
            task=c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',(task_id,team)).fetchone()
            if not task: raise StorageError('NOT_FOUND')
            from .membership import require_member
            require_member(c,team,task['owner_user_id'])
            if task['version']!=expected_version: raise StorageError('VERSION_CONFLICT')
            c.execute("UPDATE tasks SET activation_state='active',activation_reason=NULL,version=version+1 WHERE id=? AND version=?",(task_id,expected_version))
            updated=dict(c.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone())
            self._change(c,team,task_id,actor,expected_version,updated['version'],dict(task),updated,'leader_activation',self.source_ids(c,task_id,team),command_event_key=event_key)
            return updated

    def record_progress(self,team,task_id,actor,confirmation_event_id):
        with self.connection(write=True) as c:
            return self._record_progress_in_transaction(c,team,task_id,actor,confirmation_event_id)

    def _record_progress_in_transaction(self,c,team,task_id,actor,confirmation_event_id,*,strict=False):
        """Body of record_progress; the caller owns the transaction. ``strict`` (task_ops service only) additionally requires
        an active task and a still-valid confirmed pending draft (state, expiry, digest and version of the confirmed event)."""
        from .membership import require_member
        require_member(c,team,actor)
        existing=c.execute('SELECT * FROM progress_updates WHERE confirmation_event_id=? AND team_id=?',(confirmation_event_id,team)).fetchone()
        if existing:
            if existing['owner_id']!=str(actor): raise StorageError('ROLE_REQUIRED')
            return dict(existing)
        task=c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',(task_id,team)).fetchone()
        if not task or task['owner_user_id']!=str(actor): raise StorageError('ROLE_REQUIRED')
        if task['status'] in ('completed','cancelled'): raise StorageError('INVALID_ARGUMENT')
        event=c.execute('''SELECT ce.*,pa.immutable_payload,pa.base_version,pa.task_id,pa.command_evidence_id,pa.state AS pending_state,
            pa.expires_at AS pending_expires,pa.payload_digest AS pending_digest,pa.version AS pending_row_version FROM confirmation_events ce
            JOIN pending_actions pa ON pa.id=ce.pending_action_id AND pa.team_id=ce.team_id
            WHERE ce.id=? AND ce.team_id=? AND ce.action_kind='progress_share' ''',(confirmation_event_id,team)).fetchone()
        if not event or event['confirmer_user_id']!=str(actor) or event['task_id']!=task_id or not event['immutable_payload']:
            raise StorageError('CONFIRMATION_REQUIRED')
        if strict and (task['activation_state']!='active' or event['pending_state']!='confirmed' or event['pending_expires']<=self.now()
                       or event['payload_digest']!=event['pending_digest'] or event['pending_version']!=event['pending_row_version']):
            raise StorageError('CONFIRMATION_REQUIRED')
        if event['base_version']!=task['version']: raise StorageError('VERSION_CONFLICT')
        # P49 (every path that records progress): a draft the leader transfer retired, or a fresh-policy draft of another
        # leadership epoch, can never be applied - not even after A->B->A. Legacy audiences are enforced on READ.
        from .authority import guard_progress_apply
        guard_progress_apply(c,team,c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?',(event['pending_action_id'],team)).fetchone())
        payload=json.loads(event['immutable_payload'])['data']
        status=payload.get('status',task['status'])
        if status not in ('in_progress','blocked','completed'): raise StorageError('INVALID_ARGUMENT')
        rid=identity(team,'progress',confirmation_event_id)
        sources=self.source_ids(c,event['pending_action_id'],team)
        self.resource(c,rid,team,'progress_update',visibility='owner_and_leader',owner=actor,sources=sources)
        inquiry=c.execute("SELECT id FROM inquiries WHERE task_id=? AND state<>'closed' ORDER BY id LIMIT 1",(task_id,)).fetchone()
        self.insert(c,'progress_updates',id=rid,team_id=team,task_id=task_id,owner_id=str(actor),task_version=task['version'],status=status,shared_text=payload.get('shared_text',''),blockers=payload.get('blockers'),estimated_completion_at=utc(payload['estimated_completion_at']) if payload.get('estimated_completion_at') else None,confirmation_event_id=confirmation_event_id,confirmed_at=event['confirmed_at'],inquiry_id=inquiry[0] if inquiry else None,command_evidence_id=event['command_evidence_id'])
        c.execute('UPDATE tasks SET status=?,completed_at=?,version=version+1 WHERE id=? AND version=?',(status,self.now() if status=='completed' else task['completed_at'],task_id,task['version']))
        new=dict(c.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone())
        self._change(c,team,task_id,actor,task['version'],new['version'],dict(task),new,'confirmed_progress',sources,confirmation_event_id=confirmation_event_id,command_evidence_id=event['command_evidence_id'])
        if inquiry:
            c.execute("UPDATE inquiries SET state='closed',reply_received_at=COALESCE(reply_received_at,?),version=version+1 WHERE id=?",(self.now(),inquiry[0]))
        if status=='completed':
            c.execute("UPDATE scheduled_jobs SET state='cancelled' WHERE task_id=? AND state IN ('queued','retry_pending')",(task_id,))
        return dict(c.execute('SELECT * FROM progress_updates WHERE id=?',(rid,)).fetchone())

    def note_progress_reply(self,team,inquiry_id,owner,event_key):
        with self.connection(write=True) as c:
            from .membership import require_member
            require_member(c,team,owner)
            row=c.execute('SELECT i.*,t.owner_user_id FROM inquiries i JOIN tasks t ON t.id=i.task_id AND t.team_id=i.team_id WHERE i.id=? AND i.team_id=?',(inquiry_id,team)).fetchone()
            if not row or row['owner_id']!=str(owner) or row['owner_user_id']!=str(owner): raise StorageError('ROLE_REQUIRED')
            if not row['sent_at']: raise StorageError('INVALID_ARGUMENT')
            c.execute("UPDATE inquiries SET state='reply_received',reply_received_at=COALESCE(reply_received_at,?),reply_event_key=COALESCE(reply_event_key,?),version=version+1 WHERE id=? AND state='awaiting_reply'",(self.now(),event_key,inquiry_id))

    def mirror_text_meeting(self,c,record):
        try:
            started=utc(record['started_at']);ended=utc(record['ended_at']) if record.get('ended_at') else None
        except (ValueError,TypeError) as exc: raise StorageError('INVALID_ARGUMENT','Meeting timestamps require UTC offsets') from exc
        if ended and ended<started: raise StorageError('INVALID_ARGUMENT','Meeting end precedes start')
        summary=record['summary']
        if isinstance(summary,str):
            try: summary=json.loads(summary)
            except json.JSONDecodeError: pass
        team,source=self.scope(c,record['guild_id'],record['channel_id'])
        rid=identity(team,'legacy-text-meeting',record['meeting_id'])
        existing=c.execute('SELECT version,started_at,ended_at,start_message_id,end_message_id FROM meetings WHERE id=?',(rid,)).fetchone()
        current=c.execute("SELECT id,content_digest,model_id,prompt_version,invalidated_at FROM artifacts WHERE meeting_id=? AND purpose='summary' AND superseded_at IS NULL",(rid,)).fetchone()
        bounds=(started,ended,str(record['start_message_id']),str(record['end_message_id']) if record.get('end_message_id') else None)
        if existing and tuple(existing)[1:]==bounds and current and not current[4] and current[1]==digest(summary) and current[2]==record.get('model') and current[3]==record.get('prompt_version'):
            return rid
        version=existing[0]+1 if existing else 1
        if existing:
            c.execute("UPDATE meetings SET started_at=?,ended_at=?,start_message_id=?,end_message_id=?,version=version+1 WHERE id=?",(started,ended,str(record['start_message_id']),str(record['end_message_id']) if record.get('end_message_id') else None,rid))
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE artifact_id IN (SELECT id FROM artifacts WHERE meeting_id=?) AND state<>'sent'",(rid,))
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),superseded_at=? WHERE meeting_id=? AND purpose='summary' AND superseded_at IS NULL",(self.now(),self.now(),rid))
        else:
            self.resource(c,rid,team,'meeting',sources=[source])
            self.insert(c,'meetings',id=rid,team_id=team,source_id=source,started_by=str(record['started_by']),started_at=started,ended_at=ended,start_message_id=str(record['start_message_id']),end_message_id=str(record['end_message_id']) if record.get('end_message_id') else None,state='summarized',version=1)
        aid=identity(rid,'summary',version)
        self.resource(c,aid,team,'artifact',sources=[source])
        self.insert(c,'artifacts',id=aid,team_id=team,purpose='summary',meeting_id=rid,content=summary if isinstance(summary,str) else canonical(summary),destination_kind='channel',destination_id=str(record['channel_id']),content_digest=digest(summary),model_id=record.get('model'),prompt_version=record.get('prompt_version'))
        return rid

    def redact_deleted_source(self,c,guild_id,channel_id=None):
        params=[str(guild_id)]
        where='t.guild_id=?'
        if channel_id is not None: where+=' AND s.channel_id=?';params.append(str(channel_id))
        sources=[r[0] for r in c.execute('SELECT s.id FROM sources s JOIN teams t ON t.id=s.team_id WHERE '+where,params)]
        for source in sources:
            c.execute("UPDATE sources SET availability='deleted',history_version=history_version+1 WHERE id=?",(source,))
            resources='SELECT resource_id FROM resource_sources WHERE source_id=?'
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND artifact_id IN ("+resources+')',(source,))
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'source_deleted') WHERE id IN ("+resources+')',(self.now(),source))
            c.execute('UPDATE conversation_messages SET deleted_at=COALESCE(deleted_at,?) WHERE resource_id IN ('+resources+')',(self.now(),source))
