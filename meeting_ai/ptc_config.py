"""Explicit mode selection and model/API capability probe; never a silent fallback."""
from dataclasses import dataclass
from importlib.metadata import version
import os
from types import SimpleNamespace

from team_storage.common import StorageError,identity
from team_storage.tool_operations import ExecutionScope
from .tool_contract import Tool,ToolArguments,ToolModule,ToolResult
from .tool_registry import ToolRegistry
from .tool_context import ToolContext
from .ptc import run_ptc_loop


@dataclass(frozen=True)
class ToolMode:
    mode: str
    model: str

    @classmethod
    def from_env(cls,default_model):
        mode=os.getenv('TEAM_AI_TOOL_MODE','').strip() or 'direct'
        if mode not in ('direct','ptc'):raise StorageError('PTC_UNSUPPORTED')
        model=(os.getenv('TEAM_AI_PTC_MODEL') or default_model) if mode=='ptc' else default_model
        if not isinstance(model,str) or not model.strip():raise StorageError('PTC_UNSUPPORTED')
        return cls(mode,model.strip())


def sdk_version():
    try:
        from openai.types.responses.response_output_item import Program,ProgramOutput
        from openai.types.responses.function_tool import FunctionTool
        from openai.types.responses.response_function_tool_call_output_item import ResponseFunctionToolCallOutputItem
        if ('fingerprint' not in Program.model_fields or 'status' not in ProgramOutput.model_fields
                or 'allowed_callers' not in FunctionTool.model_fields or 'caller' not in ResponseFunctionToolCallOutputItem.model_fields):
            raise ValueError('PTC SDK shape missing')
        return version('openai')
    except (ImportError,ValueError):
        raise StorageError('PTC_UNSUPPORTED') from None


def startup_verified(model):
    return (os.getenv('TEAM_AI_PTC_CHECKED_MODEL')==model
            and os.getenv('TEAM_AI_PTC_CHECKED_SDK')==sdk_version())


def load_runtime_env(path=None):
    """Only inherited controller markers count; never load an attestation from .env."""
    from dotenv import load_dotenv
    from sqlite_api import PROJECT_ROOT
    names=('TEAM_AI_PTC_CHECKED_MODEL','TEAM_AI_PTC_CHECKED_SDK')
    inherited={name:os.environ.get(name) for name in names}
    load_dotenv(path or PROJECT_ROOT/'.env',interpolate=False)
    for name,value in inherited.items():
        if value is None:os.environ.pop(name,None)
        else:os.environ[name]=value


async def probe_model(client,model):
    """Only a fixed pure constant function; no account/team/project data or writes."""
    sdk=sdk_version();called=[];usage={'api_calls':0,'input_tokens':0,'output_tokens':0}
    async def counted_request(**kwargs):
        response=await client.responses.create(**kwargs)
        usage['api_calls']+=1
        tokens=getattr(response,'usage',None)
        for name in ('input_tokens','output_tokens'):
            usage[name]+=getattr(tokens,name,0) or 0
        return response
    async def probe(context,args):
        called.append(True)
        return ToolResult('completed',{'probe_value':2})
    name='ptc_capability_probe'
    registry=ToolRegistry([ToolModule(name,Tool('Return data.probe_value=2 for a synthetic capability check.',
        ToolArguments,probe,modes={'ptc'}))])
    scope=ExecutionScope('1',identity('guild','1'),'user','1','message:1',())
    context=ToolContext(lambda:None,execution=scope,registry=registry,allowed_tools={name},mode='ptc',check_execution=lambda _:None)
    try:
        outcome=await run_ptc_loop(SimpleNamespace(responses=SimpleNamespace(create=counted_request)),{'model':model,'max_output_tokens':1024,
            'instructions':'Use a hosted JavaScript program to call ptc_capability_probe once; emit its probe_value, then answer OK. No other tools.'},
            context,'Run the synthetic capability check.',max_calls=1,max_turns=4,timeout=45,force_program=True)
        if not called or not outcome.text:raise StorageError('PTC_UNVERIFIED')
        return {'ok':True,'mode':'ptc','model':model,'requested_model':model,'sdk_version':sdk,'verified':True,**usage}
    except StorageError:
        raise
    except Exception as exc:
        # HTTP 400/404 are incompatible request/model; auth/network/quota stay unknown.
        code='PTC_UNSUPPORTED' if getattr(exc,'status_code',None) in (400,404) else 'PTC_UNVERIFIED'
        raise StorageError(code) from None
