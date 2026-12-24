"""Internal Node/Python bridge. Never expose these trusted storage commands as model tools."""
import argparse
import json
import sys
from . import TeamStore, StorageError

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True)
    parser.add_argument('operation',choices=['claim','begin','content','hold','finish','status','maintenance','configure-team',
        'pending-list','pending-preview','confirmation-inspect','confirmation-act','dm-change','task-change-inspect','task-change-act',
        'scheduler-launch','schedule','ask-inspect','ask-reply','ask-act'])
    args=parser.parse_args()
    request=json.load(sys.stdin)
    store=TeamStore(args.db)
    try:
        if args.operation=='dm-change':
            from .dm_events import observe_change
            value=observe_change(store,request)
        elif args.operation in ('pending-list','pending-preview','confirmation-inspect','confirmation-act'):
            from .confirmation import pending_metadata,preview_pending,inspect_confirmation,act_confirmation
            fields={'pending-list':{'guild_id','actor_id'},
                'pending-preview':{'guild_id','actor_id','pending_id','binding','event_id'},
                'confirmation-inspect':{'guild_id','actor_id','artifact_id','message_id'},
                'confirmation-act':{'guild_id','actor_id','artifact_id','message_id','event_id','action','binding','authorized_source_ids'}}
            if set(request)!=fields[args.operation]:raise StorageError('INVALID_ARGUMENT')
            if args.operation=='pending-list':value=pending_metadata(store,request['guild_id'],request['actor_id'])
            else:value={'pending-preview':preview_pending,'confirmation-inspect':inspect_confirmation,'confirmation-act':act_confirmation}[args.operation](store,request)
            if args.operation=='confirmation-inspect' and isinstance(value,dict) and value.get('state')=='applied' and value.get('effective_at'):
                # P51 display only: add '*_display' beside the raw fields (already-applied settings; same shared helper as the apply entry)
                from .common import identity
                from .time_display import settings_display
                value={**value,**settings_display(store,identity('guild',str(request['guild_id'])),value)}
        elif args.operation in ('task-change-inspect','task-change-act'):
            # P53: leader decision on a delivered task-change preview (channel button); every field is validated by the module
            from .task_change import inspect_change,act_change
            value={'task-change-inspect':inspect_change,'task-change-act':act_change}[args.operation](store,request)
        elif args.operation in ('ask-inspect','ask-reply','ask-act'):
            # P62: a speaker's Discord Reply to a delivered question prompt / one click of a sealed ask button (every field is validated
            # by the module; the Node layer supplies the FRESH Discord access of the actor)
            from .question_asks import inspect,capture_reply,act
            value={'ask-inspect':inspect,'ask-reply':capture_reply,'ask-act':act}[args.operation](store,request)
        elif args.operation=='configure-team':
            from .administration import configure_from_event
            if set(request)!={'guild_id','leader_user_id','actor_id','event_id'}: raise StorageError('INVALID_ARGUMENT')
            value=configure_from_event(store,request['guild_id'],request['leader_user_id'],request['actor_id'],request['event_id'])
        elif args.operation=='scheduler-launch':
            # P23: the one-time cutover. Only the Node worker calls this, once when the bot is ready (idempotent).
            value=store.launch_scheduler()
            # P25: the leader event reports launch from this same worker command (never from a migration or a library call). Its failure
            # is isolated: the reminder launch above is already durable; the worker sees ``leader_events: false`` and asks again.
            try: value={**value,'leader_events':bool(store.launch_leader_events()['launched_at'])}
            except Exception as exc: value={**value,'leader_events':False,'leader_events_error':str(getattr(exc,'error_code',type(exc).__name__))}   # a code only, never content
            # P30: the daily summary planner launches ONLY when the worker asks for it (the P31 activation sends ``daily_summary: true``);
            # an old / unconfigured worker never launches it. Isolated like the event launch above.
            if isinstance(request,dict) and request.get('daily_summary') is True:
                try: value={**value,'daily_summary':bool(store.launch_daily_summary()['launched_at'])}
                except Exception as exc: value={**value,'daily_summary':False,'daily_summary_error':str(getattr(exc,'error_code',type(exc).__name__))}
            # P24: the unanswered-inquiry follow-ups launch ONLY when the worker asks (``followups: true``); an old / unconfigured worker never
            # does. The immutable launch row is the activation barrier: inquiries first ACKed before it are never followed up. Isolated likewise.
            if isinstance(request,dict) and request.get('followups') is True:
                try: value={**value,'followups':bool(store.launch_followups()['launched_at'])}
                except Exception as exc: value={**value,'followups':False,'followups_error':str(getattr(exc,'error_code',type(exc).__name__))}
        elif args.operation=='schedule':
            # P23 worker poll: plan what changed (every tick) or everything (``full``), then run the due reminder jobs. No text out.
            from .task_reminders import schedule_tick
            value=schedule_tick(store,request)
        elif args.operation=='claim':
            value=store.claim_delivery(request.get('delivery_id'))
        elif args.operation=='begin':
            value=store.start_delivery_attempt(request['delivery_id'],request['lease_token'])
        elif args.operation=='hold':
            value=store.hold_delivery(request['delivery_id'],request['lease_token'],request['hold'],retry_after=request.get('retry_after',30))
        elif args.operation=='content':
            from .confirmation import confirmation_controls
            from .task_change import change_controls
            from .question_asks import controls as ask_controls
            value={'text':store.delivery_content(request['delivery_id'],request['lease_token']), 'question':store.delivery_question(request['delivery_id'],request['lease_token']),
                   'confirmation':confirmation_controls(store,request['delivery_id'],request['lease_token']) or change_controls(store,request['delivery_id'],request['lease_token'])
                   or ask_controls(store,request['delivery_id'],request['lease_token'])}
        elif args.operation=='finish':
            value=store.finish_delivery(request['delivery_id'],request['lease_token'],message_id=request.get('message_id'),error_code=request.get('error_code'),retry_after=request.get('retry_after',30),hold=request.get('hold'))
        elif args.operation=='status':
            value=store.delivery_status(request['delivery_id'])
        else:
            store.cleanup_expired();store.resume_permission_holds();value=True
        result={'ok':True,'data':value}
    except StorageError as exc:
        result={'ok':False,'error_code':exc.error_code}
    print('RESULT '+json.dumps(result,ensure_ascii=True))
    return 0

if __name__=='__main__':
    raise SystemExit(main())
