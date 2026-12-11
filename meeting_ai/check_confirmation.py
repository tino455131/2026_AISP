"""P12 native confirmation example: temporary DB and synthetic provider ACKs only."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
from team_storage import TeamStore,StorageError
from team_storage.evidence import ProjectSnapshot,PrivateCommandEvent,capture_private_command
from team_storage.tool_operations import user_scope
from team_storage.confirmation import inspect_confirmation,act_confirmation,confirmation_controls


def main():
    with TemporaryDirectory(prefix='team-confirm-') as root:
        s=TeamStore(Path(root)/'example.sqlite3');team=s.configure_team('10','30')
        scope=user_scope(s,guild_id='10',actor_id='30',event_key='message:100')
        def preview(p,message_id):
            d=s.queue_confirmation_preview(scope,p['id'],snapshot=ProjectSnapshot(team,private_owner_ids=('30',)))
            item=s.claim_delivery(d['delivery_id']);controls=confirmation_controls(s,item['id'],item['lease_token'])
            s.start_delivery_attempt(item['id'],item['lease_token']);s.finish_delivery(item['id'],item['lease_token'],message_id=message_id)
            base={'guild_id':'10','actor_id':'30','artifact_id':d['artifact_id'],'message_id':message_id}
            meta=inspect_confirmation(s,base)
            return {**base,'binding':meta['binding'],'authorized_source_ids':[r['id'] for r in meta['sources']]},controls
        proof=capture_private_command(s,PrivateCommandEvent('10','30','message:100','dm','private setting request'),purpose='team_settings')
        p=s.draft_action(team,'30','team_settings',{'timezone':'UTC'},private_evidence_ref=proof)
        req,_=preview(p,'600');req={**req,'event_id':'700','action':'yes'}
        result=act_confirmation(s,req)
        facts={'confirmed_version':result['state']=='confirmed','stable_event':result==act_confirmation(s,req)}
        with s.connection() as c:
            facts['no_business_apply']=sum(c.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('team_settings','tasks','progress_updates'))==0
        p=s.draft_action(team,'30','team_settings',{'timezone':'UTC'},missing_fields=['daily_summary_time'])
        req,controls=preview(p,'601');facts['missing_fields_not_confirmable']=not controls['can_confirm']
        try:act_confirmation(s,{**req,'event_id':'701','action':'yes'});facts['missing_fields_not_confirmable']=False
        except StorageError:pass
        facts['cancel_no_share']=act_confirmation(s,{**req,'event_id':'702','action':'no'})['state']=='rejected'
        try:s.draft_action(team,'30','announcement',{'shared_text':'new purpose'},private_evidence_ref=proof);facts['proof_purpose_bound']=False
        except StorageError:facts['proof_purpose_bound']=True
        with s.connection() as c:
            fixed=json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?',('private-proof-confirm:'+result['confirmation_event_id'],)).fetchone()[0])
            facts['proof_bound_to_human_event']=fixed['event_key']=='interaction:700' and fixed['purpose']=='team_settings'
    print(json.dumps(facts));return 0 if all(facts.values()) else 1


if __name__=='__main__':raise SystemExit(main())
