"""P47: lazy, task-only cross-channel lookup for a DM that names no channel.

The model sees ONE registry tool, ``list_tasks`` (the real TOOL10 module). Nothing is discovered, checked or read before the
model calls it (a greeting costs nothing). Inside the call, four separate permission phases run, each with its OWN live checker
bounded to exactly the sources it needs (``TaskBinder.lazy(bounded) -> checker``); no grant is cached or reused across them:

1. discovery - role-eligible task metadata only (``ops.list_candidates``: members see own/collaborating tasks, ``team_tasks``
   is leader-only), in the real sort order, until the page is full; no Discord call;
2. live check - every distinct source of the scanned rows, once each, bounded concurrency, actor + Bot via the production
   ``check_source_set``; a denied/unknown source simply hides every task that touches it (no name, no count, no error);
3. execution - the REAL TOOL10 service on a child context narrowed to the verified sources (its own tracker/audience);
4. tracking - ``track_result`` on a child narrowed again to the sources of the rows actually SHOWN (fresh live check of
   exactly those); only then does the page reach the model, and only those sources join the request's provenance.

Model arguments are never ids: the filters are TOOL10's own, and a continuation is an opaque handle the backend swaps back for
the sealed cursor of the page this user was last shown (``TaskBinder.continuation``, re-verified before any row is read).
Writes, progress and history are not offered here; the next stage (P0-5/6 resolution + continuity) extends ``lazy_context``.
"""
import asyncio
from dataclasses import replace
from functools import partial

from team_storage import task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import user_scope
from .task_contract import ListTasksArgs
from .task_services import LIST_BATCH, MAX_SCAN, _list_service, task_capabilities
from .tool_context import PrivateAudience
from .tool_contract import ToolResult

LAZY_TOOLS = frozenset({'list_tasks'})
MAX_SOURCES = 30        # distinct sources one call may live-check; beyond it the call fails closed
CHECKS = 4              # concurrent live checks


def lazy_context(binder, context):
    """The source-free DM context with ONLY list_tasks (served lazily); the SAME context when it cannot be offered."""
    caps = task_capabilities(binder.store, context, enabled=True, package=binder.package, merge_plan=True, sink=binder,
                             only=LAZY_TOOLS, list_factory=partial(_lazy_service, binder))
    binder.offered = caps.installed
    if not caps.installed:
        return context
    return replace(caps.context, authorize_sources=_observed_authorizer(binder, caps.context.authorize_sources))


def _observed_authorizer(binder, inner):
    """The request-level checker: sources THIS request already observed are re-checked live (bounded to exactly them, e.g. a
    second list call of the same turn); anything else keeps the DM's own bound (empty = nothing)."""
    async def authorize(requested):
        requested = tuple(requested)
        if requested and set(requested) <= binder.observed:
            return await binder.lazy(requested)(requested)
        return await inner(requested)
    return authorize


async def _check(lookup, sources, checked):
    gate = asyncio.Semaphore(CHECKS)

    async def one(source):
        async with gate:
            try:
                access = await lookup((source,))((source,))
                if type(access) is not SourceAccessResult:
                    return False
                access.require((source,))
                return True
            except StorageError:
                return False                 # denied / unknown / unavailable: hidden, never reported
    for source, ok in zip(sources, await asyncio.gather(*(one(s) for s in sources))):
        checked[source] = ok


async def _visible(store, scope, args, list_scope, due, after, lookup):
    """Phases 1+2: -> the live-verified sources of the scanned, role-eligible rows (enough to fill one page)."""
    checked, key, scanned, whole = {}, after, 0, 0
    while True:
        rows, _ = await asyncio.to_thread(partial(ops.list_candidates, store, scope, list_scope=list_scope, status=args.status,
                                                  due_before=due, after=key, batch=LIST_BATCH))
        fresh = sorted({s for row in rows for s in row['sources']} - set(checked))
        if len(checked) + len(fresh) > MAX_SOURCES:
            raise StorageError('SCAN_LIMIT')
        await _check(lookup, fresh, checked)
        for row in rows:
            scanned += 1
            if scanned > MAX_SCAN:
                raise StorageError('SCAN_LIMIT')
            key = (row['due_at'], row['task_id'])
            if row['sources'] and all(checked[s] for s in row['sources']):
                whole += 1
                if whole > args.limit:          # the extra visible row: the page is full, nothing further is needed
                    return {s for s, ok in checked.items() if ok}
        if len(rows) < LIST_BATCH:
            return {s for s, ok in checked.items() if ok}


async def _narrow(store, invocation, check_execution, sources, lookup):
    """A child of the request context bound to exactly ``sources``: own scope, own tracker/audience, own live checker."""
    sources = tuple(sorted(sources))
    scope = invocation.execution
    child = await asyncio.to_thread(partial(user_scope, store, guild_id=scope.guild_id, actor_id=scope.actor_id,
                                            event_key=scope.event_key, source_ids=sources))
    await asyncio.to_thread(check_execution, child)
    tracker = ProvenanceTracker(scope.team_id)
    tracker.observe_private(scope.actor_id)
    return replace(invocation, execution=child, provenance=tracker, authorize_sources=lookup(sources),
                   private_audience=PrivateAudience(child, tracker), capability_scope=None, capability_provenance=None)


def _lazy_service(binder, base, sink):
    """Body of the ``task_list_read`` service for the source-free DM (installed through ``bind_task_services(list_factory=)``)."""
    store, lookup = binder.store, binder.lazy

    async def handler(invocation, payload):
        scope = invocation.execution
        if (scope.source_ids or invocation.private_audience is None or invocation.provenance is None
                or base.check_execution is None or base.observe_resources is None):
            raise StorageError('TOOL_NOT_AVAILABLE')
        args = ListTasksArgs.model_validate(payload)
        if args.cursor is not None:
            held = await asyncio.to_thread(binder.continuation, scope)      # DB metadata only, re-verified now
            if held is not None and args.cursor == held['handle']:
                args = args.model_copy(update={'cursor': held['cursor']})
        list_scope = args.list_scope or 'my_tasks'
        due = ops.rfc3339(args.due_before) if args.due_before is not None else None
        after = (ops.open_cursor(store, ops.cursor_bind(scope, list_scope, args.status, due), args.cursor)
                 if args.cursor is not None else None)
        binder.cross, binder.staged = True, None
        visible = await _visible(store, scope, args, list_scope, due, after, lookup)
        if not visible:
            sink.stage_list([])
            return ToolResult('completed', {'items': []})
        child = await _narrow(store, invocation, base.check_execution, visible, lookup)
        result = await _list_service(store, child, sink)(child, args.model_dump(mode='json'))     # the registered TOOL10 service
        shown = {s for row in (binder.staged or ()) for s in row['sources']}
        if shown:
            tracked = await _narrow(store, invocation, base.check_execution, shown, lookup)
            await tracked.track_result(result)                  # fresh live check of exactly the shown sources, then observe
            invocation.provenance.include(tracked.provenance.snapshot())
            binder.observed.update(shown)
        return ToolResult('completed', result.data)             # already tracked on the narrowed child: nothing broader to observe
    return handler
