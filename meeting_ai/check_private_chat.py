"""Offline P11 walkthrough with a temporary DB and synthetic model, no secrets or network."""
import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
from team_storage import TeamStore,StorageError
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import user_scope
from .ask_dm import answer_dm
from .tool_context import ToolContext,PrivateAudience


async def example():
    with TemporaryDirectory(prefix='team-dm-') as root:
        s=TeamStore(Path(root)/'example.sqlite3');team=s.configure_team('10','30')
        async def runner(question,context,requester):
            return {'ok':True,'text':'可協助團隊協作；資料查詢請先明確選擇來源頻道。','used_channel_history':False}
        req={'guild_id':'10','member_id':'30','dm_channel_id':'500','event_key':'message:100','bot_user_id':'99','question':'我想了解功能'}
        result=await answer_dm(s.path,req,runner=runner)
        facts={'dm_without_source':result.get('ok',False)}
        item=s.claim_delivery(result['delivery_id'])
        facts['private_delivery']=item['delivery_authority']=='private_chat' and item['destination_id']=='30' and not item['sources']
        with s.connection() as c:
            session=c.execute('SELECT * FROM conversation_sessions').fetchone()
            facts['real_dm_origin']=session['origin_channel_id']=='500' and session['source_id'] is None
            facts['no_fake_source']=c.execute('SELECT count(*) FROM sources').fetchone()[0]==0
            facts['keyed_private_digest']=c.execute("SELECT content_digest FROM conversation_messages WHERE role='user'").fetchone()[0].startswith('hmac-sha256:')
        scope=user_scope(s,guild_id='10',actor_id='30',event_key='message:101')
        trace=ProvenanceTracker(team);trace.observe_private('30')
        async def history():return []
        context=ToolContext(history,execution=scope,provenance=trace,private_audience=PrivateAudience(scope,trace))
        try:replace(context,provenance=ProvenanceTracker(team)).require_capabilities();facts['private_taint_sticky']=False
        except StorageError:facts['private_taint_sticky']=True
        bad=await answer_dm(s.path,{**req,'member_id':'31','event_key':'message:102'},runner=runner)
        facts['nonmember_denied']=not bad.get('ok')
    return facts


def main():
    facts=asyncio.run(example());print(json.dumps(facts));return 0 if all(facts.values()) else 1


if __name__=='__main__':raise SystemExit(main())
