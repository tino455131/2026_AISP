"""Fixed, optional, fail-closed loader of the ONE teammate file ``meeting_ai/meeting_tools/summarize_meeting.py``.

* The fixed loader imports exactly ``meeting_ai.meeting_tools.summarize_meeting`` and nothing else; it never scans a directory.
  No file present is the NORMAL state in P28-A: ``CANDIDATE_MISSING`` (the runtime then refuses to analyse; nothing is faked).
* ``load_from_source`` / ``load_from_path`` import a candidate WITHOUT installing it (offline acceptance, ``--candidate``).
* Before any import the file's source gets a static guard (a lint, not a sandbox): the candidate may only import a small pure
  standard-library allowlist and the sibling ``contract`` / ``adapter`` modules. It may not import storage, network, process,
  filesystem, ``re`` or text-similarity modules, and may not call ``eval/exec/compile/open/__import__``. It receives only the
  immutable ``inputs`` DTO and the recording ``adapter`` (no store, no scope, no context, no DB handle).
* The module must export ``async def analyze(inputs, adapter)`` with exactly those two parameters.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .contract import CANDIDATE_MODULE, ENTRY, MeetingAnalysisError

ALLOWED_STDLIB = frozenset({'__future__', 'dataclasses', 'typing', 'json', 'collections', 'enum', 'functools', 'itertools',
                            'datetime', 'math', 'textwrap'})
ALLOWED_SIBLINGS = frozenset({'contract', 'adapter'})
PACKAGE = 'meeting_ai.meeting_tools'
BANNED_CALLS = frozenset({'eval', 'exec', 'compile', 'open', '__import__', 'input', 'breakpoint'})
BANNED_ATTRS = frozenset({'__globals__', '__builtins__', '__subclasses__', '__import__', '__code__', '__closure__', '__loader__'})


@dataclass(frozen=True)
class Candidate:
    analyze: object
    module_name: str
    origin: str


def static_guard(source):
    """-> sorted list of structural problems (empty = acceptable). Looks only at imports, calls and the entry signature."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ['syntax']
    problems = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if alias.name.startswith(PACKAGE + '.') and alias.name.split('.')[2:3] and alias.name.split('.')[2] in ALLOWED_SIBLINGS:
                    continue
                if top not in ALLOWED_STDLIB:
                    problems.add('import:' + alias.name)
        elif isinstance(node, ast.ImportFrom):
            module, level = node.module or '', node.level
            if level == 0 and module.split('.')[0] in ALLOWED_STDLIB:
                continue
            if level == 1 and module in ALLOWED_SIBLINGS:
                continue
            if level == 0 and module == PACKAGE and all(a.name in ALLOWED_SIBLINGS for a in node.names):
                continue
            if level == 0 and module.startswith(PACKAGE + '.') and module.split('.')[2:3] and module.split('.')[2] in ALLOWED_SIBLINGS:
                continue
            problems.add('import:' + ('.' * level) + module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_CALLS:
            problems.add('call:' + node.func.id)
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRS:
            problems.add('attr:' + node.attr)
    entry = [n for n in tree.body if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == ENTRY]
    if len(entry) != 1 or not isinstance(entry[0], ast.AsyncFunctionDef):
        problems.add('entry:async def %s(inputs, adapter)' % ENTRY)
    return sorted(problems)


def _check_entry(function):
    if not inspect.iscoroutinefunction(function):
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'entry is not async')
    params = list(inspect.signature(function).parameters.values())
    if ([p.name for p in params] != ['inputs', 'adapter']
            or any(p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD or p.default is not inspect.Parameter.empty for p in params)):
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'entry signature')


def load_from_source(source, *, origin='<injected>'):
    """Import candidate source text as the fixed module name WITHOUT installing it (``sys.modules`` is restored)."""
    if type(source) is not str:
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'source')
    problems = static_guard(source)
    if problems:
        raise MeetingAnalysisError('CANDIDATE_INVALID', ','.join(problems)[:300])
    module = ModuleType(CANDIDATE_MODULE)
    module.__package__ = PACKAGE
    module.__file__ = origin
    previous = sys.modules.get(CANDIDATE_MODULE)
    sys.modules[CANDIDATE_MODULE] = module               # dataclasses/typing resolve the defining module through sys.modules
    try:
        exec(compile(source, origin, 'exec'), module.__dict__)
    except MeetingAnalysisError:
        raise
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'import failed: ' + type(exc).__name__) from None
    finally:
        if previous is None:
            sys.modules.pop(CANDIDATE_MODULE, None)
        else:
            sys.modules[CANDIDATE_MODULE] = previous
    function = module.__dict__.get(ENTRY)
    if function is None:
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'no ' + ENTRY)
    _check_entry(function)
    return Candidate(function, CANDIDATE_MODULE, origin)


def load_from_path(path):
    """``--candidate PATH``: the file must be named ``summarize_meeting.py``; it is read as UTF-8 text and loaded like the real one."""
    path = Path(path)
    if path.name != 'summarize_meeting.py' or not path.is_file():
        raise MeetingAnalysisError('CANDIDATE_MISSING' if not path.exists() else 'CANDIDATE_INVALID', 'candidate path')
    try:
        source = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'unreadable') from None
    return load_from_source(source, origin=str(path))


def load_fixed():
    """The ONE production entry: the installed ``meeting_ai/meeting_tools/summarize_meeting.py`` or ``CANDIDATE_MISSING``."""
    try:
        spec = importlib.util.find_spec(CANDIDATE_MODULE)
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        raise MeetingAnalysisError('CANDIDATE_MISSING')
    origin = spec.origin
    here = Path(__file__).resolve().parent
    if (not isinstance(origin, str) or not origin.endswith('.py') or Path(origin).resolve().parent != here
            or Path(origin).name != 'summarize_meeting.py'):
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'origin')
    try:
        source = Path(origin).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'unreadable') from None
    problems = static_guard(source)
    if problems:
        raise MeetingAnalysisError('CANDIDATE_INVALID', ','.join(problems)[:300])
    try:
        module = importlib.import_module(CANDIDATE_MODULE)
    except Exception as exc:
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'import failed: ' + type(exc).__name__) from None
    function = getattr(module, ENTRY, None)
    if function is None:
        raise MeetingAnalysisError('CANDIDATE_INVALID', 'no ' + ENTRY)
    _check_entry(function)
    return Candidate(function, CANDIDATE_MODULE, origin)
