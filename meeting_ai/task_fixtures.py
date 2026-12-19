"""Fixture TOOL module SOURCE TEXT for offline tests/smoke only.

These strings are written into a temporary package by tests; they are never installed in
``meeting_ai.task_tools`` and are not production TOOL04/TOOL05 implementations.
"""
from pathlib import Path

_TEMPLATE = '''from meeting_ai.tool_contract import Tool, ToolModule
from meeting_ai.task_contract import {args}


async def handle(context, args):
    return await context.invoke_service('{service}', args.model_dump(mode='json'))


TOOL = ToolModule('{name}', Tool('{description}', {args}, handle, effect='write', retry_safe=True,
    requires=(('{service}', 1),), modes={{'direct', 'ptc'}}, actor_kinds={{'user'}}))
'''

SPECS = {
    'create_task_proposal': ('CreateTaskProposalCommit', 'task_proposal_write', '[fixture] 依本則原始訊息建立或補充待確認任務提案。'),
    'assign_task': ('AssignTaskCommit', 'task_assignment_write', '[fixture] 依組長本則明確指派指令建立正式任務。'),
}


def module_source(name):
    args, service, description = SPECS[name]
    return _TEMPLATE.format(args=args, service=service, name=name, description=description)


def write_package(root, package, names, *, extra=None):
    """Create ``root/package`` with the selected fixture modules (+ optional raw extras)."""
    path = Path(root) / package
    path.mkdir(parents=True)
    (path / '__init__.py').write_text('', encoding='utf-8')
    for name in names:
        (path / (name + '.py')).write_text(module_source(name), encoding='utf-8')
    for filename, text in (extra or {}).items():
        (path / filename).write_text(text, encoding='utf-8')
    return path
