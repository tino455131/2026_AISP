"""Offline settings-dialogue walkthrough: temp DB, fake router client, no network/keys.

Runs the real answer_dm -> ask_question router/help -> saved QA -> next value path
for the reported conversation and prints only boolean facts (no private text).
"""
import argparse, asyncio, json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import TeamStore
from team_storage.settings_glossary import FIELDS
from team_storage.settings_presentation import LABELS
from . import ask_channel, settings_help
from .ask_dm import answer_dm
from .check_team_settings import acknowledge
from .settings_contract import SettingsPatch
from .settings_runtime import settings_registry
from .tools import execute_tool_result
from .native_stub import legacy_response

SNAPSHOT = {'timezone': 'Asia/Taipei', 'remind_before_minutes': [60], 'max_followups': 0, 'leader_report_mode': 'event',
            'leader_report_events': ['no_response', 'contact_failed'], 'no_response_report_after_minutes': 240}


class _Responses:
    def __init__(self, routes): self.routes, self.calls = list(routes), 0
    async def create(self, **_):
        self.calls += 1
        route, answer, *rest = self.routes.pop(0)
        return legacy_response(route, answer, rest[0] if rest else 'none')


def _router(*routes):
    client = SimpleNamespace(responses=_Responses(routes))
    async def run(question, context, requester):
        return {**await ask_channel.ask_question(client, 'offline-router', question, context, requester=requester), '_model_id': 'offline-router'}
    return run, client.responses


async def _draft(question, context, requester):
    out = await execute_tool_result('draft_team_settings', '{}', context)
    return {'ok': out.status != 'error', 'text': 'replaced', 'used_channel_history': False, **({'error_code': out.error_code} if out.status == 'error' else {})}


async def _start_parser(text, baseline):
    return SettingsPatch.model_validate(SNAPSHOT), {'model_id': 'offline', 'parser_version': 'offline'}


async def scenario(root):
    store = TeamStore(Path(root) / 'dialogue.sqlite3'); store.configure_team('10', '30')
    def req(event, text, **kw):
        return {'guild_id': '10', 'member_id': '30', 'dm_channel_id': '500', 'bot_user_id': '99', 'event_key': 'message:' + event, 'question': text, **kw}
    async def turn(event, text, run, parse=None, **kw):
        result = await answer_dm(store.path, req(event, text, **kw), runner=run, settings_parser=parse)
        if not result.get('ok'): raise AssertionError(result.get('error_code'))
        n = int(event) * 10; acknowledge(store, result['delivery_id'], str(n))
        for i, did in enumerate(result.get('workflow_delivery_ids', [])): acknowledge(store, did, str(n + i + 1))
        with store.connection() as c:
            text_out = c.execute('SELECT content FROM artifacts WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', (result['delivery_id'],)).fetchone()[0]
            record = json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?', ('dm-conversation-event:message:' + event,)).fetchone()[0])
        return text_out, record
    def business():
        with store.connection() as c:
            return ([tuple(r) for r in c.execute('SELECT id,version,state,immutable_payload FROM pending_actions ORDER BY rowid')],
                    c.execute('SELECT count(*) FROM team_settings').fetchone()[0])
    def payload():
        with store.connection() as c:
            return json.loads(c.execute('SELECT immutable_payload FROM pending_actions ORDER BY rowid DESC LIMIT 1').fetchone()[0])['data']
    facts = {}
    facts['catalog_covers_all_fields'] = set(FIELDS) == set(LABELS) and len(FIELDS) == 11
    # P50: the backend never parses the sentence; the (scripted) MODEL picks the catalog key / question number structurally.
    facts['backend_rejects_unknown_catalog_key'] = settings_help.normalize({'mode': 'fields', 'fields': ['not_a_key'], 'question_numbers': []}) is None
    facts['backend_rejects_free_text_selection'] = settings_help.normalize({'mode': 'fields', 'fields': [], 'question_numbers': [], 'text': 'x'}) is None
    await turn('100', 'start', _draft, _start_parser)
    before = business()
    contact = {'help': {'mode': 'fields', 'fields': ['contact_failed_after_minutes']}}
    run, calls = _router(('unsupported', '', contact))
    text, record = await turn('101', 'any wording in any language', run)
    facts['incident_explained_by_backend'] = FIELDS['contact_failed_after_minutes']['meaning'] in text and calls.calls == 1
    facts['help_kept_settings_focus'] = record['topic'] == 'settings'
    facts['help_zero_business_mutation'] = business() == before
    run, calls = _router(('unsupported', '', 'settings_help'))
    text, record = await turn('102', 'which one?', run)
    facts['ambiguous_reference_asks_which'] = record.get('act') == 'settings_which' and '第一題' in text
    run, calls = _router(('unsupported', '', {'help': {'mode': 'fields', 'question_numbers': [1]}}))
    text, record = await turn('103', 'the first', run)
    facts['ordinal_followup_resolves'] = FIELDS['contact_failed_after_minutes']['meaning'] in text and calls.calls == 1
    async def two_hours(text, baseline):      # the MODEL's structured extraction (scripted); the backend parses no wording
        return SettingsPatch.model_validate({'contact_failed_after_minutes': 120}), {'model_id': 'offline', 'parser_version': 'offline'}
    await turn('104', 'two hours', _draft, two_hours)
    data = payload()
    facts['two_hours_binds_contact_failed_only'] = data.get('contact_failed_after_minutes') == 120 and data.get('no_response_report_after_minutes') == 240
    facts['no_formal_settings_written'] = business()[1] == 0
    hello, _ = _router(('general', '你好'))
    await turn('105', '你好', hello)
    run, _ = _router(('general', 'model text ignored', contact))
    text, record = await turn('106', 'what does that mean', run)
    facts['paused_help_public_only_and_stays_paused'] = record['topic'] == 'general' and record['focus']['state'] == 'paused' and 'model text' not in text
    return facts


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    _, ready = settings_registry()
    if not ready:
        print(json.dumps({'ok': False, 'error_code': 'TOOLS_NOT_INSTALLED'})); return 2
    with TemporaryDirectory(prefix='settings-dialogue-') as root:
        facts = asyncio.run(scenario(root))
    print(json.dumps({'ok': all(facts.values()), 'checks': facts})); return 0 if all(facts.values()) else 1


if __name__ == '__main__': raise SystemExit(main())
