"""P50 offline regression for the DM / settings / generic Q&A surface: the MODEL owns all natural-language interpretation.

    python -m meeting_ai.check_p50_dm

Temp DB, scripted model (native tool choices), injected settings parser; no network/keys/Discord. Prints boolean facts only.
Invariants kept: signed buttons only confirm, trusted state (Reply/delivery/version/freshness) selects drafts, backend text
receipts, injected runner boundary. Invariants new: no phrase/word-list control exists; pause/resume/pending-review/help are
structured tool choices that the backend validates and executes.
"""
import argparse, asyncio, inspect, json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import TeamStore, conversation_focus as turns, focus_policy as fp, settings_glossary as glossary
from . import ask_channel, ask_dm, settings_help, settings_parser
from .ask_dm import answer_dm, NO_DRAFT_TEXT
from .check_settings_dialogue import _draft, _start_parser, _router
from .check_team_settings import acknowledge
from .native_stub import legacy_response, function_call
from .settings_runtime import settings_registry


def static_facts():
    src = inspect.getsource(ask_dm) + inspect.getsource(ask_channel)
    return {
        'no_pause_resume_word_sets': not hasattr(turns, 'RESUME_WORDS') and not hasattr(turns, 'PAUSE_WORDS') and not hasattr(fp, 'PAUSE_CONTROLS'),
        'no_default_phrase_control': not hasattr(fp, 'control'),
        'no_typed_value_parser': not hasattr(settings_parser, 'contextual_short_patch') and not hasattr(settings_parser, 'TIMEZONE_WORDS'),
        'no_help_sentence_parser': not hasattr(settings_help, 'parse') and not hasattr(glossary, 'HELP_MARKERS') and not hasattr(glossary, 'EDIT_WORDS'),
        'no_answer_regex': '_WRITE_CLAIM' not in src and '_no_write_claim' not in src and 'settings_help.parse' not in src,
        'help_selection_is_strict': (settings_help.normalize({'mode': 'fields', 'fields': ['timezone'], 'question_numbers': [1]}) is not None
                                     and settings_help.normalize({'mode': 'fields', 'fields': ['nope'], 'question_numbers': []}) is None
                                     and settings_help.normalize({'mode': 'free', 'fields': [], 'question_numbers': []}) is None
                                     and settings_help.normalize('timezone?') is None),
        'invalid_selection_only_clarifies': settings_help.render({'mode': 'fields', 'fields': ['nope'], 'question_numbers': []})[1]['kind'] == 'settings_clarify',
    }


async def scenario(root):
    store = TeamStore(Path(root) / 'p50.sqlite3'); store.configure_team('10', '30')
    def req(event, text, **kw):
        return {'guild_id': '10', 'member_id': '30', 'dm_channel_id': '500', 'bot_user_id': '99', 'event_key': 'message:' + event, 'question': text, **kw}
    async def turn(event, text, run, parse=None, **kw):
        result = await answer_dm(store.path, req(event, text, **kw), runner=run, settings_parser=parse)
        if not result.get('ok'): raise AssertionError(result.get('error_code'))
        n = int(event) * 10; acknowledge(store, result['delivery_id'], str(n))
        for i, did in enumerate(result.get('workflow_delivery_ids', [])): acknowledge(store, did, str(n + i + 1))
        with store.connection() as c:
            out = c.execute('SELECT content FROM artifacts WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', (result['delivery_id'],)).fetchone()[0]
            record = json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?', ('dm-conversation-event:message:' + event,)).fetchone()[0])
        return result, out, record
    def business():
        with store.connection() as c:
            return (c.execute('SELECT count(*) FROM pending_actions').fetchone()[0], c.execute('SELECT count(*) FROM team_settings').fetchone()[0])
    facts = {}
    await turn('100', 'start', _draft, _start_parser)
    base = business()

    # 1. the OLD pause wording typed as plain text is just a message now (the model answered in text, no tool)
    run, _ = _router(('general', 'ok'))
    _, _, rec = await turn('101', '暫停設定', run)
    facts['old_pause_wording_is_not_a_control'] = rec['kind'] == 'switch'

    # restart a clean active draft state for the next steps (a Reply selects the draft explicitly and resumes focus)
    preview = '1001'        # turn 100's workflow (preview) delivery; the later text replies are not previews
    calls = []
    async def counted(question, context, requester):
        calls.append(requester.get('settings_reply'))
        return await _draft(question, context, requester)
    async def parse_two_hours(text, baseline):
        from .settings_contract import SettingsPatch
        return SettingsPatch.model_validate({'contact_failed_after_minutes': 120}), {'model_id': 'offline', 'parser_version': 'offline'}
    # 2. a short typed answer to a verified draft question is NEVER parsed by the backend: it always reaches the model path
    await turn('102', '2小時', counted, parse_two_hours, reply_to_message_id=preview)
    facts['typed_answer_reaches_model_path'] = calls == [True]

    # 3. the model chooses conversation_control(pause); the backend executes it and records the trusted signal
    run, _ = _router(('general', '', {'control': 'pause'}))
    res, text, rec = await turn('103', 'hold on with the settings', run)
    facts['model_pause_executed'] = rec['kind'] == 'control_pause' and rec['paused'] is True and 'review_pending' not in res

    # 4. paused: a short answer without a Reply never rebinds to the draft; the model may RESUME and the backend re-verifies
    run, _ = _router(('general', '', {'control': 'resume'}))
    res, text, rec = await turn('104', 'ok continue the draft', run)
    facts['model_resume_requeues_same_draft'] = (rec['kind'] == 'control_resume' and rec['paused'] is False
                                                 and bool(res.get('workflow_delivery_ids')) and rec['topic'] == 'settings')

    # 5. nothing above ever wrote a formal setting (only signed buttons can confirm)
    facts['no_formal_settings_written'] = business()[1] == 0

    # 6. pending review is a structured request for the trusted Node listing; nothing is confirmed here
    run, _ = _router(('general', '', {'control': 'list_pending'}))
    res, text, rec = await turn('107', 'what is waiting for me', run)
    facts['pending_review_flag_from_model_tool'] = res.get('review_pending') is True and business()[1] == 0
    run, _ = _router(('general', 'just chatting'))
    res, _, _ = await turn('108', '待確認', run)
    facts['pending_wording_alone_never_requests_listing'] = 'review_pending' not in res

    # 7. an invalid control action (not in the enum) is refused as "not applied", never executed
    bad = SimpleNamespace(responses=SimpleNamespace(create=None))
    async def create(**kw):
        items = kw['input'] if isinstance(kw['input'], list) else []
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return SimpleNamespace(status='completed', output=[], output_text='nothing applied')
        return function_call('conversation_control', {'action': ['pause']})       # malformed (array) action: validated to "not applied"
    bad.responses.create = create
    async def bad_run(question, context, requester):
        return {**await ask_channel.ask_question(bad, 'offline', question, context, requester=requester), '_model_id': 'offline'}
    pending_before = business()
    res, _, rec = await turn('109', 'x', bad_run)
    facts['invalid_control_action_not_executed'] = business() == pending_before and rec['kind'] != 'control_pause'
    return facts


async def loop_facts():
    """Real tool loop: conversation_control changes state, so it is declared a first-only WRITE; after any other tool ran in the
    same turn the loop refuses it and the trusted hook is never reached."""
    from .check_context_builder import _Loader, _no_history
    from .native_stub import text
    from .tool_context import ToolContext
    calls = []
    async def hook(action):
        calls.append(action); return 'executed'
    ctx = ToolContext(_no_history, load_conversation=_Loader([]), conversation_control=hook)
    tools = ask_channel._local_tools(ctx, {}, 'q', 'm', None, False)
    declared = tools['conversation_control']
    step = [0]
    async def create(**kw):
        step[0] += 1
        if step[0] == 1: return function_call('conversation_context', {})
        if step[0] == 2: return function_call('conversation_control', {'action': 'resume'}, call_id='native_2')
        return text('nothing was applied')
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    out = await ask_channel.ask_question(client, 'offline', 'q', ToolContext(_no_history, load_conversation=_Loader([]), conversation_control=hook),
                                         requester={'user_id': '30'})
    return {'control_declared_first_only_write': declared.first_only and declared.effect == 'write',
            'read_then_resume_is_refused_in_the_real_loop': out.get('ok') is True and calls == [] and step[0] == 3,
            'control_alone_executes': (await _control_alone(hook, calls)) == ['pause']}


async def _control_alone(hook, calls):
    from .native_stub import text
    from .tool_context import ToolContext
    from .check_context_builder import _Loader, _no_history
    calls.clear()
    async def create(**kw):
        items = kw['input'] if isinstance(kw['input'], list) else []
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items): return text('ok')
        return function_call('conversation_control', {'action': 'pause'})
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    await ask_channel.ask_question(client, 'offline', 'q', ToolContext(_no_history, load_conversation=_Loader([]), conversation_control=hook),
                                   requester={'user_id': '30'})
    return list(calls)


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    _, ready = settings_registry()
    if not ready:
        print(json.dumps({'ok': False, 'error_code': 'TOOLS_NOT_INSTALLED'})); return 2
    facts = static_facts()
    facts.update(asyncio.run(loop_facts()))
    with TemporaryDirectory(prefix='p50-dm-') as root:
        facts.update(asyncio.run(scenario(root)))
    print(json.dumps({'ok': all(facts.values()), 'checks': facts})); return 0 if all(facts.values()) else 1


if __name__ == '__main__': raise SystemExit(main())
