"""Storage primitives; permission decisions come from trusted Discord adapters, never models."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import hashlib
import json
import sqlite3
import uuid

from .migrations import migrate
from .settings import validate_schedule

from .common import utc, canonical, digest, identity, StorageError

from .conversations import ConversationMixin
from .outbox import OutboxMixin
from .tasks import TaskMixin
from .membership import require_member
from .workflow_delivery import WorkflowDeliveryMixin
from .private_chat import PrivateChatMixin

class TeamStore(ConversationMixin, OutboxMixin, TaskMixin, WorkflowDeliveryMixin, PrivateChatMixin):
    def __init__(self, path, *, clock=utc, initialize=True):
        self.path = Path(path)
        self.clock = clock
        if initialize:
            migrate(self.path)

    @contextmanager
    def connection(self, *, write=False):
        target = self.path if write else self.path.resolve().as_uri() + '?mode=ro'
        c = sqlite3.connect(target, uri=not write, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('PRAGMA secure_delete=ON')
        c.execute('PRAGMA busy_timeout=30000')
        try:
            c.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            guard=getattr(self,'_write_guard',None) if write else None
            if guard is not None:guard(c)
            yield c
            if guard is not None:guard(c)
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def now(self):
        return utc(self.clock())

    def later(self, seconds):
        return utc(datetime.fromisoformat(self.now().replace('Z', '+00:00')) + timedelta(seconds=seconds))

    @staticmethod
    def insert(c, table, **values):
        # table/column names are internal constants, not accepted from model input.
        c.execute(f'INSERT INTO {table} ({",".join(values)}) VALUES ({",".join("?" for _ in values)})', tuple(values.values()))

    def scope(self, c, guild_id, channel_id, *, kind='text_channel', parent_channel_id=None):
        guild_id, channel_id = str(guild_id), str(channel_id)
        if not guild_id.isdecimal() or not channel_id.isdecimal():
            raise StorageError('INVALID_ARGUMENT')
        team = identity('guild', guild_id)
        source = identity(team, 'channel', channel_id)
        c.execute('INSERT OR IGNORE INTO teams(id,guild_id,state,version,created_at) VALUES (?,?,?,1,?)', (team,guild_id,'unconfigured',self.now()))
        c.execute('INSERT OR IGNORE INTO sources(id,team_id,channel_id,parent_channel_id,kind,availability,created_at) VALUES (?,?,?,?,?,?,?)',
                  (source,team,channel_id,str(parent_channel_id) if parent_channel_id else None,kind,'present',self.now()))
        return team, source

    def resource(self, c, rid, team, kind, *, visibility='source_readers', owner=None, sources=(),provenance=None):
        from .evidence import validate_snapshot
        refs=validate_snapshot(c,team,provenance) if provenance is not None else ()
        if provenance is not None and provenance.private_owner_ids and (
                visibility!='owner_only' or set(provenance.private_owner_ids)!={str(owner)}):
            raise StorageError('INVALID_EVIDENCE')
        sources=set(sources)|(set(provenance.source_ids) if provenance is not None else set())
        self.insert(c,'resources',id=rid,team_id=team,kind=kind,visibility=visibility,private_owner_user_id=str(owner) if owner else None,created_at=self.now())
        for source in sorted(set(sources)):
            self.insert(c,'resource_sources',resource_id=rid,team_id=team,source_id=source)
        for source,eid in refs:
            self.insert(c,'resource_evidence',resource_id=rid,team_id=team,source_id=source,source_ref_id=eid)

    @staticmethod
    def source_ids(c, resource_id, team):
        return [r[0] for r in c.execute('SELECT source_id FROM resource_sources WHERE resource_id=? AND team_id=? ORDER BY source_id',(resource_id,team))]

    def configure_team(self, guild_id, leader_user_id):
        """Legacy trusted seeding API without Discord auth, audit or event replay guarantees.

        Not the P02 production entry point. Discord setup must use the authenticated
        adapter and administration.configure_from_event to preserve its transaction.
        Seeding also bypasses identity-answer invalidation; never use it for live changes.
        """
        if not str(guild_id).isdecimal() or not str(leader_user_id).isdecimal(): raise StorageError('INVALID_ARGUMENT')
        team=identity('guild',str(guild_id)); now=self.now()
        with self.connection(write=True) as c:
            previous=c.execute('SELECT leader_user_id FROM teams WHERE id=?',(team,)).fetchone()
            c.execute('INSERT INTO teams(id,guild_id,leader_user_id,state,version,created_at) VALUES (?,?,?,\'active\',1,?) ON CONFLICT(id) DO UPDATE SET leader_user_id=excluded.leader_user_id,state=\'active\',version=teams.version+1', (team,str(guild_id),str(leader_user_id),now))
            c.execute('INSERT INTO team_members(team_id,user_id,membership_state,joined_at) VALUES (?,?,\'active\',?) ON CONFLICT(team_id,user_id) DO UPDATE SET membership_state=\'active\',left_at=NULL',(team,str(leader_user_id),now))
            if previous and previous[0]!=str(leader_user_id):
                c.execute("""UPDATE deliveries SET processing_state='stopped',hold_reason='stale'
                    WHERE state<>'sent' AND artifact_id IN (SELECT a.id FROM artifacts a JOIN resources r ON r.id=a.id
                    WHERE a.team_id=? AND r.visibility='owner_and_leader' AND a.destination_kind='dm' AND a.destination_id=?)""",(team,previous[0]))
        return team

    @staticmethod
    def leader(c, team, actor):
        require_member(c,team,actor)
        row=c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'",(team,)).fetchone()
        if row is None or row[0]!=str(actor):
            raise StorageError('ROLE_REQUIRED')

    def draft_action(self, team, actor, kind, payload, *, sources=(), destinations=(), task_id=None, base_version=0, evidence=None, ttl_seconds=3600,provenance=None,private_evidence_ref=None,missing_fields=()):
        with self.connection(write=True) as c:
            return self._draft_action_in_transaction(c,team,actor,kind,payload,sources=sources,destinations=destinations,task_id=task_id,base_version=base_version,evidence=evidence,ttl_seconds=ttl_seconds,provenance=provenance,private_evidence_ref=private_evidence_ref,missing_fields=missing_fields)

    def _draft_action_in_transaction(self, c, team, actor, kind, payload, *, sources=(), destinations=(), task_id=None, base_version=0, evidence=None, ttl_seconds=3600,provenance=None,private_evidence_ref=None,missing_fields=(),rid=None,validation_issues=()):
        if kind not in ('team_settings','progress_share','announcement'):
            raise StorageError('INVALID_ARGUMENT')
        if isinstance(missing_fields,str) or any(not isinstance(name,str) or not name.isascii() or not name.isidentifier() for name in missing_fields):raise StorageError('INVALID_ARGUMENT')
        if evidence is not None and private_evidence_ref is not None:raise StorageError('INVALID_ARGUMENT')
        all_sources=set(sources)|(set(provenance.source_ids) if provenance is not None else set())
        require_member(c,team,actor)
        if kind=='progress_share':
            task=c.execute('SELECT owner_user_id,version FROM tasks WHERE id=? AND team_id=?',(task_id,team)).fetchone()
            if not task or task[0]!=str(actor):
                raise StorageError('ROLE_REQUIRED')
            if task[1]!=base_version:
                raise StorageError('VERSION_CONFLICT')
            all_sources.update(self.source_ids(c,task_id,team))
        else:
            self.leader(c,team,actor)
        fixed={'data':payload,'sources':sorted(all_sources),'destinations':sorted([list(d) for d in destinations]),'task_id':task_id,'base_version':base_version}
        if all_sources:
            versions=[]
            for source in sorted(all_sources):
                row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,team)).fetchone()
                if not row:raise StorageError('INVALID_EVIDENCE')
                versions.append([source,row[0]])
            fixed['source_versions']=versions
        if missing_fields:fixed['missing_fields']=sorted(set(missing_fields))
        if validation_issues:fixed['validation_issues']=list(validation_issues)
        rid=rid or str(uuid.uuid4())
        self.resource(c,rid,team,'pending_action',visibility='owner_only',owner=actor,sources=all_sources,provenance=provenance)
        evidence_id=None
        if evidence:
            evidence_id=self._private_evidence(c,team,actor,**evidence)
        if private_evidence_ref is not None:
            from .evidence import validate_private_ref
            evidence_id=validate_private_ref(c,team,actor,private_evidence_ref,self.now(),purpose=kind,resource_id=rid)
        self.insert(c,'pending_actions',id=rid,team_id=team,kind=kind,task_id=task_id,immutable_payload=canonical(fixed),payload_digest=digest(fixed),required_confirmer=str(actor),base_version=base_version,state='needs_clarification' if missing_fields else 'awaiting_confirmation',expires_at=self.later(ttl_seconds),version=1,command_evidence_id=evidence_id)
        for destination_kind,destination_id in destinations:
            self.insert(c,'pending_action_destinations',pending_action_id=rid,team_id=team,kind=destination_kind,destination_id=str(destination_id))
        return {'id':rid,'version':1,'payload_digest':digest(fixed)}

    def _private_evidence(self,c,team,owner,event_key,excerpt,kind='dm',ttl_seconds=86400,keyed=False):
        if not isinstance(excerpt,str) or not excerpt.strip() or len(excerpt)>2000 or ttl_seconds<=0:
            raise StorageError('INVALID_ARGUMENT','Evidence must be a bounded necessary excerpt')
        eid=identity(team,'private-evidence',event_key)
        existing=c.execute('SELECT id,content_digest,owner_id FROM command_evidence WHERE id=?',(eid,)).fetchone()
        from .private_chat import private_digest
        fingerprint=private_digest(self,excerpt) if keyed or (existing and existing['content_digest'].startswith('hmac-sha256:')) else digest(excerpt)
        if existing:
            if existing['content_digest']!=fingerprint or existing['owner_id']!=str(owner):
                raise StorageError('INVALID_EVIDENCE')
            return eid
        self.insert(c,'command_evidence',id=eid,team_id=team,owner_id=str(owner),event_key=event_key,kind=kind,content_digest=fingerprint,evidence_excerpt=excerpt,captured_at=self.now(),expires_at=self.later(ttl_seconds))
        return eid

    def confirm_action(self,team,pending_id,actor,event_key,expected_digest,expected_version):
        from .confirmation import confirm_in_transaction
        with self.connection(write=True) as c:
            return confirm_in_transaction(self,c,team,pending_id,actor,event_key,expected_digest,expected_version)

    @staticmethod
    def validate_settings(settings):
        required={'timezone','remind_before_minutes','max_followups','leader_report_mode','leader_report_events','daily_summary_time','delivery_windows'}
        if not required.issubset(settings):
            raise StorageError('INVALID_ARGUMENT','Missing settings fields')
        try: ZoneInfo(settings['timezone'])
        except Exception as exc: raise StorageError('INVALID_ARGUMENT','Invalid timezone') from exc
        offsets=settings['remind_before_minutes']
        if not isinstance(offsets,list) or any(type(x) is not int or x<0 for x in offsets) or offsets!=sorted(set(offsets)):
            raise StorageError('INVALID_ARGUMENT','Invalid reminder offsets')
        if type(settings['max_followups']) is not int or settings['max_followups']<0:
            raise StorageError('INVALID_ARGUMENT')
        if settings['max_followups'] and (type(settings.get('followup_interval_minutes')) is not int or settings['followup_interval_minutes']<=0):
            raise StorageError('INVALID_ARGUMENT')
        events=settings['leader_report_events']
        if not isinstance(events,list) or any(not isinstance(e,str) for e in events) or set(events)-{'blocked','overdue','no_response','progress_updated','contact_failed'}:
            raise StorageError('INVALID_ARGUMENT')
        for event,field in [('no_response','no_response_report_after_minutes'),('contact_failed','contact_failed_after_minutes')]:
            if event in events and (type(settings.get(field)) is not int or settings[field]<=0):
                raise StorageError('INVALID_ARGUMENT',f'Missing {field}')
        try: validate_schedule(settings)
        except (ValueError,KeyError,TypeError) as exc: raise StorageError('INVALID_ARGUMENT',str(exc)) from exc
        return settings
