"""Offline P38-C settings lifecycle walkthrough: temp DB, controlled clock, fake router/parser.

Real answer_dm path: start -> ACK -> help -> time advance -> actual cleanup -> expired
answer (notice, not applied) -> explicit 回到設定 -> new preview ACK -> typed multi-field
answer -> native confirmation -> exactly one formal version. Also an already-cleared
legacy draft. No network, keys, Discord or live DB; prints boolean facts only.
"""
import argparse, asyncio, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import TeamStore, StorageError
from team_storage.confirmation import act_confirmation, inspect_confirmation
from . import ask_channel
from .apply_settings import apply_from_confirmation
from .ask_dm import answer_dm, EXPIRED_NOTICES, RESUMED_TEXT
from .check_team_settings import acknowledge
from .settings_contract import SettingsPatch
from .settings_runtime import settings_registry
from .tools import execute_tool_result
from .native_stub import legacy_response

START = {'timezone': 'Asia/Taipei', 'remind_before_minutes': [60], 'max_followups': 0, 'leader_report_mode': 'event',
         'leader_report_events': ['no_response', 'contact_failed'], 'no_response_report_after_minutes': 240}
WINDOWS = [{'weekdays': list(range(7)), 'start': '00:00', 'end': '24:00'}]


class _Clock:
    def __init__(self): self.offset = timedelta()
    def __call__(self): return datetime.now(timezone.utc) + self.offset


def _router(*routes):
    calls = []
    class Responses:
        async def create(self, **_):
            calls.append(1); route, answer, *rest = routes[len(calls) - 1]
            return legacy_response(route, answer, rest[0] if rest else 'none')
    client = SimpleNamespace(responses=Responses())
    async def run(question, context, requester):
        return {**await ask_channel.ask_question(client, 'offline-router', question, context, requester=requester), '_model_id': 'offline-router'}
    return run, calls


async def _draft(question, context, requester):
    out = await execute_tool_result('draft_team_settings', '{}', context)
    return {'ok': out.status != 'error', 'text': 'replaced', 'used_channel_history': False, **({'error_code': out.error_code} if out.status == 'error' else {})}


async def _parser(text, baseline):
    values = {'start': START, 'windows': {'delivery_windows': WINDOWS},
              # P50: the (scripted) MODEL's structured extraction of a free-form answer; the backend parses no wording
              'two-hours-nine-pm': {'contact_failed_after_minutes': 120, 'daily_summary_time': '21:00'}}[text]
    return SettingsPatch.model_validate(values), {'model_id': 'offline', 'parser_version': 'offline'}


async def _never(*_a, **_k): raise AssertionError('no model call expected')


async def scenario(root, clock):
    store = TeamStore(Path(root) / 'lifecycle.sqlite3'); store.configure_team('10', '30')
    async def turn(event, text, run=_never, parse=_never, **extra):
        result = await answer_dm(store.path, {'guild_id': '10', 'member_id': '30', 'dm_channel_id': '500', 'bot_user_id': '99',
                                              'event_key': 'message:' + event, 'question': text, **extra}, runner=run, settings_parser=parse)
        if not result.get('ok'): raise AssertionError(result.get('error_code'))
        n = int(event) * 10; acknowledge(store, result['delivery_id'], str(n))
        for i, did in enumerate(result.get('workflow_delivery_ids', [])): acknowledge(store, did, str(n + i + 1))
        with store.connection() as c:
            text_out = c.execute('SELECT content FROM artifacts WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', (result['delivery_id'],)).fetchone()[0]
        return result, text_out
    def pending():
        with store.connection() as c:
            return [dict(r) for r in c.execute('SELECT id,state,immutable_payload FROM pending_actions ORDER BY rowid')]
    def formal():
        with store.connection() as c: return c.execute('SELECT count(*) FROM team_settings').fetchone()[0]
    facts = {}
    await turn('100', 'start', _draft, _parser)
    run, calls = _router(('unsupported', '', {'help': {'mode': 'fields', 'fields': ['contact_failed_after_minutes']}}))
    await turn('101', 'what does the contact-failed item mean', run)
    facts['help_rendered_by_backend_from_model_selection'] = len(calls) == 1
    saved = pending()[0]['immutable_payload']
    clock.offset += timedelta(minutes=61); store.cleanup_expired()
    facts['structured_draft_survives_confirmation_expiry'] = pending()[0]['immutable_payload'] == saved
    clock.offset += timedelta(hours=24); store.cleanup_expired()
    with store.connection() as c:
        facts['private_excerpt_ttl_unchanged'] = c.execute('SELECT count(*) FROM command_evidence WHERE evidence_excerpt IS NOT NULL').fetchone()[0] == 0
        facts['candidate_ledger_ttl_unchanged'] = c.execute("SELECT count(*) FROM operation_requests WHERE tool_name='settings_candidate_v1' AND result_json IS NOT NULL").fetchone()[0] == 0
        old_preview = c.execute("SELECT artifact_id FROM deliveries WHERE provider_message_id='1001'").fetchone()[0]
    # an answer given as a Reply to the expired preview: no draft tool exists for it, the model only talks, the backend receipt is appended
    run, calls = _router(('general', 'noted'))
    _, text = await turn('102', 'two hours / every day 9pm', run, reply_to_message_id='1001')
    facts['expired_answer_notice_not_applied'] = (text.endswith(EXPIRED_NOTICES['resumable']) and len(pending()) == 1 and formal() == 0)
    try:
        inspect_confirmation(store, {'guild_id': '10', 'actor_id': '30', 'artifact_id': old_preview, 'message_id': '1001'}); dead = False
    except StorageError: dead = True
    facts['old_button_dead_with_payload_present'] = dead and pending()[0]['immutable_payload'] == saved
    run, calls = _router(('general', '', {'control': 'resume'}))      # the MODEL's structured resume; backend validates + executes
    _, text = await turn('103', 'go back to the settings draft', run)
    rows = pending()
    facts['explicit_resume_new_pending_old_superseded'] = (text == RESUMED_TEXT and [r['state'] for r in rows] == ['superseded', 'needs_clarification']
        and json.loads(rows[1]['immutable_payload'])['data'] == START)
    await turn('104', 'two-hours-nine-pm', _draft, _parser)
    data = json.loads(pending()[-1]['immutable_payload'])['data']
    facts['model_extracted_multi_field_bound_to_draft'] = data == {**START, 'contact_failed_after_minutes': 120, 'daily_summary_time': '21:00'}
    final, _ = await turn('105', 'windows', _draft, _parser)
    with store.connection() as c:
        artifact = c.execute('SELECT artifact_id FROM deliveries WHERE id=?', (final['workflow_delivery_ids'][0],)).fetchone()[0]
    base = {'guild_id': '10', 'actor_id': '30', 'artifact_id': artifact, 'message_id': '1051'}
    facts['no_formal_write_before_native_confirmation'] = formal() == 0
    meta = inspect_confirmation(store, base)
    act_confirmation(store, {**base, 'event_id': '7000', 'action': 'yes', 'binding': meta['binding'], 'authorized_source_ids': []})
    applied = await apply_from_confirmation(store.path, {**base, 'event_id': '7000'})
    facts['native_confirmation_exactly_one_version'] = applied.get('state') == 'applied' and formal() == 1
    # Already-cleared legacy structured content: honest, no reconstruction.
    legacy = TeamStore(Path(root) / 'legacy.sqlite3'); legacy.configure_team('10', '30')
    store = legacy
    await turn('100', 'start', _draft, _parser)
    with legacy.connection(write=True) as c:
        c.execute("UPDATE pending_actions SET expires_at='2000-01-01T00:00:00.000Z',immutable_payload=NULL,redacted_at=?", (legacy.now(),))
    run, _c = _router(('general', '', {'control': 'resume'}))
    _, text = await turn('101', 'resume please', run, reply_to_message_id='1001')
    run, _c = _router(('general', '', {'control': 'resume'}))
    _, again = await turn('102', 'resume please', run, reply_to_message_id='1001')
    # implicit (NO Reply) turns while the focus is expired_unavailable: the model sees the state and may choose the control,
    # whose backend receipt is truthful; an unrelated answer gets no appended notice (and no wording is judged by the backend)
    run, _c = _router(('general', '', {'control': 'resume'}))
    _, implicit = await turn('103', 'an answer for the old draft', run)
    run, _c = _router(('general', 'just chatting'))
    _, qa = await turn('104', 'something unrelated', run)
    facts['implicit_unavailable_receipt_from_model_choice'] = implicit == EXPIRED_NOTICES['unavailable'] and len(pending()) == 1
    facts['unrelated_qa_gets_no_expired_notice'] = EXPIRED_NOTICES['unavailable'] not in qa
    facts['legacy_cleared_draft_unavailable'] = text == again == EXPIRED_NOTICES['unavailable'] and len(pending()) == 1
    return facts


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    _, ready = settings_registry()
    if not ready:
        print(json.dumps({'ok': False, 'error_code': 'TOOLS_NOT_INSTALLED'})); return 2
    clock = _Clock(); defaults = TeamStore.__init__.__kwdefaults__; previous = defaults['clock']
    defaults['clock'] = clock
    try:
        with TemporaryDirectory(prefix='settings-lifecycle-') as root:
            facts = asyncio.run(scenario(root, clock))
    finally:
        defaults['clock'] = previous
    print(json.dumps({'ok': all(facts.values()), 'checks': facts})); return 0 if all(facts.values()) else 1


if __name__ == '__main__': raise SystemExit(main())
