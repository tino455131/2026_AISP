"""Internal Node/Python bridge. Never expose these trusted storage commands as model tools."""
import argparse
import json
import sys
from . import TeamStore, StorageError

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True)
    parser.add_argument('operation',choices=['claim','begin','content','hold','finish','status','maintenance','configure-team'])
    args=parser.parse_args()
    request=json.load(sys.stdin)
    store=TeamStore(args.db)
    try:
        if args.operation=='configure-team':
            from .administration import configure_from_event
            if set(request)!={'guild_id','leader_user_id','actor_id','event_id'}: raise StorageError('INVALID_ARGUMENT')
            value=configure_from_event(store,request['guild_id'],request['leader_user_id'],request['actor_id'],request['event_id'])
        elif args.operation=='claim':
            value=store.claim_delivery(request.get('delivery_id'))
        elif args.operation=='begin':
            value=store.start_delivery_attempt(request['delivery_id'],request['lease_token'])
        elif args.operation=='hold':
            value=store.hold_delivery(request['delivery_id'],request['lease_token'],request['hold'],retry_after=request.get('retry_after',30))
        elif args.operation=='content':
            value={'text':store.delivery_content(request['delivery_id'],request['lease_token']), 'question':store.delivery_question(request['delivery_id'],request['lease_token'])}
        elif args.operation=='finish':
            value=store.finish_delivery(request['delivery_id'],request['lease_token'],message_id=request.get('message_id'),error_code=request.get('error_code'),retry_after=request.get('retry_after',30),hold=request.get('hold'))
        elif args.operation=='status':
            value=store.delivery_status(request['delivery_id'])
        else:
            store.cleanup_expired();store.resume_permission_holds();store.queue_contact_failures();value=True
        result={'ok':True,'data':value}
    except StorageError as exc:
        result={'ok':False,'error_code':exc.error_code}
    print('RESULT '+json.dumps(result,ensure_ascii=True))
    return 0

if __name__=='__main__':
    raise SystemExit(main())
