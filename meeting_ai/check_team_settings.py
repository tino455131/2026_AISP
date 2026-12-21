"""Offline P13-A walkthrough; --fixtures supplies temporary tools, never installs them."""
import argparse,asyncio,json,sys,uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from team_storage import TeamStore
from team_storage.confirmation import inspect_confirmation,act_confirmation
from .ask_dm import answer_dm
from .apply_settings import apply_from_confirmation
from .settings_contract import SettingsPatch
from .settings_runtime import settings_registry
from .tools import execute_tool_result

EXAMPLE_SETTINGS={'timezone':'Asia/Taipei','remind_before_minutes':[60],'max_followups':0,
    'leader_report_mode':'event','leader_report_events':[],'daily_summary_time':'18:00',
    'delivery_windows':[{'weekdays':list(range(7)),'start':'00:00','end':'24:00'}]}

def fixture_package(root):
    name='settings_fixture_'+uuid.uuid4().hex;folder=Path(root)/name;folder.mkdir();(folder/'__init__.py').write_text('',encoding='utf-8')
    for tool,service,args in [('draft_team_settings','team_settings_draft','ToolArguments'),('apply_team_settings','team_settings_apply','ApplyTeamSettingsArgs')]:
        (folder/(tool+'.py')).write_text(f'''from meeting_ai.tool_contract import Tool,ToolArguments,ToolModule
from meeting_ai.settings_contract import ApplyTeamSettingsArgs
async def handle(context,args):
    return await context.invoke_service('{service}',args.model_dump())
TOOL=ToolModule('{tool}',Tool('Synthetic settings fixture only',{args},handle,
    effect='write',retry_safe=True,requires=(('{service}',1),),modes={{'direct','ptc'}}))
''',encoding='utf-8')
    sys.path.insert(0,str(root));return name

def acknowledge(store,delivery_id,message_id):
    claim=store.claim_delivery(delivery_id)
    if not claim:raise AssertionError('Expected queued example delivery')
    store.start_delivery_attempt(claim['id'],claim['lease_token']);store.finish_delivery(claim['id'],claim['lease_token'],message_id=message_id)
    return claim

async def example(root,package):
    store=TeamStore(Path(root)/'example.sqlite3');store.configure_team('10','30')
    async def parser(text,baseline):
        values={'timezone':'Asia/Taipei'} if text=='partial' else dict(EXAMPLE_SETTINGS)
        if text=='amend':values.pop('timezone')
        return SettingsPatch.model_validate(values),{'model_id':'fake-no-network','parser_version':'example-v1'}
    outcomes=[]
    async def runner(question,context,requester):
        outcome=await execute_tool_result('draft_team_settings','{}',context);outcomes.append(outcome)
        return {'ok':outcome.status!='error','text':'MODEL_FALSE_SUCCESS','used_channel_history':False,
                **({'error_code':outcome.error_code} if outcome.status=='error' else {})}
    def req(event,text):return {'guild_id':'10','member_id':'30','dm_channel_id':'500','bot_user_id':'99','event_key':'message:'+event,'question':text}
    first=await answer_dm(store.path,req('100','partial'),runner=runner,settings_package=package,settings_parser=parser)
    if not first.get('ok'):raise AssertionError(first)
    facts={'missing_fields_do_not_apply':outcomes[-1].status=='needs_clarification'}
    acknowledge(store,first['delivery_id'],'600');p1=acknowledge(store,first['workflow_delivery_ids'][0],'601')
    with store.connection() as c:
        first_pending=json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?',('workflow-delivery:'+p1['id'],)).fetchone()[0])['pending_action_id']
        facts['backend_status_not_model_success']='MODEL_FALSE_SUCCESS' not in c.execute('SELECT content FROM artifacts WHERE id=?',(c.execute('SELECT artifact_id FROM deliveries WHERE id=?',(first['delivery_id'],)).fetchone()[0],)).fetchone()[0]
    follow={**req('101','amend'),'reply_to_message_id':'601'}
    second=await answer_dm(store.path,follow,runner=runner,settings_package=package,settings_parser=parser)
    if not second.get('ok'):raise AssertionError(second)
    facts['complete_draft_waits_for_confirmation']=outcomes[-1].status=='awaiting_confirmation'
    with store.connection() as c:
        facts['old_draft_superseded']=c.execute('SELECT state FROM pending_actions WHERE id=?',(first_pending,)).fetchone()[0]=='superseded'
        facts['unconfirmed_zero_versions']=c.execute('SELECT count(*) FROM team_settings').fetchone()[0]==0
    acknowledge(store,second['delivery_id'],'602');p2=acknowledge(store,second['workflow_delivery_ids'][0],'603')
    with store.connection() as c:artifact=c.execute('SELECT artifact_id FROM deliveries WHERE id=?',(p2['id'],)).fetchone()[0]
    base={'guild_id':'10','actor_id':'30','artifact_id':artifact,'message_id':'603'}
    inspected=inspect_confirmation(store,base)
    ce=act_confirmation(store,{**base,'event_id':'700','action':'yes','binding':inspected['binding'],'authorized_source_ids':[]})
    registry,ready=settings_registry(package);facts['pair_loads']=ready
    actual=await apply_from_confirmation(store.path,{**base,'event_id':'700'},registry=registry)
    if not actual.get('ok'):raise AssertionError(actual)
    facts['native_confirmed_workflow_applies']=actual['state']=='applied' and actual['version']==1
    again=await apply_from_confirmation(store.path,{**base,'event_id':'701'},registry=registry)
    facts['new_click_reuses_old_confirmation']=again==actual
    # P51 (real DB): raw effective_at stays, the display companion is the confirmed Asia/Taipei local time, on apply AND on inspect
    from datetime import datetime
    from zoneinfo import ZoneInfo
    want=datetime.fromisoformat(actual['effective_at'].replace('Z','+00:00')).astimezone(ZoneInfo('Asia/Taipei')).strftime('%Y/%m/%d %H:%M')
    facts['applied_effective_at_display_is_team_local_and_raw_is_kept']=(actual['effective_at_display']==want and 'T' in actual['effective_at']
        and 'UTC' not in actual['effective_at_display'] and again['effective_at_display']==want)
    from team_storage.time_display import settings_display
    from team_storage.common import identity
    shown=inspect_confirmation(store,base)
    facts['inspect_of_applied_settings_carries_the_display_through_the_cli_helper']=(
        shown.get('state')=='applied' and shown.get('effective_at')==actual['effective_at']
        and settings_display(store,identity('guild','10'),shown)=={'effective_at_display':want})
    with store.connection() as c:
        row=c.execute('SELECT * FROM team_settings').fetchone()
        facts['one_settings_version']=c.execute('SELECT count(*) FROM team_settings').fetchone()[0]==1
        facts['no_unselected_contact_failed']='contact_failed' not in json.loads(row['leader_report_events']) and row['contact_failed_after_minutes'] is None
        facts['no_schema_migration']=c.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0]==10
        facts['input_archive_kept']=c.execute("SELECT count(*) FROM conversation_messages WHERE role='user'").fetchone()[0]==2
    replay=await answer_dm(store.path,follow,runner=runner,settings_package=package,settings_parser=parser)
    facts['dm_replay_not_a_new_draft']=replay.get('delivery_id')==second['delivery_id']
    store.configure_team('10','31')
    denied=await apply_from_confirmation(store.path,{**base,'event_id':'702'},registry=registry)
    facts['former_leader_replay_denied']=not denied.get('ok') and denied.get('error_code')=='ROLE_REQUIRED'
    return facts

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--fixtures',action='store_true');args=parser.parse_args()
    with TemporaryDirectory(prefix='team-settings-') as root:
        package=fixture_package(root) if args.fixtures else 'meeting_ai.team_tools'
        registry,ready=settings_registry(package)
        if not ready:
            print(json.dumps({'ok':False,'error_code':'TOOLS_NOT_INSTALLED','fixture_mode':False,
                'installed':sorted(set(registry.tools)-{'get_current_channel_history'})}));return 2
        facts=asyncio.run(example(root,package))
        if args.fixtures:sys.path.remove(root)
    print(json.dumps({'ok':all(facts.values()),'fixture_mode':args.fixtures,'checks':facts}));return 0 if all(facts.values()) else 1

if __name__=='__main__':raise SystemExit(main())
