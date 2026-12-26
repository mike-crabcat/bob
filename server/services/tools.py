"""Tool definitions for LLM function calling.

Usage:
    @tool
    async def create_task(title: str, project_id: str, priority: str = "medium") -> str:
        \"\"\"Create a new task in a project.\"\"\"
        ...

The @tool decorator auto-generates an OpenAI-compatible JSON schema from
type hints and docstring. The decorated function becomes a Tool instance.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

logger = logging.getLogger(__name__)

# Python type -> JSON schema type mapping
_TYPE_MAP: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def _python_type_to_schema(py_type: Any) -> dict[str, Any]:
    """Convert a Python type annotation to a JSON schema dict."""
    # Handle basic types
    if py_type in _TYPE_MAP:
        return {"type": _TYPE_MAP[py_type]}

    origin = get_origin(py_type)
    args = get_args(py_type)

    # Literal["a", "b"] -> {"type": "string", "enum": ["a", "b"]}
    if origin is Literal:
        return {"type": "string" if isinstance(args[0], str) else "integer", "enum": list(args)}

    # Optional[X] -> just X (optionality handled via required list)
    if origin is Union and type(None) in args:
        inner = [a for a in args if a is not type(None)]
        if inner:
            return _python_type_to_schema(inner[0])
        return {"type": "string"}

    # list[X] -> {"type": "array", "items": ...}
    if origin is list:
        if args:
            return {"type": "array", "items": _python_type_to_schema(args[0])}
        return {"type": "array"}

    return {"type": "string"}


@dataclass
class ImageInjection:
    """Returned by a tool handler to inject an image into the LLM conversation.

    The tool calling loop detects this and adds a user message with the image
    content alongside the text response.
    """
    text: str
    data_url: str  # e.g. "data:image/jpeg;base64,..."
    # Further images from the same call (an MCP tool may return several).
    more_data_urls: tuple[str, ...] = ()


@dataclass
class VideoInjection:
    """Returned by a tool handler to inject a video into the LLM conversation.

    Same mechanics as ImageInjection, but the content part is an input_video
    part — only models whose input modalities include video accept those
    (model_registry.supports_video); the tool loop degrades to a first frame
    otherwise. ``path`` keeps the source file so degradation can extract one.
    """
    text: str
    data_url: str  # e.g. "data:video/mp4;base64,..."
    path: str = ""  # source file path, for first-frame degradation


@dataclass
class Tool:
    """An LLM-callable tool with schema and handler."""

    name: str
    description: str
    parameters: dict[str, Any]
    required: list[str]
    handler: Callable[..., Awaitable[str | ImageInjection | VideoInjection]]

    def to_openai_format(self) -> dict[str, Any]:
        """Convert to OpenAI Responses API tool definition format."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": self.parameters,
                "required": self.required,
            },
        }


def tool(func: Callable[..., Any]) -> Tool:
    """Decorator that creates a Tool from an async function.

    Extracts name, description (from docstring), parameter schema
    (from type hints), and required params (from defaults).
    """
    name = func.__name__

    # Description = the FULL docstring, dedented. The first-line-only
    # truncation (until 2026-09-28) silently ate every tool's operational
    # guidance — agent_type semantics, never-run-slow-commands-with-bash,
    # session_key='all' — the delegation-routing baseline (docs/
    # response-discipline-baseline-2026-09.md §3.1/§7.2) showed models
    # never saw the rules they were being judged against. Cost, accepted
    # with eyes open (Mike, 2026-09-28): ~+4k tokens/turn across the
    # ~45-tool surface, cache-offset in money but not in attention.
    description = ""
    doc = inspect.getdoc(func)
    if doc:
        description = doc.strip()

    # Build parameter schema from type hints
    hints = get_type_hints(func)
    sig = inspect.signature(func)

    parameters: dict[str, Any] = {}
    required: list[str] = []

    for param_name, param in sig.parameters.items():
        # Skip 'self' for methods
        if param_name == "self":
            continue

        hint = hints.get(param_name, str)
        parameters[param_name] = _python_type_to_schema(hint)

        has_default = param.default is not inspect.Parameter.empty
        if not has_default:
            required.append(param_name)

    return Tool(
        name=name,
        description=description,
        parameters=parameters,
        required=required,
        handler=func,
    )


def argument_error(handler: Callable[..., Any], args: dict[str, Any]) -> str | None:
    """Explain a call the handler can't accept, or None if it can.

    Models pass arguments a tool doesn't take (``write_routine(valid_from=…)``
    when the field belongs inside the YAML) or omit required ones; a bare
    TypeError reads like a crash and was logged as one. This names the
    offending and the valid arguments so the model can retry correctly.
    Unknown arguments are rejected, not silently dropped — dropping one can
    hide what the model meant."""
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return None
    params = dict(sig.parameters)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        unknown: list[str] = []
    else:
        unknown = sorted(k for k in args if k not in params)
    missing = sorted(
        n for n, p in params.items()
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and n not in args)
    if not unknown and not missing:
        return None
    valid = ", ".join(n for n, p in params.items()
                      if p.kind not in (inspect.Parameter.VAR_KEYWORD,
                                        inspect.Parameter.VAR_POSITIONAL)) or "(none)"
    parts = []
    if unknown:
        parts.append(f"no argument{'s' if len(unknown) > 1 else ''} named "
                     + ", ".join(repr(u) for u in unknown))
    if missing:
        parts.append("missing required " + ", ".join(repr(m) for m in missing))
    return f"{'; '.join(parts)}. Valid arguments: {valid}. Call it again with those."
