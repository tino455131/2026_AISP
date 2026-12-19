"""P51 offline checks: bot-written times are DISPLAY-only team local time ('2026/12/19 17:00'), never raw ISO / offset / zone name.

    python -m meeting_ai.check_time_display

Pure/fake-store checks of the shared formatter (``team_storage/time_display.py``), the sealed-preview renderers (proposal preview,
progress ETA) with old/new/pinned zones, the settings-button display fields and the guarantees that raw data stays raw. No network,
no model, no real DB. Exit code 0 only if every fact is true.
"""
import copy
import inspect
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from team_storage import task_directive as td, task_focus as tf, task_ops as ops, time_display as tdp
from team_storage.task_resolution import SettingsProof, snowflake_at
from team_storage.time_display import DisplayClock
from team_storage.workflow_delivery import render_preview
from . import task_services

ROOT = Path(__file__).resolve().parent.parent
NOW = '2026-12-19T09:00:00.000Z'
TAIPEI, UTC_CLOCK, FALLBACK = DisplayClock.pinned('Asia/Taipei'), DisplayClock.pinned('UTC'), DisplayClock()


def _raises(call):
    try:
        call()
    except Exception:
        return True
    return False


class FakeStore:
    def __init__(self, now=NOW):
        self._now = now

    def now(self):
        return self._now

    @contextmanager
    def connection(self, write=False):
        yield object()


@contextmanager
def proof_is(result, seen=None):
    """Replace the settings-proof read of time_display (the ONLY lookup the formatter uses) by a fixed answer."""
    original = tdp.read_settings_proof

    def fake(c, store, team, reference_at, *, now):
        if seen is not None:
            seen.append((team, reference_at, now))
        return result
    tdp.read_settings_proof = fake
    try:
        yield
    finally:
        tdp.read_settings_proof = original


def proof(zone):
    return SettingsProof(1, zone, '2026-12-01T00:00:00.000Z', 'ce', 'pa', ())


def scope_at(moment):
    return SimpleNamespace(team_id='t1', event_key='message:' + snowflake_at(moment))


REVISION = {'version': 2, 'missing_fields': [], 'after': {'title': '海報', 'proposed_owner_user_id': '31',
                                                           'proposed_due_at': '2026-12-19T09:00:00.000Z'}}
PROGRESS_ROW = {'version': 3, 'kind': 'progress_share'}
DATA = {'status': 'in_progress', 'shared_text': '進行中', 'blockers': None, 'estimated_completion_at': '2026-12-19T17:30:00.000Z'}
# v4 = the legacy leader-only draft (one DM destination); v5 = the task-owned audience policy (no destination)
PROGRESS = {4: {'data': DATA, 'destinations': [['dm', '99']]}, 5: {'data': DATA, 'destinations': []}}
PROGRESS_NO_ETA = {v: {**p, 'data': {**DATA, 'estimated_completion_at': None}} for v, p in PROGRESS.items()}


def main():
    facts = {}
    f = facts.__setitem__

    # ---- the formatter: shape, date on midnight crossing, UTC fallback vs confirmed UTC, DST
    shown = TAIPEI.format('2026-12-19T09:00:00.000Z')
    f('known_zone_is_yyyy_mm_dd_hh_mm_without_seconds_offset_or_zone',
      shown == '2026/12/19 17:00' and ':00:00' not in shown and '+' not in shown and 'Asia' not in shown and 'UTC' not in shown)
    f('crossing_midnight_keeps_the_local_date',
      TAIPEI.format('2026-12-19T17:30:00.000Z') == '2026/12/20 01:30'
      and DisplayClock.pinned('America/Los_Angeles').format('2026-12-20T03:00:00.000Z') == '2026/12/19 19:00'
      and TAIPEI.format('2026-12-31T16:30:00Z') == '2027/01/01 00:30')
    f('unknown_zone_is_an_explicit_utc_label_never_machine_time',
      FALLBACK.format('2026-12-19T09:00:00.000Z') == '2026/12/19 09:00 UTC' and not FALLBACK.known
      and FALLBACK.notice and DisplayClock.pinned(None).zone is None and DisplayClock.pinned('Not/AZone').zone is None
      and DisplayClock.pinned('localtime').zone is None and DisplayClock.pinned(5).format(NOW).endswith(' UTC'))
    f('confirmed_utc_is_known_and_unlabelled_unlike_the_fallback',
      UTC_CLOCK.known and UTC_CLOCK.format(NOW) == '2026/12/19 09:00' and not UTC_CLOCK.notice
      and UTC_CLOCK.format(NOW) != FALLBACK.format(NOW))
    ny = DisplayClock.pinned('America/New_York')
    f('dst_gap_and_overlap_follow_the_zone_rules',
      ny.format('2027-03-14T06:59:00Z') == '2027/03/14 01:59' and ny.format('2027-03-14T07:00:00Z') == '2027/03/14 03:00'
      and ny.format('2027-11-07T05:30:00Z') == '2027/11/07 01:30' and ny.format('2027-11-07T06:30:00Z') == '2027/11/07 01:30'
      and ny.format('2027-11-07T07:00:00Z') == '2027/11/07 02:00')
    f('invalid_or_naive_instants_are_never_guessed',
      all(TAIPEI.format(v) == '（未設定）' for v in (None, '', 'tomorrow', '2026-12-19T09:00:00', datetime(2026, 12, 19, 9, 0), 5))
      and TAIPEI.format(None, missing=None) is None
      and TAIPEI.format(datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)) == '2026/12/19 17:00')

    # ---- lookup via the shared proof read (fake rows): confirmed zone, every refusal reason, trusted-event reference
    seen = []
    when = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    with proof_is(proof('Asia/Taipei'), seen):
        known = tdp.clock_for(FakeStore(), scope_at(when))
        f('lookup_uses_the_confirmed_zone_at_the_trusted_event_time',
          known.zone == 'Asia/Taipei' and seen and seen[0][0] == 't1' and abs((seen[0][1] - when).total_seconds()) < 1)
    reasons_fall_back = []
    for reason in ('TIMEZONE_REQUIRED', 'SETTINGS_TRANSITION_PENDING', 'SETTINGS_CHANGED_SINCE_EVENT', 'SETTINGS_PROOF_INVALID'):
        with proof_is(reason):
            reasons_fall_back.append(tdp.clock_for(FakeStore(), scope_at(when)).format(NOW) == '2026/12/19 09:00 UTC')
    f('no_trustworthy_proof_falls_back_to_labelled_utc', all(reasons_fall_back))
    with proof_is(proof('Asia/Taipei')):
        f('a_bad_event_key_or_broken_store_never_raises_and_falls_back',
          tdp.clock_for(FakeStore(), SimpleNamespace(team_id='t1', event_key='x')).zone is None
          and tdp.clock_at(SimpleNamespace(now=lambda: NOW), 't1', NOW).zone is None)

    # ---- sealed proposal preview: historic text byte-identical, new text pinned (zone changes cannot alter it)
    historic = tf.render_proposal_preview(REVISION)
    old_text = tf._legacy_preview(REVISION)
    taipei_text = tf.render_proposal_preview(REVISION, DisplayClock.pinned('Asia/Taipei'))
    f('historic_proposal_preview_text_is_unchanged',
      '期限：2026-12-19T09:00:00.000Z（UTC）\n' in historic and '期限：2026-12-19T09:00:00.000Z（UTC）\n' in old_text and historic != old_text)
    f('new_proposal_preview_shows_pinned_local_time',
      '期限：2026/12/19 17:00\n' in taipei_text and 'T09:00' not in taipei_text and '（UTC）' not in taipei_text)
    f('pinned_preview_reproduces_after_a_team_zone_change',
      tf.render_proposal_preview(REVISION, DisplayClock.pinned('Asia/Taipei')) == taipei_text
      and tf.render_proposal_preview(REVISION, DisplayClock.pinned('Asia/Tokyo')) != taipei_text
      and tf.render_proposal_preview(REVISION, DisplayClock.pinned(None)).count('2026/12/19 09:00 UTC') == 1)
    f('missing_due_stays_pending_text', '期限：待補' in tf.render_proposal_preview(
        {**REVISION, 'after': {**REVISION['after'], 'proposed_due_at': None}}, TAIPEI))
    seal_source = inspect.getsource(tf)
    f('proposal_seal_pins_the_zone_and_old_records_keep_old_renderings',
      "record['display_zone'] = clock.zone" in seal_source and "if 'display_zone' in record" in seal_source
      and 'render_proposal_preview(revision), _legacy_preview(revision)' in seal_source)

    # ---- progress ETA preview: old byte-identical, new pinned, v4/v5 without ETA never change
    f('progress_preview_without_pin_keeps_the_exact_raw_eta',
      all('預估完成：2026-12-19T17:30:00.000Z\n' in render_preview(PROGRESS_ROW, PROGRESS[v], format_version=v, task_title='登入頁')
          for v in (4, 5)))
    pinned_texts = {v: render_preview(PROGRESS_ROW, PROGRESS[v], format_version=v, task_title='登入頁', clock=TAIPEI) for v in (4, 5)}
    f('progress_preview_with_pin_shows_local_eta_and_keeps_policy_text',
      all('預估完成：2026/12/20 01:30\n' in t and 'T17:30' not in t for t in pinned_texts.values())
      and '分享對象：目前組長' in pinned_texts[4] and '誰能看到：' in pinned_texts[5])
    f('progress_preview_without_eta_is_identical_with_or_without_a_pin',
      all(render_preview(PROGRESS_ROW, PROGRESS_NO_ETA[v], format_version=v, task_title='登入頁')
          == render_preview(PROGRESS_ROW, PROGRESS_NO_ETA[v], format_version=v, task_title='登入頁', clock=TAIPEI) for v in (4, 5)))

    # ---- format 6: the approved single template; due and ETA local in the sealed zone, blockers/ETA/channels never hidden
    v6_facts = {'channels': ['701', '702'], 'due_at': '2026-12-19T09:00:00.000Z'}
    v6 = render_preview(PROGRESS_ROW, PROGRESS[5], format_version=6, task_title='登入頁', clock=TAIPEI, facts=v6_facts)
    f('progress_preview_v6_is_the_approved_template_with_local_due_eta_and_every_channel',
      v6 == '\n'.join(['📝 **待確認：共享進度**', '', '工作：登入頁', '頻道：<#701> <#702>', '期限：2026/12/19 17:00', '狀態：進行中', '',
                       '**要分享的內容**', '進行中', '預估完成：2026/12/20 01:30', '', '草稿版本：3', '', '請核對以上內容，再按「確認此版本」。']))
    blocked_data = {**PROGRESS[5], 'data': {**DATA, 'status': 'blocked', 'blockers': '等設計稿'}}
    v6_blocked = render_preview(PROGRESS_ROW, blocked_data, format_version=6, task_title='<@1> **粗**', clock=TAIPEI, facts=v6_facts)
    f('progress_preview_v6_keeps_blockers_and_escapes_an_untrusted_title',
      '\n狀態：受阻\n' in v6_blocked and '\n阻礙：等設計稿\n預估完成：2026/12/20 01:30\n' in v6_blocked and '<@1>' not in v6_blocked
      and '\\*\\*粗\\*\\*' in v6_blocked and '`' not in v6_blocked)
    f('progress_preview_v6_refuses_a_legacy_destination_or_missing_facts_or_clock',
      all(_raises(lambda a=a: render_preview(PROGRESS_ROW, a[0], format_version=6, task_title='登入頁', clock=a[1], facts=a[2]))
          for a in ((PROGRESS[4], TAIPEI, v6_facts), (PROGRESS[5], None, v6_facts), (PROGRESS[5], TAIPEI, None),
                    (PROGRESS[5], TAIPEI, {'channels': ['x<'], 'due_at': None}))))

    # ---- deadline of the sealed semantic draft: ledger-pinned zone, legacy text only on request
    deadline_source = inspect.getsource(td._deadline_display)
    f('semantic_deadline_uses_the_ledger_pinned_zone_not_the_current_one',
      "DisplayClock.pinned(entry.record['settings']['timezone'])" in deadline_source and 'legacy' in deadline_source
      and "'%s（%s）'" in deadline_source and 'read_settings_proof' not in deadline_source and 'zone_at' not in deadline_source)
    f('in_flight_pre_p51_question_still_binds',
      'render_for(c, store, team, head, legacy=True)' in inspect.getsource(td.bind_question))

    # ---- settings button outcomes: companions only, raw fields untouched, applied version shown in its own zone
    raw = {'ok': True, 'state': 'applied', 'version': 4, 'effective_at': '2026-12-19T09:00:00.000Z'}
    blocked = {'ok': True, 'state': 'blocked', 'sealed_until': '2026-12-19T17:30:00.000Z', 'expires_at': '2026-12-19T18:00:00.000Z'}
    before_raw, before_blocked, seen = copy.deepcopy(raw), copy.deepcopy(blocked), []
    with proof_is(proof('Asia/Taipei'), seen):
        applied_view, blocked_view = tdp.settings_display(FakeStore(), 't1', raw), tdp.settings_display(FakeStore(), 't1', blocked)
    f('settings_display_adds_formatted_companions_and_leaves_raw_fields',
      applied_view == {'effective_at_display': '2026/12/19 17:00'}
      and blocked_view == {'sealed_until_display': '2026/12/20 01:30', 'expires_at_display': '2026/12/20 02:00'}
      and raw == before_raw and blocked == before_blocked)
    f('an_applied_version_is_proven_at_its_own_effective_instant',
      seen[0][1] == seen[0][2] == datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc))
    with proof_is('SETTINGS_PROOF_INVALID'):
        f('settings_display_without_a_proof_is_labelled_utc_and_absent_keys_are_skipped',
          tdp.settings_display(FakeStore(), 't1', {'state': 'blocked', 'expires_at': NOW}) == {'expires_at_display': '2026/12/19 09:00 UTC'}
          and tdp.settings_display(FakeStore(), 't1', {'state': 'blocked'}) == {}
          and tdp.settings_display(FakeStore(), 't1', {'state': 'applied', 'effective_at': 'bad'}) == {'effective_at_display': '（未設定）'})
    apply_source = (ROOT / 'meeting_ai' / 'apply_settings.py').read_text(encoding='utf-8')
    js = (ROOT / 'voice_bot' / 'src' / 'confirmation.js').read_text(encoding='utf-8')
    f('apply_entry_returns_raw_plus_display_fields_with_the_db_read_off_the_loop',
      apply_source.count('asyncio.to_thread(settings_display,store,team,done)') == 2 and 'settings_display(store,team,' not in apply_source
      and "'effective_at':resolved['effective_at']}" in apply_source)
    cli = (ROOT / 'team_storage' / 'cli.py').read_text(encoding='utf-8')
    f('confirmation_inspect_adds_display_for_applied_settings_only_via_the_shared_helper',
      "args.operation=='confirmation-inspect'" in cli and "value.get('state')=='applied'" in cli
      and 'value={**value,**settings_display(' in cli)
    f('button_text_never_prints_a_raw_instant',
      not any(token in js for token in ('${applied.effective_at}', '${applied.sealed_until}', '${applied.expires_at}',
                                        '${inspected.data.effective_at}'))
      and all(name in js for name in ('effective_at_display', 'sealed_until_display', 'expires_at_display')))

    # ---- raw data / semantics stay raw (P50 and the API are untouched)
    guidance = inspect.getsource(task_services._local_instant)
    f('trusted_now_for_the_model_keeps_its_offset_form', "isoformat(sep=' ', timespec='seconds')" in guidance)
    f('raw_deadline_normalisation_is_unchanged', ops.rfc3339('2026-12-19T17:00:00+08:00') == '2026-12-19T09:00:00.000Z')
    core = (ROOT / 'meeting_ai' / 'prompts' / 'core.md').read_text(encoding='utf-8')
    f('prompt_tells_the_model_to_quote_display_fields_and_not_convert_twice',
      '2026/12/19 17:00' in core and '*_display' in core and '二次轉換' in core and 'RFC 3339' in core)
    lookup = (ROOT / 'meeting_ai' / 'task_dm_lookup.py').read_text(encoding='utf-8')
    f('progress_read_adds_display_companions_beside_the_raw_fields',
      all(token in lookup for token in ("data['due_at_display']", "f'{k}_display'", "('estimated_completion_at', 'confirmed_at')"))
      and "data['due_at'] =" not in lookup)

    bad = [name for name, ok in facts.items() if not ok]
    for name, ok in facts.items():
        print(('PASS ' if ok else 'FAIL ') + name)
    print(f'{len(facts) - len(bad)}/{len(facts)} facts')
    return 1 if bad else 0


if __name__ == '__main__':
    raise SystemExit(main())
