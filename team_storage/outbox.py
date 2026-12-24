"""Durable until-ack attempts. External I/O is always performed outside these transactions."""
from datetime import datetime, timezone
import json
import uuid
import math
from .common import StorageError, utc, identity, digest
from .settings import next_allowed
from .membership import delivery_member_left
from .workflow_delivery import delivery_authority

CLAIM_CANDIDATES = 20

class OutboxMixin:
    def _eligible(self,c,row,*,write=False):
        if delivery_member_left(c,row):
            if write:
                c.execute("UPDATE deliveries SET processing_state='paused',hold_reason='access_denied' WHERE id=? AND processing_state<>'stopped'", (row['id'],))
            return False
        try:
            delivery_authority(self,c,row)
        except (StorageError,ValueError,TypeError,KeyError,IndexError,AttributeError):
            if write:
                c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
            return False
        if not row['job_id']: return True
        job=c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?',(row['job_id'],row['team_id'])).fetchone()
        from .daily_summary_jobs import eligible, is_window_job
        if job and is_window_job(c,job):
            # P31: the job of a planner WINDOW (a daily job without one keeps every rule below). The proof (delivery_authority above: window,
            # manifest, evidence) is the authority. The job must be live and the window must still own this delivery; the settings version of an
            # earlier interval is not compared and delivery_windows are not consulted
            if not eligible(c,row,job):
                if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
                return False
            return True
        if job and job['kind']=='followup':
            # P24 / TOOL09: a proof-verified follow-up. The proof (delivery_authority above: launch, inquiry still awaiting_reply, owner, task
            # and version, sources, CONFIRMED current settings, due time, expiry, text) is the authority; the job only has to be live.
            # delivery_windows and the job's own settings version are deliberately not consulted (the proof re-derives everything).
            if job['state'] not in ('queued','running','retry_pending'):
                if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
                return False
            return True
        settings=c.execute('SELECT * FROM team_settings WHERE team_id=? AND effective_at<=? ORDER BY version DESC LIMIT 1',(row['team_id'],self.now())).fetchone()
        stale=not job or job['state'] not in ('queued','running','retry_pending') or not settings or settings['version']!=job['settings_version']
        if job and c.execute('SELECT 1 FROM leader_events WHERE job_id=? AND team_id=?',(job['id'],row['team_id'])).fetchone():
            # P25: a proof-verified leader event report. The proof (delivery_authority above: leader/epoch, settings version, task,
            # evidence, threshold/receipt and expiry, all re-derived) is the authority; the job must still be live and bound to the
            # CURRENT whole settings version. delivery_windows (and the task version: an overdue report must survive later progress)
            # are deliberately not consulted for these reports; every other job keeps the rules below.
            if stale:
                if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
                return False
            return True
        if job and job['task_id']:
            task=c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',(job['task_id'],row['team_id'])).fetchone()
            stale=stale or not task or task['version']!=job['task_version'] or task['activation_state']!='active'
            if task and job['kind'] in ('reminder','progress_inquiry','followup') and task['status'] in ('completed','cancelled'):
                stale=True
        if stale:
            if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
            return False
        if job['scheduled_at']>self.now():
            if write: c.execute('UPDATE deliveries SET available_at=? WHERE id=?',(job['scheduled_at'],row['id']))
            return False
        if job['offsets_json'] is not None:
            # P23: ONLY a P22 planner reminder/inquiry ignores delivery_windows, and only with its own task_notice (backend binding record, verified by the claim)
            if job['kind']!='reminder' or c.execute('SELECT purpose FROM artifacts WHERE id=? AND team_id=?',(row['artifact_id'],row['team_id'])).fetchone()['purpose']!='task_notice':
                if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(row['id'],))
                return False
            return True
        instant=datetime.fromisoformat(self.now().replace('Z','+00:00'))
        try:
            allowed=next_allowed(instant,settings['timezone'],json.loads(settings['delivery_windows']))
        except (ValueError,KeyError,TypeError):
            if write: c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale',last_error='INVALID_ARGUMENT' WHERE id=?",(row['id'],))
            return False
        if allowed>instant:
            if write: c.execute('UPDATE deliveries SET available_at=? WHERE id=?',(utc(allowed),row['id']))
            return False
        return True

    def claim_delivery(self,delivery_id=None,*,lease_seconds=120):
        with self.connection(write=True) as c:
            now=self.now()
            params=[now,now]
            condition=''
            if delivery_id:
                condition=' AND d.id=?';params.append(delivery_id)
            candidates=c.execute('''SELECT d.*,a.expires_at,a.redacted_at,a.deleted_at,a.invalidated_at FROM deliveries d
                JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
                WHERE d.state<>'sent' AND d.processing_state='active' AND d.available_at<=?
                AND (d.lease_until IS NULL OR d.lease_until<=?)'''+condition+' ORDER BY d.available_at,d.id LIMIT ?',[*params,CLAIM_CANDIDATES]).fetchall()
            # Bounded scan: a head row that is not eligible is paused/stopped/rescheduled by _eligible, so it cannot starve the rest.
            row=None
            for candidate in candidates:
                if not self._eligible(c,candidate,write=True): continue
                if candidate['redacted_at'] or candidate['deleted_at'] or candidate['invalidated_at'] or (candidate['expires_at'] and candidate['expires_at']<=now):
                    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=?",(candidate['id'],))
                    continue
                row=candidate
                break
            if row is None:
                return None
            # A dead worker may have sent the message; keep it UNKNOWN, but retry per explicit user choice.
            interrupted=c.execute("UPDATE delivery_attempts SET outcome='delivery_unknown',finished_at=? WHERE delivery_id=? AND outcome='started'",(now,row['id'])).rowcount
            if interrupted:
                c.execute("UPDATE deliveries SET state='delivery_unknown' WHERE id=?",(row['id'],))
            token=uuid.uuid4().hex
            c.execute('UPDATE deliveries SET lease_token=?,lease_until=? WHERE id=?',(token,self.later(lease_seconds),row['id']))
            number=c.execute('SELECT COALESCE(MAX(attempt_no),0)+1 FROM delivery_attempts WHERE delivery_id=?',(row['id'],)).fetchone()[0]
            a=c.execute('SELECT * FROM artifacts WHERE id=?',(row['artifact_id'],)).fetchone()
            sources=[dict(r) for r in c.execute('''SELECT s.* FROM resource_sources rs JOIN sources s ON s.id=rs.source_id AND s.team_id=rs.team_id WHERE rs.resource_id=? AND rs.team_id=?''',(row['artifact_id'],row['team_id']))]
            # Content is withheld until the trusted adapter has checked this metadata against Discord.
            r=c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=?',(row['artifact_id'],)).fetchone()
            team=c.execute('SELECT guild_id,leader_user_id FROM teams WHERE id=?',(row['team_id'],)).fetchone()
            return {'delivery_authority':delivery_authority(self,c,row),'id':row['id'],'team_id':row['team_id'],'lease_token':token,'attempt_no':number,'provider_nonce':row['provider_nonce'],'requester_user_id':row['requester_user_id'],'transport_kind':row['transport_kind'],'target_message_id':row['target_message_id'],'reply_to_message_id':row['reply_to_message_id'],'destination_kind':a['destination_kind'],'destination_id':a['destination_id'],'sources':sources,'guild_id':team['guild_id'],'leader_user_id':team['leader_user_id'],'visibility':r['visibility'],'private_owner_user_id':r['private_owner_user_id']}

    def delivery_content(self,delivery_id,token):
        with self.connection() as c:
            delivery=c.execute('SELECT * FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
            if not delivery or not self._eligible(c,delivery): raise StorageError('STALE_JOB')
            row=c.execute('''SELECT a.content,a.expires_at,a.redacted_at,a.deleted_at,a.invalidated_at FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
                WHERE d.id=? AND d.lease_token=? AND d.lease_until>? AND d.processing_state='active' AND d.state<>'sent' ''',(delivery_id,token,self.now())).fetchone()
            if row is None or row['redacted_at'] or row['deleted_at'] or row['invalidated_at'] or (row['expires_at'] and row['expires_at']<=self.now()):
                raise StorageError('STALE_JOB')
            return row['content']

    def delivery_question(self,delivery_id,token):
        self.delivery_content(delivery_id,token)
        with self.connection() as c:
            row=c.execute('''SELECT question.user_content FROM conversation_messages answer
                JOIN conversation_messages question ON question.id=answer.in_reply_to_id
                WHERE answer.delivery_id=? AND question.redacted_at IS NULL AND question.deleted_at IS NULL''',(delivery_id,)).fetchone()
            return row[0] if row else None

    def start_delivery_attempt(self,delivery_id,token):
        """Commit immediately before external I/O, after live authorization has succeeded."""
        with self.connection(write=True) as c:
            d=c.execute("SELECT * FROM deliveries WHERE id=? AND lease_token=? AND lease_until>? AND processing_state='active' AND state<>'sent'",(delivery_id,token,self.now())).fetchone()
            if not d or not self._eligible(c,d): raise StorageError('STALE_JOB')
            artifact=c.execute('SELECT expires_at,redacted_at,deleted_at,invalidated_at FROM artifacts WHERE id=?',(d['artifact_id'],)).fetchone()
            if artifact['redacted_at'] or artifact['deleted_at'] or artifact['invalidated_at'] or (artifact['expires_at'] and artifact['expires_at']<=self.now()): raise StorageError('STALE_JOB')
            existing=c.execute('SELECT id FROM delivery_attempts WHERE delivery_id=? AND worker_token=?',(delivery_id,token)).fetchone()
            if existing: return existing[0]
            number=c.execute('SELECT COALESCE(MAX(attempt_no),0)+1 FROM delivery_attempts WHERE delivery_id=?',(delivery_id,)).fetchone()[0]
            aid=str(uuid.uuid4())
            self.insert(c,'delivery_attempts',id=aid,team_id=d['team_id'],delivery_id=delivery_id,attempt_no=number,worker_token=token,started_at=self.now(),outcome='started')
            if d['job_id']: c.execute("UPDATE scheduled_jobs SET state='running' WHERE id=? AND state IN ('queued','retry_pending')",(d['job_id'],))
            return aid

    def hold_delivery(self,delivery_id,token,reason,*,retry_after=30):
        if reason not in ('permission_unverified','access_denied','stale','cancelled','awaiting_leader_decision'):
            raise StorageError('INVALID_ARGUMENT')
        with self.connection(write=True) as c:
            changed=c.execute("""UPDATE deliveries SET
                hold_reason=CASE WHEN processing_state='active' THEN ? ELSE hold_reason END,
                processing_state=CASE WHEN processing_state='active' THEN 'paused' ELSE processing_state END,
                available_at=?,lease_token=NULL,lease_until=NULL
                WHERE id=? AND lease_token=? AND lease_until>?""",(reason,self.later(retry_after),delivery_id,token,self.now())).rowcount
            if not changed: raise StorageError('STALE_JOB')
        return {'state':'held'}

    def finish_delivery(self,delivery_id,token,*,message_id=None,error_code=None,retry_after=30,hold=None):
        """A failed/unknown attempt never creates a new logical delivery or nonce."""
        if hold:
            return self.hold_delivery(delivery_id,token,hold,retry_after=retry_after)
        if not isinstance(retry_after,(int,float)) or not math.isfinite(retry_after) or not 1<=retry_after<=31536000:
            retry_after=30
        with self.connection(write=True) as c:
            attempt=c.execute('SELECT * FROM delivery_attempts WHERE delivery_id=? AND worker_token=?',(delivery_id,token)).fetchone()
            d=c.execute('SELECT * FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
            if not d or not attempt:
                raise StorageError('STALE_JOB')
            now=self.now()
            if message_id:
                if not str(message_id).isdecimal():
                    raise StorageError('INVALID_ARGUMENT')
                c.execute("UPDATE deliveries SET state='sent',provider_message_id=COALESCE(provider_message_id,?),sent_at=COALESCE(sent_at,?),lease_token=NULL,lease_until=NULL,processing_state='stopped',hold_reason=NULL WHERE id=?",(str(message_id),now,delivery_id))
                outcome='sent'
                if d['inquiry_id']:
                    # P21: only a DM task_notice this bot really sent to the inquiry's owner starts no_response, once, never reset
                    from .inquiries import note_inquiry_sent
                    note_inquiry_sent(c,d,now)
                    # P24: the real receipt of a follow-up is the only thing that counts it (once; ``sent_at`` above stays the first ACK)
                    from .followups import note_followup_acked
                    note_followup_acked(c,d,now)
                if d['job_id']:
                    c.execute("UPDATE scheduled_jobs SET state='completed' WHERE id=? AND state IN ('queued','running','retry_pending') AND NOT EXISTS(SELECT 1 FROM deliveries WHERE job_id=? AND state<>'sent')",(d['job_id'],d['job_id']))
                    from .daily_summary_jobs import mark_published      # P31: the ACK ends a daily window (published, never regenerated)
                    mark_published(c,delivery_id,d['team_id'])
                has_deletions=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_messages'").fetchone()
                guild=c.execute('SELECT guild_id FROM teams WHERE id=?',(d['team_id'],)).fetchone()[0]
                if has_deletions and c.execute('SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?',(int(guild),int(message_id))).fetchone():
                    already_invalid=c.execute('SELECT invalidated_at FROM artifacts WHERE id=?',(d['artifact_id'],)).fetchone()[0]
                    source=c.execute('SELECT s.channel_id FROM sources s JOIN resource_sources rs ON rs.source_id=s.id WHERE rs.resource_id=?',(d['artifact_id'],)).fetchone()
                    self.redact_deleted_message(c,guild,message_id,channel_id=source[0] if source and not already_invalid else None)
            else:
                if d['state']=='sent':
                    c.execute("UPDATE delivery_attempts SET outcome=?,error_code=?,finished_at=? WHERE delivery_id=? AND worker_token=? AND outcome='started'",('delivery_unknown' if error_code in ('DELIVERY_UNKNOWN','WORKER_LOST') else 'delivery_failed',error_code,now,delivery_id,token))
                    return {'state':'sent'}
                if d['lease_token']!=token or not d['lease_until'] or d['lease_until']<=now: raise StorageError('STALE_JOB')
                outcome='delivery_unknown' if error_code in ('DELIVERY_UNKNOWN','WORKER_LOST') else 'delivery_failed'
                c.execute('''UPDATE deliveries SET state=?,last_error=?,available_at=?,lease_token=NULL,lease_until=NULL,
                    processing_state=?,hold_reason=? WHERE id=?''',(outcome,error_code or 'UPSTREAM_UNAVAILABLE',self.later(retry_after),d['processing_state'],d['hold_reason'],delivery_id))
                if d['job_id']: c.execute("UPDATE scheduled_jobs SET state='retry_pending' WHERE id=? AND state='running'",(d['job_id'],))
            c.execute("UPDATE delivery_attempts SET outcome=?,error_code=?,provider_message_id=?,finished_at=? WHERE delivery_id=? AND worker_token=?",(outcome,error_code,str(message_id) if message_id else None,now,delivery_id,token))
            self._question_ask_hook(c,delivery_id,message_id,error_code)
            self._task_change_hook(c,delivery_id,message_id,error_code)
            return {'state':outcome}

    def _task_change_hook(self,c,delivery_id,message_id,error_code):
        """P63: the meeting post ACKed -> queue the P53 previews of the changes it staged. Own SAVEPOINT, every failure swallowed: it can never
        roll back the receipt just written, the valid summary or a P62 ask."""
        if not message_id:return
        try:
            c.execute('SAVEPOINT task_change_hook')
        except Exception:
            return
        try:
            from . import task_change
            task_change.on_delivery_finished(self,c,delivery_id,message_id,error_code)
        except Exception:
            try:c.execute('ROLLBACK TO SAVEPOINT task_change_hook')
            except Exception:pass
        try:c.execute('RELEASE SAVEPOINT task_change_hook')
        except Exception:pass

    def _question_ask_hook(self,c,delivery_id,message_id,error_code):
        """P62: follow-up of a recorded attempt (the summary post ACKed -> start the asks; a definite rejection of a speaker prompt).
        It runs in its own SAVEPOINT and swallows every failure: a broken or stale ask can NEVER roll back the delivery receipt just
        written or the valid summary it belongs to."""
        try:
            c.execute('SAVEPOINT question_ask_hook')
        except Exception:
            return
        try:
            from . import question_asks
            question_asks.on_delivery_finished(self,c,delivery_id,message_id,error_code)
        except Exception:
            try:c.execute('ROLLBACK TO SAVEPOINT question_ask_hook')
            except Exception:pass
        try:c.execute('RELEASE SAVEPOINT question_ask_hook')
        except Exception:pass

    def resume_permission_holds(self):
        """Unknown permission checks may retry verification. Known denial needs a leader decision."""
        with self.connection(write=True) as c:
            c.execute("UPDATE deliveries SET processing_state='active',hold_reason=NULL WHERE processing_state='paused' AND hold_reason='permission_unverified' AND available_at<=?",(self.now(),))

    def delivery_status(self,delivery_id):
        """Return the last transport outcome plus a read-only dispatch snapshot.

        A lease belongs to a worker, not a successful/failed send. Do not turn a
        failed claim into a failed delivery while another worker owns that lease.
        Lease tokens and message content remain private to the claiming worker.
        """
        with self.connection() as c:
            row=c.execute('''SELECT d.id,d.state,d.provider_message_id,d.sent_at,d.processing_state,d.last_error,
                d.available_at,d.lease_token,d.lease_until,a.expires_at,a.redacted_at,a.deleted_at,a.invalidated_at
                FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
                WHERE d.id=?''',(delivery_id,)).fetchone()
            if row is None:return None
            now=self.now()
            if row['state']=='sent':dispatch='sent'
            elif (row['processing_state']=='stopped' or row['redacted_at'] or row['deleted_at'] or row['invalidated_at']
                  or (row['expires_at'] and row['expires_at']<=now)):dispatch='stopped'
            elif row['processing_state']=='paused':dispatch='held'
            elif row['lease_token'] and row['lease_until'] and row['lease_until']>now:dispatch='in_progress'
            elif row['state'] in ('delivery_failed','delivery_unknown') and row['available_at']>now:dispatch='retry_pending'
            else:dispatch=row['state']
            return {key:row[key] for key in ('id','state','provider_message_id','sent_at','processing_state','last_error','available_at')} | {'dispatch_state':dispatch}

    # P25: the old ``queue_contact_failures`` (any failed OR unknown delivery, aged from created_at, no proof) is retired. A contact_failed
    # report is now detected, sealed and verified by ``leader_events`` (only a sustained DEFINITE Discord rejection of a task notice).
