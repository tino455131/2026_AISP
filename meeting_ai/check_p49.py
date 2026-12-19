"""P49 offline walkthrough: resource ownership & authorization (leadership epoch, applied-settings proofs, task-owned progress,
leader hand-over DM).

    python -m meeting_ai.check_p49

Real SQLite per scenario, the real native confirmation flow (draft -> sent preview -> act_confirmation -> apply), the real
administration bridge (``configure_from_event``) and the real outbox claim/content/begin/finish. Only Discord is absent. All data
is synthetic; no network. Exit code 0 only if every fact is true.
"""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import task_ops as ops
from team_storage.administration import configure_from_event
from team_storage.authority import DRAFT_PROOF, PROGRESS_POLICY
from team_storage.common import StorageError, canonical, digest, identity
from team_storage.confirmation import act_confirmation, confirmation_controls, inspect_confirmation, resolve_confirmation
from team_storage.evidence import HistorySnapshot, ProvenanceTracker
from team_storage.task_resolution import parse_instant, read_settings_proof
from .check_task_resolution_runtime import EXAMPLE_SETTINGS, GUILD, LEADER
from .check_task_services import Lab, MEMBER, OTHER, THIRD
from .task_dm_lookup import LookupArgs

ADMIN = '900'


# ------------------------------------------------------------------------------------------------ helpers
def transfer(L, to, event=None):
    L.world.clock.advance(seconds=1)
    return configure_from_event(L.store, GUILD, to, ADMIN, event or L.world.snowflake())


def epoch(L):
    return L.row('SELECT version FROM teams')['version']


def proof(L):
    now = parse_instant(L.store.now())
    with L.store.connection() as c:
        return read_settings_proof(c, L.store, L.team, now, now=now)


def states(L, *ids):
    return [L.row('SELECT state FROM pending_actions WHERE id=?', i)['state'] for i in ids]


def handovers(L):
    return L.world.rows("SELECT d.id,d.state,d.processing_state,a.destination_id,a.content FROM deliveries d "
                        "JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='leader_report' ORDER BY d.rowid")


def snapshot(L, actor):
    t = ProvenanceTracker(L.team)
    t.observe(HistorySnapshot(L.team, L.source, L.world.history_version(), ()))
    t.observe_private(actor)
    return t.snapshot()


def send(L, delivery_id):
    """claim -> content -> begin -> finish, exactly the outbox worker's order. -> (claim, text) or (None, None)."""
    claim = L.store.claim_delivery(delivery_id)
    if not claim:
        return None, None
    text = L.store.delivery_content(claim['id'], claim['lease_token'])
    L.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    L.store.finish_delivery(claim['id'], claim['lease_token'], message_id=L.world.snowflake())
    return claim, text


def preview(L, owner, task_id, text, status='in_progress'):
    """Fresh TOOL07 preview through the real service function; -> (pending id, shown preview text, base request)."""
    data = ops.progress_data(status, text, None, None)
    scope = L.scope(owner, (L.source,), event='message:' + L.world.snowflake())
    snap = snapshot(L, owner)
    out = ops.preview_progress(L.store, scope, task_id=task_id, expected_version=L.row('SELECT version FROM tasks WHERE id=?', task_id)['version'],
                               data=data, provenance=snap)
    queued = L.store.queue_confirmation_preview(scope, out['id'], snapshot=snap)
    claim, content = send(L, queued['delivery_id'])
    mid = L.row('SELECT provider_message_id FROM deliveries WHERE id=?', queued['delivery_id'])['provider_message_id']
    return out['id'], content, {'guild_id': GUILD, 'actor_id': owner, 'artifact_id': queued['artifact_id'], 'message_id': mid}, data


def confirm(L, base):
    meta = inspect_confirmation(L.store, base)
    return act_confirmation(L.store, {**base, 'event_id': L.world.snowflake(), 'action': 'yes', 'binding': meta['binding'],
                                      'authorized_source_ids': [s['id'] for s in meta['sources']]})


def apply(L, owner, base, data):
    resolved = resolve_confirmation(L.store, base)
    scope = L.scope(owner, [s['id'] for s in resolved['sources']], event=resolved['confirmation_event_key'],
                    confirmation=resolved['confirmation_event_id'])
    return ops.apply_progress(L.store, scope, data=data)


def fresh_report(L, owner, task_id, text, status='in_progress'):
    pid, content, base, data = preview(L, owner, task_id, text, status)
    confirm(L, base)
    return pid, content, base, data, apply(L, owner, base, data)


def legacy_draft(L, owner, task_id, text):
    """A draft exactly as the pre-P49 service made it: explicit leader destination, proof WITHOUT the policy marker."""
    data = ops.progress_data('in_progress', text, None, None)
    version = L.row('SELECT version FROM tasks WHERE id=?', task_id)['version']
    out = L.store.draft_action(L.team, owner, 'progress_share', data, sources=(L.source,), destinations=(('dm', LEADER),),
                              task_id=task_id, base_version=version)
    marker = {'pending_id': out['id'], 'payload_digest': out['payload_digest'], 'task_id': task_id, 'actor': owner,
              'base_version': version, 'destinations': [['dm', LEADER]], 'event_key': 'message:legacy'}
    with L.store.connection(write=True) as c:
        L.store.insert(c, 'operation_requests', id=identity(L.team, DRAFT_PROOF, out['id']), team_id=L.team,
                       idempotency_key='task-progress-draft:' + out['id'], tool_name=DRAFT_PROOF, actor_kind='user', actor_id=owner,
                       request_digest=digest(marker), state='completed', result_json=canonical(marker), result_resource_id=out['id'],
                       created_at=L.store.now(), completed_at=L.store.now())
    return out['id'], data


def read(L, actor, task_id):
    """What TOOL08's storage read shows this actor: the shared text, None (unknown) or the refusal code."""
    try:
        out = ops.progress_for_leader(L.store, L.scope(actor, (L.source,)), task_id, {L.source},
                                      expected_version=L.row('SELECT version FROM tasks WHERE id=?', task_id)['version'])
    except StorageError as exc:
        return exc.error_code
    return out['progress']['shared_text'] if out['progress'] else None


def counts(L):
    return {t: L.row(f'SELECT count(*) AS n FROM {t}')['n'] for t in
            ('pending_actions', 'confirmation_events', 'progress_updates', 'team_settings', 'artifacts', 'operation_requests')}


# ------------------------------------------------------------------------------------------------ A/B + C: settings and epochs
def settings_and_epochs(root, facts):
    L = Lab(Path(root) / 'settings', {})
    applied = L.world.settings
    first = proof(L)
    facts['baseline_applied_settings_proof_is_valid'] = not isinstance(first, str) and first.version == applied['version']
    before_counts, e1 = counts(L), epoch(L)
    with L.store.connection() as c:
        migrations_before = [r[0] for r in c.execute('SELECT version FROM schema_migrations ORDER BY version')]

    # leader drafts of the OLD leader: unfinished, confirmed-but-unapplied, and the applied one (the proof)
    open_draft = L.store.draft_action(L.team, LEADER, 'team_settings', dict(EXAMPLE_SETTINGS), base_version=applied['version'])['id']
    pending = L.store.draft_action(L.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'max_followups': 2, 'followup_interval_minutes': 30},
                                   base_version=applied['version'])
    L.confirm(pending['id'], LEADER)
    unapplied = pending['id']

    moved = transfer(L, MEMBER)
    after = proof(L)
    facts['transfer_does_not_supersede_the_applied_settings_proof'] = (
        not isinstance(after, str) and after.version == first.version and after.confirmation_event_id == first.confirmation_event_id
        and states(L, applied['pending_id']) == ['confirmed'])
    facts['transfer_kills_unfinished_and_confirmed_but_unapplied_leader_drafts'] = states(L, open_draft, unapplied) == ['superseded', 'superseded']
    facts['transfer_bumps_the_leadership_epoch_once'] = moved['changed'] and moved['transferred'] and moved['version'] == e1 + 1 == epoch(L)

    # same person selected again (a NEW admin event): nothing changes, nothing is queued, nothing is revived
    n_handover = len(handovers(L))
    again = transfer(L, MEMBER)
    facts['same_person_reselect_is_idempotent'] = (not again['changed'] and not again['transferred'] and not again['handover']
                                                   and again['version'] == moved['version'] == epoch(L) and len(handovers(L)) == n_handover)
    event = L.world.snowflake()
    one = configure_from_event(L.store, GUILD, OTHER, ADMIN, event)
    replay = configure_from_event(L.store, GUILD, OTHER, ADMIN, event)
    facts['replayed_admin_event_returns_the_same_result_and_queues_nothing_more'] = (
        one['handover'] and replay['version'] == one['version'] and not replay['superseded'] and len(handovers(L)) == n_handover + 1)

    # A -> B -> A: the epoch only moves forward; the old leader's dead drafts stay dead and the proof stays valid
    back = transfer(L, LEADER)
    facts['a_b_a_epoch_is_monotonic_and_dead_drafts_stay_dead'] = (
        back['version'] == one['version'] + 1 and states(L, open_draft, unapplied) == ['superseded', 'superseded']
        and not isinstance(proof(L), str))

    # already-damaged history (a pre-fix transfer superseded the confirmed pending of an APPLIED version): read narrowly
    with L.store.connection(write=True) as c:
        c.execute("UPDATE pending_actions SET state='superseded' WHERE id=?", (applied['pending_id'],))
    repaired = proof(L)
    facts['damaged_applied_proof_is_read_again'] = not isinstance(repaired, str) and repaired.version == first.version
    with L.store.connection(write=True) as c:           # the ledger itself must still verify: a broken native confirmation is NOT repaired
        ce = c.execute('SELECT event_key FROM confirmation_events WHERE id=?', (applied['confirmation_event_id'],)).fetchone()[0]
        c.execute("UPDATE operation_requests SET actor_id='666' WHERE idempotency_key=?", ('human-confirmation:' + ce,))
    facts['repair_is_narrow_a_broken_native_confirmation_is_still_invalid'] = proof(L) == 'SETTINGS_PROOF_INVALID'
    with L.store.connection(write=True) as c:
        c.execute("UPDATE operation_requests SET actor_id=? WHERE idempotency_key=?", (LEADER, 'human-confirmation:' + ce))
        c.execute("UPDATE pending_actions SET state='confirmed' WHERE id=?", (applied['pending_id'],))

    # the legacy trusted seed path shares the epoch rules
    S = Lab(Path(root) / 'legacy', {})
    pid = S.store.draft_action(S.team, MEMBER, 'progress_share', ops.progress_data('in_progress', 'x', None, None), sources=(S.source,),
                               destinations=(('dm', LEADER),), task_id=S.seed('甲', MEMBER, 3), base_version=1)['id']
    v0 = S.row('SELECT version FROM teams')['version']
    S.store.configure_team(GUILD, LEADER)
    same = S.row('SELECT version FROM teams')['version']
    S.store.configure_team(GUILD, MEMBER)
    S.store.configure_team(GUILD, LEADER)
    facts['legacy_seed_path_same_leader_does_not_bump_and_transfer_does'] = same == v0 and S.row('SELECT version FROM teams')['version'] == v0 + 2
    facts['legacy_seed_path_retires_progress_drafts_and_never_queues_a_handover'] = states(S, pid) == ['superseded'] and not handovers(S)

    # history is kept, never deleted; no schema change
    now_counts = counts(L)
    with L.store.connection() as c:
        migrations_after = [r[0] for r in c.execute('SELECT version FROM schema_migrations ORDER BY version')]
    facts['no_row_deleted_and_no_new_migration'] = (all(now_counts[k] >= before_counts[k] for k in before_counts)
                                                    and migrations_before == migrations_after)

    # old-leader answers: source-carrying ones stop being context (kept, not deleted), source-free ones stay
    C = Lab(Path(root) / 'context', {})
    with C.store.connection(write=True) as c:
        for key, sources in (('sourced', (C.source,)), ('free', ())):
            C.store.resource(c, key, C.team, 'artifact', visibility='owner_only', owner=LEADER, sources=sources)
            C.store.insert(c, 'artifacts', id=key, team_id=C.team, purpose='query_answer', content=key, destination_kind='dm',
                           destination_id=LEADER, content_digest=digest(key), expires_at=C.iso(1))
    # greeting vs identity (backend marker only): the tool-free reply carries no +team-identity marker, the identity-dependent one does
    replies = {}
    for key, version in (('greeting', 'core-1.1.0'), ('identity', 'core-1.1.0+team-identity')):
        request = {'guild_id': GUILD, 'channel_id': '700', 'member_id': MEMBER, 'event_key': 'message:' + C.world.snowflake(),
                   'bot_user_id': '99', 'question': key}
        replies[key] = C.store.prepare_reply(request, key + ' reply', prompt_version=version)['delivery_id']
    transfer(C, MEMBER)
    inv = {r['content']: r['invalidated_at'] for r in C.world.rows("SELECT content,invalidated_at FROM artifacts WHERE content IN ('greeting reply','identity reply')")}
    facts['transfer_invalidates_identity_marked_replies_but_keeps_independent_generic_ones'] = (
        inv['identity reply'] is not None and inv['greeting reply'] is None)
    rows = {r['id']: r for r in C.world.rows("SELECT id,invalidated_at,invalidation_reason,content FROM artifacts WHERE id IN ('sourced','free')")}
    facts['old_leader_sourced_answers_invalidated_not_deleted_and_independent_ones_kept'] = (
        rows['sourced']['invalidated_at'] and rows['sourced']['invalidation_reason'] == 'leader_authority_changed'
        and rows['sourced']['content'] == 'sourced' and rows['free']['invalidated_at'] is None)
    return L


# ------------------------------------------------------------------------------------------------ C/D: progress ownership
def progress_ownership(root, facts):
    L = Lab(Path(root) / 'progress', {})
    t_member = L.seed('甲', MEMBER, 3)
    t_leader = L.seed('組長自己的任務', LEADER, 4)
    t_move = L.seed('乙', MEMBER, 5)
    t_old = L.seed('舊同意', MEMBER, 6)
    t_pre = L.seed('舊預覽', MEMBER, 7)

    # fresh policy: authenticated marker + epoch, no person pinned, preview tells the owner the new policy
    pid, content, base, data = preview(L, MEMBER, t_member, '完成一半')
    marker = json.loads(L.row("SELECT result_json FROM operation_requests WHERE tool_name=?", DRAFT_PROOF)['result_json'])
    facts['fresh_draft_carries_authenticated_policy_marker_epoch_and_pins_nobody'] = (
        marker['audience_policy'] == PROGRESS_POLICY and marker['leader_epoch'] == epoch(L) and marker['destinations'] == []
        and L.world.rows('SELECT * FROM pending_action_destinations') == [])
    # P50: the user-approved single template replaces the long audience paragraph (no policy change: the policy lives in the marker)
    facts['fresh_preview_is_the_approved_template_and_the_policy_stays_in_the_marker'] = (
        content.startswith('📝 **待確認：共享進度**\n\n工作：甲\n頻道：<#') and '\n**要分享的內容**\n完成一半\n' in content
        and '誰能看到' not in content and '接任的組長' not in content and '分享對象' not in content
        and content.endswith('請核對以上內容，再按「確認此版本」。') and marker['audience_policy'] == PROGRESS_POLICY)
    facts['nothing_is_recorded_or_readable_before_the_owner_confirms'] = (
        L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0 and read(L, LEADER, t_member) is None)
    confirm(L, base)
    done = apply(L, MEMBER, base, data)
    row = L.row('SELECT payload_digest,immutable_payload,redacted_at,state FROM pending_actions WHERE id=?', pid)
    facts['apply_clears_the_redundant_draft_content_but_keeps_audit_proof_and_state'] = (
        not done['replayed'] and row['immutable_payload'] is None and row['redacted_at'] and row['state'] == 'confirmed'
        and L.row('SELECT count(*) AS n FROM confirmation_events WHERE pending_action_id=?', pid)['n'] == 1
        and L.row('SELECT count(*) AS n FROM operation_requests WHERE tool_name=?', DRAFT_PROOF)['n'] == 1
        and L.row('SELECT shared_text FROM progress_updates')['shared_text'] == '完成一半')
    replay = apply(L, MEMBER, base, data)
    try:
        apply(L, MEMBER, base, ops.progress_data('in_progress', '被改過的內容', None, None))
        changed = False
    except StorageError as exc:
        changed = exc.error_code == 'VERSION_CONFLICT'
    facts['replay_after_clearing_is_idempotent_and_a_changed_content_conflicts'] = (
        replay['replayed'] and replay['progress_id'] == done['progress_id'] and changed
        and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 1 and resolve_confirmation(L.store, base)['state'] == 'applied'
        and inspect_confirmation(L.store, base)['state'] == 'applied')

    # readers: the task's owner and the CURRENT leader (live), nobody else; successive leaders; the former leader loses it
    facts['owner_and_current_leader_read_it_a_third_member_cannot'] = (
        read(L, MEMBER, t_member) == '完成一半' and read(L, LEADER, t_member) == '完成一半' and read(L, THIRD, t_member) == 'ROLE_REQUIRED')
    transfer(L, OTHER)
    facts['subsequent_leader_reads_it_and_the_former_leader_does_not'] = (
        read(L, OTHER, t_member) == '完成一半' and read(L, LEADER, t_member) == 'ROLE_REQUIRED' and read(L, MEMBER, t_member) == '完成一半')
    transfer(L, LEADER)
    facts['a_b_a_history_is_preserved_and_readable_again'] = read(L, LEADER, t_member) == '完成一半' and read(L, OTHER, t_member) == 'ROLE_REQUIRED'

    # a leader reports their own task, including completion; they and the owner-role read it
    _, _, _, _, lead_done = fresh_report(L, LEADER, t_leader, '組長自己完成了', 'completed')
    facts['leader_can_report_own_task_including_completion_and_read_it'] = (
        lead_done['status'] == 'completed' and L.row('SELECT status FROM tasks WHERE id=?', t_leader)['status'] == 'completed'
        and read(L, LEADER, t_leader) == '組長自己完成了')

    # legacy consent (pre-P49: explicit leader destination, no marker) keeps EXACTLY its audience
    L.seed_progress(t_old, MEMBER, '舊的同意內容')
    facts['legacy_consent_reads_only_for_its_original_audience_and_its_author'] = (
        read(L, LEADER, t_old) == '舊的同意內容' and read(L, MEMBER, t_old) == '舊的同意內容' and read(L, THIRD, t_old) == 'ROLE_REQUIRED')
    transfer(L, OTHER)
    facts['legacy_consent_is_not_widened_to_a_new_leader_and_returns_to_the_original_one_a_b_a'] = read(L, OTHER, t_old) is None
    transfer(L, LEADER)
    facts['legacy_consent_audience_is_the_original_leader_again_after_a_b_a'] = read(L, LEADER, t_old) == '舊的同意內容'

    # a legacy draft already previewed keeps the OLD preview text and the old audience rule
    lid, ldata = legacy_draft(L, MEMBER, t_pre, '舊草稿內容')
    scope = L.scope(MEMBER, (L.source,), event='message:' + L.world.snowflake())
    queued = L.store.queue_confirmation_preview(scope, lid, snapshot=snapshot(L, MEMBER))
    text = L.row('SELECT content FROM artifacts WHERE id=?', queued['artifact_id'])['content']
    facts['legacy_draft_preview_keeps_the_original_text_no_silent_expansion'] = '分享對象：目前組長' in text and '誰能看到' not in text

    # former owner's text is never shown as the new assignee's (fresh policy too)
    fresh_report(L, MEMBER, t_move, '乙的舊負責人進度')
    L.store.update_task(L.team, t_move, LEADER, L.row('SELECT version FROM tasks WHERE id=?', t_move)['version'],
                        {'owner_user_id': THIRD}, event_key='move-owner', reason='reassigned')
    facts['former_owner_progress_is_not_shown_to_the_new_assignee_or_the_leader'] = (
        read(L, THIRD, t_move) is None and read(L, LEADER, t_move) is None)

    # transfer retires unfinished AND confirmed-but-unrecorded drafts (fresh and legacy), A->B->A cannot revive them
    t_a, t_b, t_c = L.seed('草稿一', MEMBER, 8), L.seed('草稿二', MEMBER, 9), L.seed('草稿三', MEMBER, 10)
    p_open, _, _, _ = preview(L, MEMBER, t_a, '尚未確認的私人草稿SECRET')
    p_conf, _, base_conf, data_conf = preview(L, MEMBER, t_b, '已確認未套用')
    confirm(L, base_conf)
    lp, ldata2 = legacy_draft(L, MEMBER, t_c, '舊草稿未套用')
    lce = L.confirm(lp, MEMBER)
    history_before = counts(L)
    transfer(L, OTHER)
    transfer(L, LEADER)
    refused = {}
    try:
        apply(L, MEMBER, base_conf, data_conf)
    except StorageError as exc:
        refused['service'] = exc.error_code
    try:
        L.store.record_progress(L.team, t_c, MEMBER, lce['id'])
    except StorageError as exc:
        refused['low_level'] = exc.error_code
    facts['a_b_a_cannot_revive_obsolete_fresh_or_legacy_progress_drafts_on_any_write_path'] = (
        states(L, p_open, p_conf, lp) == ['superseded'] * 3 and refused == {'service': 'CONFIRMATION_REQUIRED', 'low_level': 'CONFIRMATION_REQUIRED'}
        and L.row('SELECT count(*) AS n FROM progress_updates WHERE task_id IN (?,?,?)', t_a, t_b, t_c)['n'] == 0)
    facts['unconfirmed_private_draft_text_never_reaches_the_new_leader'] = (
        read(L, LEADER, t_a) is None and read(L, OTHER, t_a) == 'ROLE_REQUIRED'
        and 'SECRET' not in json.dumps(L.world.rows('SELECT content FROM artifacts WHERE destination_id=?', OTHER), ensure_ascii=False))
    now_counts = counts(L)
    facts['transfers_keep_recorded_progress_and_all_audit_rows'] = (
        now_counts['progress_updates'] == history_before['progress_updates'] and now_counts['confirmation_events'] >= history_before['confirmation_events']
        and now_counts['pending_actions'] >= history_before['pending_actions'])

    # model-facing adapters stay structured: no sentence/keyword argument exists to route on
    facts['lookup_adapter_arguments_are_structured_only'] = set(LookupArgs.model_fields) == {'title_query', 'ordinal'}
    return L


# ------------------------------------------------------------------------------------------------ E: hand-over DM
def handover(root, facts):
    L = Lab(Path(root) / 'handover', {})
    # initial setup of a team that never had a leader must not notify anybody
    from team_storage.store import TeamStore
    fresh = TeamStore(Path(root) / 'initial.sqlite3')
    with fresh.connection(write=True) as c:
        fresh.scope(c, GUILD, '700')
    first = configure_from_event(fresh, GUILD, LEADER, ADMIN, '1000')
    with fresh.connection() as c:
        n = c.execute("SELECT count(*) FROM artifacts WHERE purpose='leader_report'").fetchone()[0]
    facts['initial_leader_setup_sends_no_handover'] = first['changed'] and not first['transferred'] and not first['handover'] and n == 0

    draft = L.store.draft_action(L.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'max_followups': 3, 'followup_interval_minutes': 15},
                                 base_version=L.world.settings['version'])
    moved = transfer(L, MEMBER)
    queued = handovers(L)
    facts['real_transfer_queues_exactly_one_handover_for_the_new_leader'] = (
        moved['handover'] and len(queued) == 1 and queued[0]['destination_id'] == MEMBER and queued[0]['state'] == 'queued')
    claim = L.store.claim_delivery(queued[0]['id'])
    controls = confirmation_controls(L.store, claim['id'], claim['lease_token']) if claim else 'no-claim'
    text = L.store.delivery_content(claim['id'], claim['lease_token']) if claim else None
    L.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    L.store.finish_delivery(claim['id'], claim['lease_token'], message_id=L.world.snowflake())
    facts['handover_is_a_private_source_free_control_delivery_in_the_existing_outbox'] = bool(
        claim and claim['delivery_authority'] == 'control' and claim['sources'] == [] and claim['visibility'] == 'owner_only'
        and claim['private_owner_user_id'] == MEMBER and claim['destination_kind'] == 'dm' and claim['destination_id'] == MEMBER
        and claim['leader_user_id'] == MEMBER)
    facts['handover_lists_only_the_applied_preferences_and_invites_a_normal_dm_change'] = bool(
        text and '• 時區：台北時間' in text and '直接在這個私訊' in text and '不會有任何變更' in text
        and draft['id'] not in text and draft['payload_digest'] not in text and '尚未生效' not in text and '15 分鐘' not in text)
    facts['handover_changes_nothing_and_has_no_controls'] = (
        L.row('SELECT count(*) AS n FROM team_settings')['n'] == 1 and controls is None
        and L.row("SELECT state FROM pending_actions WHERE id=?", draft['id'])['state'] == 'superseded')
    facts['sent_handover_is_not_sent_again'] = L.store.claim_delivery(queued[0]['id']) is None and len(handovers(L)) == 1

    # safe failure: leadership moved on before the send -> the stale invitation is never claimable and sends nothing
    again = transfer(L, OTHER)
    pending_to_other = [h for h in handovers(L) if h['destination_id'] == OTHER]
    transfer(L, THIRD)
    facts['stale_handover_is_stopped_when_leadership_moves_before_the_send'] = (
        again['handover'] and len(pending_to_other) == 1 and L.store.claim_delivery(pending_to_other[0]['id']) is None
        and L.row('SELECT processing_state FROM deliveries WHERE id=?', pending_to_other[0]['id'])['processing_state'] == 'stopped')

    # authority is re-checked before the send: a recipient who left the team gets nothing
    transfer(L, MEMBER)
    last = handovers(L)[-1]
    with L.store.connection(write=True) as c:
        c.execute("UPDATE team_members SET membership_state='left',left_at=? WHERE team_id=? AND user_id=?", (L.store.now(), L.team, MEMBER))
    facts['handover_to_a_recipient_who_left_is_not_sent'] = last['destination_id'] == MEMBER and L.store.claim_delivery(last['id']) is None
    return L


def independence_decision(facts):
    """The decision itself (real ask path, stub model): a tool-free reply is leader-independent only when it received nothing
    that could carry leadership - no memory (an earlier answer may name the leader), no focus/role hint."""
    import asyncio
    from types import SimpleNamespace
    from . import ask_channel
    from .check_context_builder import _Responses, _no_history
    from .tool_context import ToolContext
    ctx = ToolContext(_no_history, team_identity={'leader_user_id': LEADER, 'version': 3})

    async def run(rows=None, requester=None):
        client = SimpleNamespace(responses=_Responses([('general', '你好')]))
        return await ask_channel.ask_question(client, 'offline', '你好', ctx, requester=requester, conversation_context=rows)

    async def go():
        memory = [{'role': 'user', 'text': '誰是組長？', 'source_ids': []},
                  {'role': 'assistant', 'text': f'目前組長是 <@{LEADER}>', 'source_ids': []}]
        return (await run(), await run(memory), await run(requester={'user_id': MEMBER, 'conversation_focus': {'state': 'none', 'last_topic': 'settings'}}),
                await run(requester={'user_id': MEMBER, 'settings_reply': True}))
    clean, with_memory, with_hint, bound = asyncio.run(go())
    all_ok = all(r.get('ok') for r in (clean, with_memory, with_hint, bound))      # a failed stub call must not look like "not independent"
    facts['clean_tool_free_reply_is_independent'] = all_ok and clean.get('_identity_independent') is True
    facts['reply_that_received_memory_or_hints_or_bound_flow_is_not_independent'] = all_ok and not any(
        r.get('_identity_independent') for r in (with_memory, with_hint, bound))


def walkthrough(root):
    facts = {}
    independence_decision(facts)
    settings_and_epochs(root, facts)
    progress_ownership(root, facts)
    handover(root, facts)
    return facts


def main():
    with TemporaryDirectory(prefix='p49-') as root:
        facts = walkthrough(root)
    print(json.dumps(facts, ensure_ascii=False, indent=2))
    return 0 if facts and all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
