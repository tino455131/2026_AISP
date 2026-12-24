"""P40 / TOOL12 runtime: run the teammate's REAL ``get_team_setting`` module (empty ToolArguments -> ``team_settings_read`` v1) for the
DM ingress, without a second model call and without ever offering that tool to the model.

The model's only input is the structured ``settings_help(mode=current, fields=[...])`` choice, already validated against the
catalog. The ingress binds those fields (a trusted closure, never a tool argument) to a dedicated read-only service and executes the
module through the normal ``invoke_tool`` boundary (scope check, allowed-tool/mode/service/version checks, strict empty arguments).
The service re-checks the live formal-leader role and the confirmed effective settings in storage (``team_storage.settings_query``).
Any contract drift, missing module or failure leaves the feature OFF (fail closed): the caller then gives the honest limitation text.
"""
import asyncio
import logging
from dataclasses import replace

from team_storage import settings_query as sq
from team_storage.common import StorageError
from .settings_runtime import _schema
from .tool_contract import Service, ToolArguments, ToolResult
from .tool_registry import RegistryError, load_registry
from .tools import DEFAULT_REGISTRY, invoke_tool

PACKAGE = 'meeting_ai.settings_query_tools'
NAME = 'get_team_setting'
SERVICE = 'team_settings_read'


def query_registry(package=PACKAGE):
    """The dedicated registry holding ONLY the teammate's module, or None when it does not satisfy the reviewed contract."""
    try:
        registry = load_registry(package, base=DEFAULT_REGISTRY, service_versions={SERVICE: (1, 'read')})
        tool = registry.tools.get(NAME)
        if (set(registry.tools) - set(DEFAULT_REGISTRY.tools) != {NAME} or tool is None or tool.effect != 'read'
                or not tool.retry_safe or tool.requires != ((SERVICE, 1),) or tool.modes != frozenset({'direct', 'ptc'})
                or tool.actor_kinds != frozenset({'user'})
                or _schema(tool.arguments.model_json_schema()) != _schema(ToolArguments.model_json_schema())):
            raise RegistryError('Settings query contract mismatch')
        return registry
    except Exception:
        logging.warning('[settings-query] disabled: invalid module contract')
        return None


def team_settings_service(store, scope, fields, checker_for, sink):
    """The request-local READ service. ``fields`` are bound here (the module's arguments stay empty). ``checker_for(sources)`` is the
    ingress's fresh least-privilege live checker for exactly those sources. ``sink`` receives the backend-only pin."""
    async def handler(invocation, payload):
        if payload != {} or invocation.execution != scope:
            raise StorageError('INVALID_EVIDENCE')
        info = await asyncio.to_thread(sq.read_current, store, scope, fields, False)
        if info['mode'] == 'withheld':
            # restricted source lineage: values only with a LIVE grant for exactly those sources (then bound to the reply)
            lineage = tuple(info['lineage'])
            try:
                (await checker_for(lineage)(lineage)).require(lineage)
                proven = await asyncio.to_thread(sq.read_current, store, scope, fields, True)
                if proven['lineage'] == info['lineage'] and proven['version'] == info['version'] and proven['epoch'] == info['epoch']:
                    info = proven
            except Exception:
                pass                                              # cannot prove access: keep the withheld text
        sink.clear()
        sink.update(sq.pin_of(info))
        return ToolResult('completed', {'text': info['text'], **sq.pin_of(info)})
    return Service(1, 'read', handler, resource_results=False)


async def run_query(context, registry, service):
    """Execute the real module once through the shared tool boundary; -> the validated result data."""
    qcontext = replace(context, registry=registry, allowed_tools=frozenset({NAME}), services={SERVICE: service})
    result = await invoke_tool(NAME, '{}', qcontext)
    if result.status != 'completed' or not isinstance(result.data.get('text'), str) or not result.data['text']:
        raise StorageError('TOOL_NOT_AVAILABLE')
    return result
