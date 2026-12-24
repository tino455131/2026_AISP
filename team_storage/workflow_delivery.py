"""Trusted workflow producers for the existing outbox; never expose these as model tools.

The operation ledger binds the exact artifact and provenance. It grants no Discord ACL:
the transport still checks live membership, sources and the complete channel audience.
"""
import json
import uuid

from .common import StorageError, canonical, digest, identity
from .evidence import ProjectSnapshot, validate_current_ref, validate_snapshot
from .membership import require_member
from .safe_text import safe_title
from .tool_operations import _validate_scope

# time_display (-> task_resolution -> private_chat) is imported lazily below: private_chat imports THIS module at load time
_NO_ZONE = object()     # no display zone pinned: the historic text


def _pending(store, c, team, pending_id, *, confirmed=False, valid_at=None, allow_clarification=False):
    row = c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?', (pending_id, team)).fetchone()
    if (not row or row['redacted_at'] or not row['immutable_payload']
            or row['state'] not in ({'confirmed'} if confirmed else {'awaiting_confirmation','needs_clarification'} if allow_clarification else {'awaiting_confirmation'})
            or row['expires_at'] <= (valid_at or store.now())):
        raise StorageError('CONFIRMATION_REQUIRED')
    payload = json.loads(row['immutable_payload'])
    if digest(payload) != row['payload_digest']:
        raise StorageError('INVALID_EVIDENCE')
    require_member(c, team, row['required_confirmer'])
    if row['kind'] == 'progress_share':
        task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (row['task_id'], team)).fetchone()
        if not task or task['owner_user_id'] != row['required_confirmer'] or task['version'] != row['base_version']:
            raise StorageError('VERSION_CONFLICT')
    else:
        store.leader(c, team, row['required_confirmer'])
        if row['kind'] == 'team_settings':
            current = c.execute('SELECT COALESCE(MAX(version),0) FROM team_settings WHERE team_id=?', (team,)).fetchone()[0]
            if current != row['base_version']:
                raise StorageError('VERSION_CONFLICT')
    return row, payload


PROGRESS_STATUS = {'in_progress': '進行中', 'blocked': '受阻', 'completed': '已完成'}


def _task_title(c, team, payload):
    row = c.execute('SELECT title FROM tasks WHERE id=? AND team_id=?', (payload.get('task_id'), team)).fetchone()
    return row['title'] if row else None


def _eta(value, clock):
    """P51: the ETA line value. ``clock`` None = the historic raw RFC 3339 text (byte-identical for every preview issued before
    P51); a DisplayClock = '2026/12/19 17:00' in the zone pinned with that preview's authority record."""
    return value if clock is None else clock.format(value)


def render_progress_preview(row, payload, task_title, clock=None):
    """Format 4 (progress_share only): the owner-only, human-readable preview. Pure function of the immutable draft and the
    task title (and the pinned display zone), so the claim-time authority check can reproduce it byte for byte."""
    data, targets = payload['data'], payload['destinations']
    if (not isinstance(task_title, str) or not task_title.strip() or set(data) != {'status', 'shared_text', 'blockers', 'estimated_completion_at'}
            or len(targets) != 1 or targets[0][0] != 'dm'):
        raise StorageError('INVALID_EVIDENCE')
    lines = ['待確認：共享進度（只有你能確認）', '任務：' + task_title, '進度狀態：' + PROGRESS_STATUS.get(data['status'], data['status']),
             '要分享的內容：' + data['shared_text']]
    if data['blockers']:
        lines.append('阻礙：' + data['blockers'])
    if data['estimated_completion_at']:
        lines.append('預估完成：' + _eta(data['estimated_completion_at'], clock))
    lines.append('分享對象：目前組長 <@' + targets[0][1] + '>（確認後才會分享，只含上列內容）')
    # no draft id / digest in the text: the buttons carry the binding, the owner only needs the readable content and the version
    return '\n'.join(lines) + f"\n草稿版本：{row['version']}\n尚未生效；確認後才記錄並分享，不會改變任務截止時間。"


def render_progress_preview_v5(row, payload, task_title, clock=None):
    """Format 5 (P49, progress_share drafts that carry the task-owned audience policy): same readable owner-only preview, but it
    tells the owner the NEW policy - the report belongs to the task and the CURRENT leader (and a later one) may read it. Format 4
    stays byte-for-byte as it was for every preview already issued; those drafts keep their original leader-only audience."""
    data = payload['data']
    if (not isinstance(task_title, str) or not task_title.strip() or set(data) != {'status', 'shared_text', 'blockers', 'estimated_completion_at'}
            or payload['destinations'] != []):
        raise StorageError('INVALID_EVIDENCE')
    lines = ['待確認：共享進度（只有你能確認）', '任務：' + task_title, '進度狀態：' + PROGRESS_STATUS.get(data['status'], data['status']),
             '要分享的內容：' + data['shared_text']]
    if data['blockers']:
        lines.append('阻礙：' + data['blockers'])
    if data['estimated_completion_at']:
        lines.append('預估完成：' + _eta(data['estimated_completion_at'], clock))
    lines.append('誰能看到：確認後這筆進度屬於這項任務，你本人與目前組長可以查詢（組長回報自己的任務也一樣）；之後組長異動，'
                 '接任的組長也能查詢這筆已確認的進度，但仍需有該任務來源的閱讀權限。只含上列內容。')
    return '\n'.join(lines) + f"\n草稿版本：{row['version']}\n尚未生效；確認後才記錄並分享，不會改變任務截止時間。"


def progress_facts(store, c, team, payload):
    """Format 6: the verified structure a progress preview quotes next to the task title - the task's due instant and the
    Discord channel ids of its present sources (ids only, never stored strings). None = the task is gone."""
    task = c.execute('SELECT due_at FROM tasks WHERE id=? AND team_id=?', (payload.get('task_id'), team)).fetchone()
    if not task:
        return None
    channels = sorted({str(r[0]) for s in store.source_ids(c, payload['task_id'], team) for r in c.execute(
        "SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, team)) if str(r[0]).isdecimal()})
    return {'channels': channels, 'due_at': task['due_at']}


def render_progress_preview_v6(row, payload, task_title, clock, facts):
    """Format 6 (fresh-policy progress_share drafts): the ONE button-bearing preview of a new progress report. The approved
    Traditional Chinese template over verified structure only (title escaped inert, channel mention from the task's source ids, due
    in the display zone sealed with the preview). Blockers and ETA - whatever is actually shared - stay visible, in the shared
    text's own lines. Formats 4 and 5 stay byte-for-byte as they were for every preview already issued."""
    data = payload['data']
    if (not isinstance(task_title, str) or not task_title.strip() or set(data) != {'status', 'shared_text', 'blockers', 'estimated_completion_at'}
            or payload['destinations'] != [] or clock is None or not isinstance(facts, dict)
            or not isinstance(facts.get('channels'), list) or not all(isinstance(x, str) and x.isdecimal() for x in facts['channels'])):
        raise StorageError('INVALID_EVIDENCE')
    lines = ['📝 **待確認：共享進度**', '', '工作：' + safe_title(task_title, ellipsis=True)]
    if facts['channels']:
        lines.append('頻道：' + ' '.join('<#' + x + '>' for x in facts['channels']))
    if facts['due_at']:
        lines.append('期限：' + clock.format(facts['due_at']))
    lines.extend(['狀態：' + PROGRESS_STATUS.get(data['status'], data['status']), '', '**要分享的內容**', data['shared_text']])
    if data['blockers']:
        lines.append('阻礙：' + data['blockers'])
    if data['estimated_completion_at']:
        lines.append('預估完成：' + clock.format(data['estimated_completion_at']))
    lines.extend(['', f"草稿版本：{row['version']}", '', '請核對以上內容，再按「確認此版本」。'])
    return '\n'.join(lines)


def render_preview(row, payload, *, format_version=1, task_title=None, clock=None, facts=None):
    # No marker means the exact original renderer. Old text participates in
    # authority verification and must remain byte-for-byte reproducible.
    if type(format_version) is not int or format_version not in (1, 2, 3, 4, 5, 6):
        raise StorageError('INVALID_EVIDENCE')
    if format_version in (4, 5, 6):
        if row['kind'] != 'progress_share':
            raise StorageError('INVALID_EVIDENCE')
        if format_version == 6:
            return render_progress_preview_v6(row, payload, task_title, clock, facts)
        return (render_progress_preview if format_version == 4 else render_progress_preview_v5)(row, payload, task_title, clock)
    if format_version in (2, 3):
        if row['kind'] != 'team_settings':raise StorageError('INVALID_EVIDENCE')
        if format_version==3:
            from .settings_presentation_v3 import render_settings_preview_v3
            return render_settings_preview_v3(row,payload)
        from .settings_presentation import render_settings_preview
        return render_settings_preview(row, payload)
    labels = {'team_settings': '團隊設定', 'progress_share': '共享進度', 'announcement': '轉達內容'}
    body=canonical(payload['data'])
    if row['kind']=='team_settings' and isinstance(payload['data'],dict):
        names={'timezone':'時區','remind_before_minutes':'截止前提醒（分鐘）','max_followups':'最多追問次數',
               'followup_interval_minutes':'追問間隔（分鐘）','leader_report_mode':'彙報方式','leader_report_events':'彙報事件',
               'leader_report_schedule':'定期彙報','no_response_report_after_minutes':'未回覆門檻（分鐘）',
               'contact_failed_after_minutes':'無法聯繫門檻（分鐘）','daily_summary_time':'每日摘要時間','delivery_windows':'可發訊息時段'}
        if set(payload['data'])&set(names):body='\n'.join(f"{names[k]} ({k})：{canonical(v)}" for k,v in payload['data'].items() if k in names)
        issue_text={'INVALID_FIELD_TYPE':'欄位型別不正確','UNSELECTED_EVENT_THRESHOLD':'未選事件卻有門檻',
                    'SUMMARY_OUTSIDE_DELIVERY_WINDOWS':'每日摘要時間不在每日可發訊息時段','INVALID_SETTINGS':'設定值或時段格式有誤'}
        if payload.get('validation_issues'):body+='\n需修正：'+'；'.join(issue_text.get(code,'設定需確認') for code in payload['validation_issues'])
    # Only the immutable shared proposal is rendered, never command_evidence.evidence_excerpt.
    return (f"待確認：{labels[row['kind']]}\n" + body
            + '\n收件範圍：' + canonical(payload['destinations'])
            + f"\n草稿：{row['id']}\n版本：{row['version']}\n摘要：{row['payload_digest']}"
            + ('\n尚待補充：' + canonical(payload.get('missing_fields',[])) if row['state']=='needs_clarification'
               else '\n尚未生效；請使用確認流程。'))


def _binding(store, c, delivery):
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (delivery['artifact_id'], delivery['team_id'])).fetchone()
    r = c.execute('SELECT * FROM resources WHERE id=? AND team_id=?', (delivery['artifact_id'], delivery['team_id'])).fetchone()
    return {'artifact': {k: a[k] for k in ('id', 'team_id', 'purpose', 'content_digest', 'destination_kind', 'destination_id',
            'pending_action_id', 'confirmation_event_id', 'meeting_id', 'expires_at')},
            'visibility': r['visibility'], 'owner': r['private_owner_user_id'],
            'sources': store.source_ids(c, a['id'], a['team_id']), 'delivery': {k: delivery[k] for k in
            ('id', 'job_id', 'requester_user_id', 'transport_kind', 'dedupe_key')}}


def delivery_authority(store, c, delivery):
    """Re-evaluate at claim/content/begin. Return a backend-derived transport class."""
    team = delivery['team_id']
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (delivery['artifact_id'], team)).fetchone()
    if not a or a['superseded_at'] or a['content'] is None or digest(a['content']) != a['content_digest']:
        raise StorageError('STALE_JOB')
    sources = store.source_ids(c, a['id'], team)
    proof = c.execute("SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1' AND state='completed'",
                      (team, 'workflow-delivery:' + delivery['id'])).fetchone()
    if not proof:
        # a task_notice (P23 planner reminder) is NEVER trusted without its signed proof, even though it carries sources;
        # P25: neither is a leader_report (a legacy unproven one, e.g. from the retired contact-failure path, is denied)
        if not sources or a['purpose'] in ('confirmation_preview', 'announcement', 'task_notice', 'leader_report'):
            raise StorageError('INVALID_EVIDENCE')
        return 'project'
    fixed = json.loads(proof['result_json'])
    if (proof['id'] != identity(delivery['id'], 'authority') or proof['result_resource_id'] != a['id']
            or proof['request_digest'] != digest({'binding': _binding(store, c, delivery), 'authority': fixed})):
        raise StorageError('INVALID_EVIDENCE')
    kind = fixed['kind']
    if kind == 'task_reminder':
        from .task_reminders import verify
        return verify(store, c, delivery, a, fixed, sources)
    if kind == 'task_followup':
        # P24 / TOOL09: the scheduler-only follow-up DM of a still unanswered inquiry; every fact is re-derived by the module
        from .followups import verify
        return verify(store, c, delivery, a, fixed, sources)
    if kind == 'leader_handover':
        from .leader_handover import verify
        return verify(store, c, a, fixed, sources)
    if kind == 'leader_event':
        from .leader_events import verify
        return verify(store, c, delivery, a, fixed, sources)
    if kind == 'meeting_notice':
        from .meeting_summary_jobs import verify_notice
        return verify_notice(store, c, delivery, a, fixed, sources)
    if kind == 'question_ask':
        # P62: a proactive meeting-question ask (private DM or the one public reply); every fact is re-derived by the module
        from .question_asks import verify
        return verify(store, c, delivery, a, fixed, sources)
    if kind == 'task_change_preview':
        # P63: the public P53 preview of a change a meeting staged (queued only after the summary post was ACKed)
        from .task_change import verify_preview
        return verify_preview(store, c, delivery, a, fixed, sources)
    if kind == 'settings_query':
        # P40: the current leader's read-only answer about the effective team settings (epoch, version, role and text re-derived)
        from .settings_query import verify as verify_settings_query
        return verify_settings_query(store, c, delivery, a, proof, fixed, sources)
    if kind == 'private_chat':
        from .private_chat import private_delivery_authority
        return private_delivery_authority(store,c,delivery,a,proof,fixed,sources)
    if kind in ('control', 'announcement'):
        pending_id = fixed['pending_action_id']
        ce = c.execute('SELECT * FROM confirmation_events WHERE id=? AND team_id=? AND pending_action_id=?',
                       (a['confirmation_event_id'], team, pending_id)).fetchone() if kind == 'announcement' else None
        if kind == 'announcement' and not ce:
            raise StorageError('CONFIRMATION_REQUIRED')
        p, payload = _pending(store, c, team, pending_id, confirmed=kind == 'announcement', valid_at=ce['confirmed_at'] if ce else None,allow_clarification=kind=='control')
        if not set(store.source_ids(c, p['id'], team)).issubset(sources):
            raise StorageError('INVALID_EVIDENCE')
        if kind == 'control':
            versions=[[r['id'],r['history_version']] for r in c.execute('SELECT id,history_version FROM sources WHERE team_id=? AND id IN (SELECT source_id FROM resource_sources WHERE team_id=? AND resource_id=?) ORDER BY id',(team,team,a['id']))]
            if fixed.get('source_versions',[])!=versions:raise StorageError('HISTORY_CHANGED')
            version=fixed.get('preview_format',1)
            if version in (2, 3):
                if version==3 and sources:raise StorageError('INVALID_EVIDENCE')
                from .settings_presentation import clarification_fields
                expected=clarification_fields(payload) if p['state']=='needs_clarification' else []
                if fixed.get('clarification_fields')!=expected:raise StorageError('INVALID_EVIDENCE')
            if version in (4, 5, 6):
                from .authority import PROGRESS_POLICY, current_leader, leader_epoch, verified_draft_proof
                draft = verified_draft_proof(c, team, p['id'], p['required_confirmer'], p) if p['kind'] == 'progress_share' else None
                fresh = bool(draft) and draft.get('audience_policy') == PROGRESS_POLICY
                # the preview text IS the consent the owner reads: a v5/v6 text only for a fresh-policy draft of THIS epoch, a v4
                # text only for a legacy one - never a mix, never another leadership epoch
                if fresh != (version in (5, 6)) or (fresh and (draft.get('leader_epoch') != leader_epoch(c, team) or current_leader(c, team) is None)):
                    raise StorageError('INVALID_EVIDENCE')
            title = _task_title(c, team, payload) if version in (4, 5, 6) else None
            # format 6: the channel ids and due instant sealed in this record must still be exactly the task's verified ones,
            # and only a format 6 record carries them (the marker is bound to the format)
            facts = None
            if version == 6:
                live = progress_facts(store, c, team, payload)
                if (live is None or 'display_zone' not in fixed or fixed.get('channels') != live['channels']
                        or fixed.get('due_at') != live['due_at']):
                    raise StorageError('INVALID_EVIDENCE')
                facts = {'channels': fixed['channels'], 'due_at': fixed['due_at']}
            elif 'channels' in fixed or 'due_at' in fixed:
                raise StorageError('INVALID_EVIDENCE')
            # P51: a preview issued with an ETA pins its display zone in this authority record ('display_zone' present, a zone
            # name or None = labelled UTC); one issued before P51 has no such key and keeps its exact raw-ISO text
            from .time_display import DisplayClock
            clock = DisplayClock.pinned(fixed['display_zone']) if version in (4, 5, 6) and 'display_zone' in fixed else None
            if (a['destination_kind'] != 'dm' or a['destination_id'] != p['required_confirmer']
                    or a['content'] != render_preview(p, payload,format_version=version, task_title=title, clock=clock, facts=facts)):
                raise StorageError('INVALID_EVIDENCE')
        else:
            evidence = c.execute('SELECT * FROM command_evidence WHERE id=? AND team_id=?', (p['command_evidence_id'], team)).fetchone()
            if (p['kind'] != 'announcement' or not ce or ce['confirmer_user_id'] != p['required_confirmer']
                    or ce['payload_digest'] != p['payload_digest'] or ce['pending_version'] != p['version']
                    or not evidence or evidence['owner_id'] != p['required_confirmer'] or evidence['redacted_at']
                    or evidence['expires_at'] <= ce['confirmed_at'] or evidence['captured_at'] > ce['confirmed_at']
                    or [a['destination_kind'], a['destination_id']] not in payload['destinations']
                    or a['content'] != payload['data'].get('shared_text')):
                raise StorageError('INVALID_EVIDENCE')
        require_member(c, team, a['destination_id'])
        return kind if not sources else 'project'
    if kind != 'service' or not sources or a['destination_kind'] != 'channel':
        raise StorageError('INVALID_EVIDENCE')
    source = c.execute("SELECT * FROM sources WHERE id=? AND team_id=? AND availability='present'", (fixed['source_id'], team)).fetchone()
    if not source or sources != [source['id']] or source['channel_id'] != a['destination_id']:
        raise StorageError('INVALID_EVIDENCE')
    if delivery['job_id']:
        j = c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?', (delivery['job_id'], team)).fetchone()
        if not j or j['kind'] != 'daily_summary' or digest({k: j[k] for k in fixed['job_fields']}) != fixed['job_digest']:
            raise StorageError('STALE_JOB')
        if 'window' in fixed:
            # P31: a daily summary proof is bound to its window, the exact per-window manifest and the cited evidence (the proofs without a
            # ``window`` key - every other kind and any earlier daily proof - keep exactly their former checks)
            from .daily_summary_jobs import verify_window
            verify_window(store, c, delivery, a, fixed, source, j)
    elif a['meeting_id']:
        m = c.execute('SELECT * FROM meetings WHERE id=? AND team_id=?', (a['meeting_id'], team)).fetchone()
        if (not m or m['source_id'] != source['id'] or m['state'] not in ('ended', 'processing', 'summarized', 'retry_pending')
                or {k: m[k] for k in fixed['meeting_fields']} != fixed['meeting_end']):
            raise StorageError('STALE_JOB')
        # P28: the post of a durable summary job summarises the WHOLE meeting range and links messages. It seals the source's
        # ``history_version`` at queue time: at every claim / content / begin the source must still be exactly that version (an edit
        # or delete of ANY message, cited or not) and every cited message must still be the captured, unedited, undeleted one
        # (``validate_current_ref``). Gated on the sealed key so every other meeting post keeps exactly its former checks.
        if 'source_version' in fixed:
            if type(fixed['source_version']) is not int or source['history_version'] != fixed['source_version']:
                raise StorageError('STALE_JOB')
            for ref in c.execute('SELECT r.id,r.author_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id '
                                 'AND r.team_id=e.team_id WHERE e.resource_id=? AND e.team_id=?', (a['id'], team)).fetchall():
                validate_current_ref(c, team, ref['id'], ref['author_id'])
    else:
        raise StorageError('INVALID_EVIDENCE')
    return 'service'


class WorkflowDeliveryMixin:
    def _queue_workflow(self, c, *, scope, snapshot, key, kind, content, destination, sources,
                        pending=None, confirmation=None, meeting=None, extra=None, ttl_seconds=86400):
        if not isinstance(content, str) or not content.strip() or len(content) > 16000 or type(ttl_seconds) is not int or not 0 < ttl_seconds <= 86400:
            raise StorageError('INVALID_ARGUMENT')
        validate_snapshot(c, scope.team_id, snapshot)
        sources = sorted(set(sources) | set(snapshot.source_ids))
        rid = identity(scope.team_id, 'workflow-artifact', key)
        did = identity(rid, 'delivery')
        existing = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
        if existing:
            artifact = c.execute('SELECT content,destination_kind,destination_id FROM artifacts WHERE id=?', (rid,)).fetchone()
            if (artifact['content'] != content or (artifact['destination_kind'], artifact['destination_id']) != tuple(destination)
                    or self.source_ids(c, rid, scope.team_id) != sources):
                raise StorageError('VERSION_CONFLICT')
            delivery_authority(self, c, existing)
            return {'artifact_id': rid, 'delivery_id': did}
        purpose = {'control': 'confirmation_preview', 'announcement': 'announcement', 'service': 'summary'}[kind]
        owner = destination[1] if kind == 'control' else None
        self.resource(c, rid, scope.team_id, 'artifact', visibility='owner_only' if owner else 'source_readers',
                      owner=owner, sources=sources, provenance=snapshot)
        self.insert(c, 'artifacts', id=rid, team_id=scope.team_id, purpose=purpose, content=content,
                    content_digest=digest(content), destination_kind=destination[0], destination_id=destination[1],
                    pending_action_id=pending if kind != 'control' else None, confirmation_event_id=confirmation, meeting_id=meeting,
                    expires_at=self.later(ttl_seconds))
        self.insert(c, 'deliveries', id=did, team_id=scope.team_id, artifact_id=rid, job_id=scope.job_id,
                    state='queued', available_at=self.now(), provider_nonce=uuid.uuid4().hex[:24],
                    dedupe_key='workflow:' + key, created_at=self.now(), transport_kind=destination[0],
                    requester_user_id=None if kind == 'service' else scope.actor_id)
        d = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
        fixed = {'kind': kind, **({'pending_action_id': pending} if pending else {}), **(extra or {})}
        self.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=scope.team_id,
                    idempotency_key='workflow-delivery:' + did, tool_name='workflow_delivery_v1',
                    actor_kind=scope.actor_kind, actor_id=scope.actor_id, job_id=scope.job_id,
                    request_digest=digest({'binding': _binding(self, c, d), 'authority': fixed}),
                    state='completed', result_json=canonical(fixed), result_resource_id=rid,
                    created_at=self.now(), completed_at=self.now())
        delivery_authority(self, c, d)
        return {'artifact_id': rid, 'delivery_id': did}

    def queue_confirmation_preview(self, scope, pending_id, *, snapshot):
        with self.connection(write=True) as c:
            return self._queue_confirmation_preview_in_transaction(c,scope,pending_id,snapshot=snapshot)

    def _queue_confirmation_preview_in_transaction(self, c, scope, pending_id, *, snapshot):
        _validate_scope(c, self, scope, write=True)
        p, payload = _pending(self, c, scope.team_id, pending_id,allow_clarification=True)
        if scope.actor_kind != 'user' or scope.actor_id != p['required_confirmer']:
            raise StorageError('ROLE_REQUIRED')
        validate_snapshot(c,scope.team_id,snapshot)
        all_sources=set(self.source_ids(c,p['id'],scope.team_id))|set(scope.source_ids)|set(snapshot.source_ids)
        versions=[]
        for source in sorted(all_sources):
            row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,scope.team_id)).fetchone()
            if not row:raise StorageError('INVALID_EVIDENCE')
            versions.append([source,row[0]])
        pending_sources=set(self.source_ids(c,p['id'],scope.team_id))
        if pending_sources and payload.get('source_versions')!=[pair for pair in versions if pair[0] in pending_sources]:
            raise StorageError('HISTORY_CHANGED')
        key=f"preview:{p['id']}:{p['version']}:{p['payload_digest']}:{scope.event_key}"
        did=identity(identity(scope.team_id,'workflow-artifact',key),'delivery')
        prior=c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1'",
                        (scope.team_id,'workflow-delivery:'+did)).fetchone()
        version=1;pinned=_NO_ZONE;facts=None
        if prior:
            if not prior['result_json']:raise StorageError('INVALID_EVIDENCE')
            earlier=json.loads(prior['result_json'])
            version=earlier.get('preview_format',1)
            if 'display_zone' in earlier:pinned=earlier['display_zone']      # an idempotent re-queue reproduces the SAME text
            if version==6:facts={'channels':earlier.get('channels'),'due_at':earlier.get('due_at')}
        elif p['kind']=='team_settings':
            from .team_settings import validate_candidate
            from .settings_presentation import LABELS
            data=payload['data']
            if isinstance(data,dict) and set(data)<=set(LABELS):
                checked=validate_candidate(data)
                if (checked['missing_fields']==payload.get('missing_fields',[]) and checked['validation_issues']==payload.get('validation_issues',[])
                        and (p['state']=='needs_clarification')==bool(checked['missing_fields'])):version=2 if all_sources else 3
        elif p['kind']=='progress_share':
            # readable owner-only preview of the shared fields: format 6 (the single approved template) for a draft carrying
            # the task-owned audience policy, format 4 (unchanged text) for every other draft. Formats 5 and 4 are never issued
            # anew here; an idempotent re-queue of an earlier one keeps its recorded format above.
            from .authority import PROGRESS_POLICY, verified_draft_proof
            proof=verified_draft_proof(c,scope.team_id,p['id'],p['required_confirmer'],p)
            version=6 if proof and proof.get('audience_policy')==PROGRESS_POLICY else 4
            if version==6:
                facts=progress_facts(self,c,scope.team_id,payload)
                if facts is None:raise StorageError('INVALID_EVIDENCE')
        extra={'source_versions':versions}
        from .time_display import DisplayClock, zone_in
        from .task_resolution import event_instant
        if version in (4,5,6):
            extra.update(preview_format=version)
            if version==6:extra.update(channels=facts['channels'],due_at=facts['due_at'])
            if not prior and (version==6 or payload['data'].get('estimated_completion_at')):
                try:pinned=zone_in(c,self,scope.team_id,event_instant(scope.event_key))   # chosen once, sealed in the authority record
                except StorageError:pinned=None                                            # no trustworthy event time: labelled UTC
            if pinned is not _NO_ZONE:extra.update(display_zone=pinned)
        if version in (2, 3):
            from .settings_presentation import clarification_fields
            extra.update(preview_format=version,clarification_fields=clarification_fields(payload) if p['state']=='needs_clarification' else [])
        return self._queue_workflow(c, scope=scope, snapshot=snapshot, key=key, kind='control',
            content=render_preview(p,payload,format_version=version,task_title=_task_title(c,scope.team_id,payload) if version in (4,5,6) else None,
                                   clock=DisplayClock.pinned(pinned) if version in (4,5,6) and pinned is not _NO_ZONE else None,facts=facts),
            destination=('dm', scope.actor_id), pending=p['id'],
            sources=all_sources,extra=extra)

    def queue_confirmed_announcement(self, scope, pending_id, *, snapshot):
        with self.connection(write=True) as c:
            _validate_scope(c, self, scope, write=True)
            p, payload = _pending(self, c, scope.team_id, pending_id, confirmed=True)
            if (scope.actor_kind != 'user' or scope.actor_id != p['required_confirmer'] or not scope.confirmation
                    or scope.confirmation.pending_id != pending_id or p['kind'] != 'announcement'):
                raise StorageError('CONFIRMATION_REQUIRED')
            targets = payload['destinations']
            if not targets or len(targets) > 100 or any(k != 'dm' for k, _ in targets):
                raise StorageError('INVALID_ARGUMENT')
            return [self._queue_workflow(c, scope=scope, snapshot=snapshot, key='announcement:' + p['id'] + ':' + user,
                kind='announcement', content=payload['data'].get('shared_text'), destination=('dm', user), pending=p['id'],
                confirmation=scope.confirmation.event_id, sources=set(self.source_ids(c, p['id'], scope.team_id)) | set(scope.source_ids))
                for _, user in targets]

    def queue_source_summary(self, scope, content, *, snapshot, meeting_id=None):
        """Called by a leased daily-summary worker or the trusted ended-meeting controller."""
        with self.connection(write=True) as c:
            return self.queue_source_summary_in_transaction(c, scope, content, snapshot=snapshot, meeting_id=meeting_id)

    def queue_source_summary_in_transaction(self, c, scope, content, *, snapshot, meeting_id=None, bind_source_version=False):
        """The same writer as ``queue_source_summary`` inside the CALLER'S write transaction ``c`` (P28: the meeting summary is
        queued in the very transaction that commits its tasks / proposals, so a receipt can never describe a rolled-back write).

        ``bind_source_version`` (P28): seal the source's CURRENT ``history_version`` into the delivery proof. At every claim /
        content / begin the source must still have exactly that version (an edit or delete ANYWHERE in it - cited or not, boundary
        or not - bumps it; ordinary appends do not) and every cited message must still be current. Without it (every earlier
        caller) the proof and its checks are byte-for-byte what they were."""
        _validate_scope(c, self, scope, write=True)
        validate_snapshot(c, scope.team_id, snapshot)
        if scope.actor_kind == 'scheduler' and not meeting_id:
            job = c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?', (scope.job_id, scope.team_id)).fetchone()
            if not job or job['kind'] != 'daily_summary':
                raise StorageError('INVALID_ARGUMENT')
            source_id = job['source_id']; key = 'daily:' + job['id']
            fields = ['kind', 'source_id', 'settings_version', 'scheduled_at']
            extra = {'job_fields': fields, 'job_digest': digest({k: job[k] for k in fields})}
        elif scope.actor_kind == 'user' and meeting_id:
            self.leader(c, scope.team_id, scope.actor_id)
            m = c.execute('SELECT * FROM meetings WHERE id=? AND team_id=?', (meeting_id, scope.team_id)).fetchone()
            if not m or not m['ended_at'] or m['state'] not in ('ended', 'processing', 'summarized', 'retry_pending'):
                raise StorageError('INVALID_ARGUMENT')
            source_id = m['source_id']; key = 'meeting:' + m['id']
            fields = ['started_at', 'ended_at', 'start_message_id', 'end_message_id']
            extra = {'meeting_fields': fields, 'meeting_end': {k: m[k] for k in fields}}
        else:
            raise StorageError('INVALID_ARGUMENT')
        if set(scope.source_ids) | set(snapshot.source_ids) != {source_id}:
            raise StorageError('INVALID_EVIDENCE')
        source = c.execute('SELECT channel_id,history_version FROM sources WHERE id=? AND team_id=?', (source_id, scope.team_id)).fetchone()
        if not source:
            raise StorageError('INVALID_EVIDENCE')
        if bind_source_version:
            if not meeting_id or dict(snapshot.source_versions).get(source_id) != source['history_version']:
                raise StorageError('HISTORY_CHANGED')
            extra = {**extra, 'source_version': source['history_version']}
        return self._queue_workflow(c, scope=scope, snapshot=snapshot, key=key, kind='service', content=content,
            destination=('channel', source[0]), sources=[source_id], meeting=meeting_id,
            extra={'source_id': source_id, **extra})

    def queue_leader_handover(self, c, team, leader, epoch, actor):
        """P49-E, called INSIDE the administrator-transfer transaction (never a model tool): queue the one-time DM that tells the
        NEW leader which preferences are currently applied and how to change them. One artifact/delivery per leadership epoch
        (a replay finds it and returns None: no duplicate). -> {'artifact_id','delivery_id'} or None. Authority is re-derived at
        claim/content/begin by ``leader_handover.verify``; this only records the signed proof."""
        from .leader_handover import KIND, PURPOSE, render
        leader, epoch = str(leader), int(epoch)
        rid = identity(team, 'workflow-artifact', 'leader-handover:%d' % epoch)
        did = identity(rid, 'delivery')
        if c.execute('SELECT 1 FROM deliveries WHERE id=?', (did,)).fetchone():
            return None
        text, settings_version = render(c, self, team)
        self.resource(c, rid, team, 'artifact', visibility='owner_only', owner=leader)
        self.insert(c, 'artifacts', id=rid, team_id=team, purpose=PURPOSE, content=text, content_digest=digest(text),
                    destination_kind='dm', destination_id=leader, expires_at=self.later(86400))
        self.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, state='queued', available_at=self.now(),
                    provider_nonce=uuid.uuid4().hex[:24], dedupe_key='workflow:leader-handover:%d' % epoch, created_at=self.now(),
                    transport_kind='dm', requester_user_id=leader)
        d = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
        fixed = {'kind': KIND, 'leader': leader, 'epoch': epoch, 'settings_version': settings_version}
        self.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team,
                    idempotency_key='workflow-delivery:' + did, tool_name='workflow_delivery_v1', actor_kind='user',
                    actor_id=str(actor), request_digest=digest({'binding': _binding(self, c, d), 'authority': fixed}),
                    state='completed', result_json=canonical(fixed), result_resource_id=rid,
                    created_at=self.now(), completed_at=self.now())
        delivery_authority(self, c, d)
        return {'artifact_id': rid, 'delivery_id': did}
