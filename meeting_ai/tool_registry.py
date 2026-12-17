"""Atomic discovery of reviewed, installed Python packages; not untrusted code loading."""
from dataclasses import replace
from importlib import import_module
from pkgutil import iter_modules
from types import MappingProxyType
import inspect
import re
from typing import get_args
from pydantic import BaseModel

from .tool_contract import CONTRACT_VERSION, Tool, ToolArguments, ToolModule
from .tool_arguments import reserved_name


class RegistryError(ValueError):
    pass


def _models(model,seen=frozenset()):
    if model in seen:return
    if model.model_config.get('extra')!='forbid' or model.model_config.get('strict') is not True:
        raise RegistryError('Nested argument models must be strict')
    decorators=model.__pydantic_decorators__
    if model.model_computed_fields or decorators.field_serializers or decorators.model_serializers:
        raise RegistryError('Computed fields and custom serializers are unsupported')
    def nested(annotation):
        if isinstance(annotation,type) and issubclass(annotation,BaseModel):
            _models(annotation,seen|{model})
        for child in get_args(annotation):nested(child)
    for name,field in model.model_fields.items():
        if reserved_name(name) or any(alias is not None for alias in (field.alias,field.validation_alias,field.serialization_alias)):
            raise RegistryError('Reserved argument name or unsupported field alias')
        nested(field.annotation)


def _schema(schema):
    """Deliberately small supported strict subset; reject unsupported schemas at startup."""
    definitions = schema.get('$defs', {})
    def visit(node, seen=frozenset()):
        if not isinstance(node, dict):
            raise RegistryError('Schema must use objects')
        allowed = {'type', 'title', 'description', '$defs', '$ref', 'properties', 'required',
                   'additionalProperties', 'items', 'anyOf', 'enum', 'const', 'minLength',
                   'maxLength', 'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
                   'minItems', 'maxItems', 'pattern'}
        if set(node) - allowed:
            raise RegistryError('Unsupported schema keyword')
        if '$ref' in node:
            key = node['$ref']
            if not isinstance(key, str) or not key.startswith('#/$defs/') or key[8:] not in definitions:
                raise RegistryError('Invalid local schema reference')
            if key not in seen:
                visit(definitions[key[8:]], seen | {key})
            return
        if 'anyOf' in node:
            if not isinstance(node['anyOf'], list) or not node['anyOf']:
                raise RegistryError('Invalid schema union')
            for child in node['anyOf']:
                visit(child, seen)
            return
        kind = node.get('type')
        if kind not in ('object', 'array', 'string', 'integer', 'number', 'boolean', 'null'):
            raise RegistryError('Unsupported schema type')
        if kind == 'object':
            props = node.get('properties')
            if (not isinstance(props, dict) or node.get('additionalProperties') is not False
                    or set(node.get('required', ())) != set(props)):
                raise RegistryError('Every object must forbid extras and require every property')
            for name, child in props.items():
                if reserved_name(name):
                    raise RegistryError('Reserved backend argument name')
                visit(child, seen)
        elif kind == 'array':
            if 'items' not in node:
                raise RegistryError('Array item schema required')
            visit(node['items'], seen)
    if schema.get('type') != 'object':
        raise RegistryError('Tool arguments must be an object')
    visit(schema)
    for value in definitions.values():
        visit(value)


class ToolRegistry:
    def __init__(self, modules, *, service_versions=None):
        entries = {}
        versions = dict(service_versions or {})
        for module in modules:
            if (not isinstance(module, ToolModule) or type(module.contract_version) is not int
                    or module.contract_version != CONTRACT_VERSION
                    or not isinstance(module.name,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', module.name)):
                raise RegistryError('Invalid tool manifest or contract version')
            if module.name in entries:
                raise RegistryError('Duplicate tool name: ' + module.name)
            tool = module.tool
            if (not isinstance(tool, Tool) or not isinstance(tool.description, str) or not tool.description.strip()
                    or not inspect.iscoroutinefunction(tool.handler) or not isinstance(tool.arguments, type)
                    or not issubclass(tool.arguments, ToolArguments)
                    or tool.arguments.model_config.get('extra') != 'forbid'
                    or tool.arguments.model_config.get('strict') is not True):
                raise RegistryError('Invalid tool implementation: ' + module.name)
            try:
                _models(tool.arguments)
                _schema(tool.arguments.model_json_schema())
                requirements = dict(tool.requires)
                if len(requirements) != len(tool.requires):
                    raise RegistryError('Duplicate service dependency')
                kinds = []
                for name, version in requirements.items():
                    # A table value is a version int (legacy) or (version, 'read'|'write') so effects fail at load.
                    declared = versions.get(name)
                    expected, kind = declared if isinstance(declared, tuple) and len(declared) == 2 else (declared, None)
                    if (not isinstance(name, str) or type(version) is not int or version < 1 or expected != version
                            or kind not in (None, 'read', 'write')):
                        raise RegistryError('Missing or incompatible service: ' + str(name))
                    kinds.append(kind)
                if tool.effect == 'read' and 'write' in kinds:
                    raise RegistryError('A read module cannot depend on a write service: ' + module.name)
                if tool.effect == 'write' and kinds and None not in kinds and 'write' not in kinds:
                    raise RegistryError('A write module needs a write service: ' + module.name)
            except RegistryError:
                raise
            except (ValueError, TypeError, KeyError, RecursionError) as exc:
                raise RegistryError('Invalid schema or dependencies: ' + module.name) from exc
            if tool.effect == 'write' and (not tool.retry_safe or not tool.requires):
                raise RegistryError('A write module needs a reviewed idempotent service')
            entries[module.name] = replace(tool, contract_version=CONTRACT_VERSION)
        self.tools = MappingProxyType(entries)


def load_registry(package, *, service_versions=None, base=None):
    """Scan only a backend-selected installed package. One top-level .py exports TOOL."""
    try:
        root = import_module(package)
        if not hasattr(root, '__path__'):
            raise RegistryError('Tool package required')
        if base is not None and not isinstance(base,ToolRegistry):
            raise RegistryError('Invalid base registry')
        manifests = [ToolModule(name,tool) for name,tool in base.tools.items()] if base is not None else []
        for info in sorted(iter_modules(root.__path__), key=lambda item: item.name):
            if info.name.startswith('_'):
                continue
            if info.ispkg:
                raise RegistryError('Nested tool packages are unsupported')
            module = import_module(package + '.' + info.name)
            if not hasattr(module, 'TOOL'):
                raise RegistryError('Tool module must export TOOL: ' + info.name)
            manifests.append(module.TOOL)
        return ToolRegistry(manifests, service_versions=service_versions)
    except RegistryError:
        raise
    except Exception:
        # Do not expose import error text, module source or environment values.
        raise RegistryError('Tool package could not be loaded') from None
