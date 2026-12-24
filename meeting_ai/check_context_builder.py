"""Offline Context Builder + catalog follow-up walkthrough: temp DB, stub router, no network/keys.

Runs the real answer_dm -> ask_question path (and the shared ask_question for a channel-style
context) and prints only boolean facts, never private text. See docs/context-builder.md.
"""
import argparse, asyncio, json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import TeamStore
from team_storage.settings_glossary import FIELDS, ORDER, SUMMARIES
from team_storage.settings_query import STATUS_TEXT
from . import ask_channel, settings_help
from .ask_dm import answer_dm
from .native_stub import legacy_response
from .check_team_settings import acknowledge
from .conversation_context import build, MAX_MESSAGES, MAX_CHARS, TRUST
from .settings_runtime import settings_registry
from .tool_context import ToolContext

OVERVIEW = '團隊偏好設定共有 11 項'


class _Responses:
    """Stub model: returns the given routes in order and records what it was sent."""
    def __init__(self, routes): self.routes, self.inputs = list(routes), []
    async def create(self, **kwargs):
        self.inputs.append(kwargs)
        assert kwargs['tool_choice'] == 'auto' and 'text' not in kwargs      # native choice, no classification call
        route = self.routes.pop(0)  # an unexpected model call fails the scenario
        return legacy_response(route[0], route[1], route[2] if len(route) > 2 else 'none')


def _router(*routes):
    responses = _Responses(routes)
    client = SimpleNamespace(responses=responses)
    async def run(question, context, requester):
        return {**await ask_channel.ask_question(client, 'offline-router', question, context, requester=requester),
                '_model_id': 'offline-router'}
    return run, responses


async def _no_history(*_args, **_kwargs):
    raise AssertionError('project history must not be read')


class _Loader:
    def __init__(self, rows): self.rows, self.calls = rows, 0
    async def __call__(self, _provenance):
        self.calls += 1
        return self.rows


def builder_facts():
    rows = [{'role': 'user' if i % 2 == 0 else 'assistant', 'text': f'{i}' + 'x' * 2500, 'source_ids': ['S']} for i in range(30)]
    small = build([{**r, 'text': str(i)} for i, r in enumerate(rows)])
    big = build(rows)
    return {
        'builder_keeps_newest_12': len(small) == MAX_MESSAGES and small[-1]['text'] == '29',
        'builder_char_budget': sum(len(m['text']) for m in big) <= MAX_CHARS,
        'builder_no_leading_orphan_answer': big[0]['role'] == 'user' and small[0]['role'] == 'user',
        'builder_untrusted_only_fields': all(set(m) == {'role', 'kind', 'trust', 'text'} and m['trust'] == TRUST for m in small),
        'builder_drops_unknown_roles': build([{'role': 'system', 'text': 'x'}]) == [],
    }


async def shared_route_facts():
    facts = {}
    empty = _Loader([]); lazy = _Loader([])
    run_client = SimpleNamespace(responses=_Responses([('conversation_context', '')]))
    ctx = ToolContext(_no_history, load_conversation=lazy, preload_conversation=empty)
    out = await ask_channel.ask_question(run_client, 'offline', '那上一題呢', ctx, requester={'user_id': '30'})
    facts['memory_fetched_once_even_empty'] = out['ok'] and empty.calls == 1 and lazy.calls == 0 and len(run_client.responses.inputs) == 1
    bound = _Loader([{'role': 'user', 'text': 'Q'}])
    run_client = SimpleNamespace(responses=_Responses([('general', 'ok')]))
    ctx = ToolContext(_no_history, load_conversation=_Loader([]), preload_conversation=bound)
    await ask_channel.ask_question(run_client, 'offline', '2小時', ctx, requester={'user_id': '30', 'settings_reply': True})
    facts['bound_write_workflow_not_preloaded'] = bound.calls == 0
    # No hardcoded precheck: the MODEL chooses the native settings_help function; the backend renders the catalog text.
    run_client = SimpleNamespace(responses=_Responses([('general', '', {'help': {'mode': 'overview'}})]))
    out = await ask_channel.ask_question(run_client, 'offline', '所有設定項目', ToolContext(_no_history), requester={'user_id': '30'})
    facts['channel_overview_by_native_tool_backend_text'] = OVERVIEW in out['text'] and len(run_client.responses.inputs) == 1
    facts['channel_overview_no_number_invite'] = '第3項' not in out['text'] and 'offer' not in out['dialogue_outcome']
    run_client = SimpleNamespace(responses=_Responses([('general', '', {'help': {'mode': 'current'}})]))
    out = await ask_channel.ask_question(run_client, 'offline', '目前設定是什麼', ToolContext(_no_history), requester={'user_id': '30'})
    facts['saved_values_honest_limitation'] = out['text'] == settings_help.CURRENT_LIMITATION
    return facts


async def dm_facts(root):
    store = TeamStore(Path(root) / 'context.sqlite3'); store.configure_team('10', '30')
    def req(event, text, **kw):
        return {'guild_id': '10', 'member_id': '30', 'dm_channel_id': '500', 'bot_user_id': '99', 'event_key': 'message:' + event, 'question': text, **kw}
    async def turn(event, text, run, **kw):
        result = await answer_dm(store.path, req(event, text, **kw), runner=run)
        if not result.get('ok'): raise AssertionError(result.get('error_code'))
        acknowledge(store, result['delivery_id'], str(int(event) * 10))
        with store.connection() as c:
            out = c.execute('SELECT content FROM artifacts WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', (result['delivery_id'],)).fetchone()[0]
            record = json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?', ('dm-conversation-event:message:' + event,)).fetchone()[0])
        return out, record
    def business():
        with store.connection() as c:
            return (c.execute('SELECT count(*) FROM pending_actions').fetchone()[0], c.execute('SELECT count(*) FROM team_settings').fetchone()[0])
    facts = {}; before = business()
    # P50: every turn is the MODEL's structured settings_help choice (any wording/language); the backend only validates the
    # catalog keys and renders its own catalog text. The list-number/ordinal/「全部」 word lists no longer exist.
    def picks(act):
        return _router(('general', '', {'help': act}))
    run, calls = picks({'mode': 'overview'})
    text, record = await turn('101', 'show the catalog', run)
    facts['incident_numbered_overview'] = OVERVIEW in text and all(SUMMARIES[k] in text for k in ORDER) and record.get('act') == 'settings_overview'
    run, _ = picks({'mode': 'overview'})
    text, _ = await turn('102', 'all of them', run)
    facts['all_after_overview'] = OVERVIEW in text
    run, _ = picks({'mode': 'fields', 'fields': [ORDER[2]]})       # the model maps "item 3" of the delivered list to its canonical key
    text, record = await turn('103', 'number three', run)
    facts['number_drill_down'] = FIELDS[ORDER[2]]['meaning'] in text and record.get('act') == 'settings_detail'
    run, _ = picks({'mode': 'overview'})
    text, _ = await turn('104', 'everything again', run)
    facts['back_to_list_after_detail'] = OVERVIEW in text
    run, _ = picks({'mode': 'fields', 'fields': ['delivery_windows']})
    text, _ = await turn('105', 'the eleventh', run)
    facts['chinese_number_drill_down'] = FIELDS['delivery_windows']['meaning'] in text
    facts['unknown_key_never_rendered'] = settings_help.normalize({'mode': 'fields', 'fields': ['x'], 'question_numbers': []}) is None
    run, _ = picks({'mode': 'current'})
    text, _ = await turn('106', 'what is currently saved', run)
    # P40: the formal leader's DM now gets the backend-read answer; with no confirmed settings it says so (never a guess, never a
    # field explanation). The honest limitation text stays for every context that may not read (see check_settings_query).
    facts['dm_saved_values_limitation'] = text == STATUS_TEXT['none'] and text != settings_help.CURRENT_LIMITATION
    hello, _ = _router(('general', 'PRIOR_ANSWER'))
    await turn('107', 'PRIOR_QUESTION', hello)
    run, seen = _router(('general', 'ok'))
    await turn('108', '全部', run)
    sent = json.loads(seen.inputs[0]['input'][0]['content'])
    facts['unrelated_turn_clears_offer'] = len(seen.inputs) == 1 and 'last_offer' not in sent['requester']['conversation_focus']
    facts['dm_context_separate_and_untrusted'] = (sent['question'] == '全部'
        and [m['text'] for m in sent['conversation_context']][-2:] == ['PRIOR_QUESTION', 'PRIOR_ANSWER']
        and all(m['trust'] == TRUST for m in sent['conversation_context']))
    run, seen = _router(('general', 'ok'))
    await turn('109', '全部', run, dm_channel_id='501')
    other = json.loads(seen.inputs[0]['input'][0]['content'])
    facts['other_dm_isolated'] = 'conversation_context' not in other and 'last_offer' not in other['requester']['conversation_focus']
    facts['zero_business_mutation'] = business() == before
    return facts


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    _, ready = settings_registry()
    if not ready:
        print(json.dumps({'ok': False, 'error_code': 'TOOLS_NOT_INSTALLED'})); return 2
    facts = builder_facts()
    facts.update(asyncio.run(shared_route_facts()))
    with TemporaryDirectory(prefix='context-builder-') as root:
        facts.update(asyncio.run(dm_facts(root)))
    print(json.dumps({'ok': all(facts.values()), 'checks': facts})); return 0 if all(facts.values()) else 1


if __name__ == '__main__': raise SystemExit(main())
