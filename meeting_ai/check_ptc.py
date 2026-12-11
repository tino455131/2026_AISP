"""Offline SDK check by default. --live / configured --startup uses synthetic API data."""
import argparse
import asyncio
import json
import os

from openai import AsyncOpenAI
from team_storage import StorageError
from .openai import DEFAULT_MODEL
from .ptc_config import ToolMode,sdk_version,probe_model,load_runtime_env


async def check(*,live=False,startup=False,model=None):
    config=ToolMode.from_env(os.getenv('MEETING_SUMMARY_MODEL') or DEFAULT_MODEL)
    target=model or config.model
    if startup and config.mode=='direct':return {'ok':True,'mode':'direct','verified':False}
    sdk=sdk_version()
    if not live and not startup:return {'ok':True,'mode':config.mode,'model':target,'sdk_version':sdk,'verified':False}
    key=os.getenv('OPENAI_API_KEY','').strip()
    if not key:return {'ok':False,'error_code':'PTC_UNVERIFIED'}
    async with AsyncOpenAI(api_key=key,timeout=45,max_retries=0) as client:
        return await probe_model(client,target)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true');parser.add_argument('--startup',action='store_true')
    parser.add_argument('--model');args=parser.parse_args()
    if args.live or args.startup:load_runtime_env()
    try:result=asyncio.run(check(live=args.live,startup=args.startup,model=args.model))
    except (StorageError,ValueError) as exc:result={'ok':False,'error_code':getattr(exc,'error_code','PTC_UNVERIFIED')}
    except Exception:result={'ok':False,'error_code':'PTC_UNVERIFIED'}
    print(('RESULT ' if args.startup else '')+json.dumps(result,ensure_ascii=True))
    # The Node bridge consumes the structured error and exits the Bot itself.
    return 0 if args.startup or result.get('ok') else 1


if __name__=='__main__':raise SystemExit(main())
