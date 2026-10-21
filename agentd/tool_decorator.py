# tool_registry.py
"""Host tools agents can call, by name, with a JSON schema each.

``@tool`` adds a function to the global set (:data:`GLOBAL_TOOLS`, whose dicts
are :data:`FUNCTION_REGISTRY` / :data:`SCHEMA_REGISTRY`), which executors use
by default. A :class:`ToolSet` of its own (``SandboxExecutor(tools=...)``)
keeps one executor's tools apart from another's in the same process: only
those go into its skills and onto its bridge, and a call to anything else is
refused on the host. The ``enable_*_skills`` functions take ``tools=`` to
register one instance (its connectors, its browser) into such a set.
"""

import contextvars
import functools
import inspect
import json
import types
import typing
from typing import Any, Callable, Dict, get_type_hints

# 1) This dict will map each function name → (callable, schema_dict)
FUNCTION_REGISTRY: Dict[str, Callable] = {}
SCHEMA_REGISTRY: Dict[str, dict] = {}


_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", dict: "object"}


def _json_type(py_type: Any) -> dict:
    """The JSON schema of a parameter type: scalars, ``list[X]``, and ``X | None`` (as X)."""
    args = [a for a in typing.get_args(py_type) if a is not type(None)]
    if typing.get_origin(py_type) in (typing.Union, types.UnionType) and len(args) == 1:
        return _json_type(args[0])
    if py_type is list or typing.get_origin(py_type) is list:
        return {"type": "array", "items": _json_type(args[0]) if args else {}}
    return {"type": _JSON_TYPES.get(py_type, "string")}


def schema_for(func: Callable) -> dict:
    """The JSON schema of a tool, from its signature and docstring."""
    sig = inspect.signature(func)
    type_hints = get_type_hints(func)
    doc = func.__doc__ or ""
    first_line, *rest = doc.strip().split("\n", 1)
    description = doc.strip()

    properties = {}
    required_fields = []
    for name, param in sig.parameters.items():
        json_type = _json_type(type_hints.get(name, str))
        # Find inline param doc from docstring if present
        param_desc = ""
        if rest:
            for line in rest[0].splitlines():
                line = line.strip()
                if line.startswith(f"{name}:"):
                    param_desc = line.split(":", 1)[1].strip()
                    break

        properties[name] = {**json_type, "description": param_desc}
        if param.default is inspect.Parameter.empty:
            required_fields.append(name)

    return {
        "type": "function",
        "function": {
            "name": func.__name__,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required_fields
            }
        }
    }


class ToolSet:
    """Tools by name: ``functions`` (the callables) and ``schemas`` (their JSON schemas)."""

    def __init__(self, functions: Dict[str, Callable] | None = None, schemas: Dict[str, dict] | None = None):
        self.functions = functions if functions is not None else {}
        self.schemas = schemas if schemas is not None else {}

    def add(self, func: Callable) -> Callable:
        """Add ``func`` under its ``__name__`` (usable as a decorator)."""
        self.functions[func.__name__] = func
        self.schemas[func.__name__] = schema_for(func)
        return func

    tool = add

    def remove(self, name: str) -> None:
        self.functions.pop(name, None)
        self.schemas.pop(name, None)

    def __contains__(self, name: str) -> bool:
        return name in self.functions

    def __iter__(self):
        return iter(list(self.functions))

    def __len__(self) -> int:
        return len(self.functions)


GLOBAL_TOOLS = ToolSet(FUNCTION_REGISTRY, SCHEMA_REGISTRY)

# The executor whose sandbox is calling a tool, while its bridge runs the call
# (None for a call that didn't come through a sandbox's bridge).
CALLER: contextvars.ContextVar[Any] = contextvars.ContextVar("agentd_caller", default=None)


def tool(func: Callable) -> Callable:
    """
    Decorator to mark a function as a callable tool:
      1) Inspects its signature & docstring to create a JSON-Schema dict.
      2) Registers the function object in FUNCTION_REGISTRY.
      3) Registers the JSON-Schema in SCHEMA_REGISTRY for use in final_tools.
    """
    return GLOBAL_TOOLS.add(func)


def bind(func: Callable, var: contextvars.ContextVar, value: Any) -> Callable:
    """``func`` (same name, signature and docstring) with ``var`` set to
    ``value`` while it runs: how a skill written against a module-level
    instance serves one particular instance."""
    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def bound(*args, **kwargs):
            token = var.set(value)
            try:
                return await func(*args, **kwargs)
            finally:
                var.reset(token)
    else:
        @functools.wraps(func)
        def bound(*args, **kwargs):
            token = var.set(value)
            try:
                return func(*args, **kwargs)
            finally:
                var.reset(token)
    return bound
