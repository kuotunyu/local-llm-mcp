"""extract_json — extract structured data from text using a caller-supplied JSON Schema.

The schema is provided by the CALLER at call time, not a fixed Pydantic model —
so this tool cannot rely on the SDK's static `outputSchema` auto-generation
(that's derived from the Python return type annotation, not from runtime
input). Instead it passes the caller's schema straight to Ollama's `format=`
structured-output parameter and validates the parsed JSON locally, with
`structured_output=False` on the decorator so the SDK doesn't also try to
generate a generic schema from the `dict` return annotation.
"""

from __future__ import annotations

import json
import math
from typing import Any

from jsonschema.validators import validator_for
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from ollama import ResponseError
from referencing import Registry
from referencing.jsonschema import specification_with

from .. import settings
from ..errors import InputTooLongError
from ..ollama_client import build_client, chat

TOOL_NAME = "extract_json"

_PROMPT_TEMPLATE = (
    "Extract structured data from the following text according to the required "
    "JSON schema. Respond with ONLY a single JSON object matching the schema — "
    "no explanation, no markdown formatting.\n\n"
    "Schema:\n{schema}\n\n---\n{text}\n---"
)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _prepare_schema(schema: dict[str, Any]) -> tuple[str, Any]:
    text = json.dumps(schema, allow_nan=False, ensure_ascii=False)
    if len(text) > 32_768:
        raise ValueError("schema too large")
    cls = (
        validator_for(schema, default=None)
        if "$schema" in schema
        else validator_for(schema)
    )
    if cls is None:
        raise ValueError("unsupported dialect")
    cls.check_schema(schema)
    spec = specification_with(cls.META_SCHEMA.get("$id") or cls.META_SCHEMA["id"])
    root = spec.create_resource(schema)
    registry = Registry()
    remaining = 512
    resolving: set[int] = set()

    def check(resource, resolver, at_root=False):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise ValueError("schema expansion limit")
        node = resource.contents
        if not isinstance(node, dict):
            if at_root and node is False:
                raise ValueError("no possible object")
            return
        if at_root and "type" in node:
            types = node["type"]
            if "object" not in (types if isinstance(types, list) else [types]):
                raise ValueError("object schema required")
        for keyword in ("$ref", "$dynamicRef", "$recursiveRef"):
            if keyword not in node:
                continue
            ref = node[keyword]
            if not ref.startswith("#"):
                raise ValueError("only fragment references are supported")
            target = resolver.lookup(ref)
            identity = id(target.contents)
            if identity in resolving:
                raise ValueError("recursive reference")
            resolving.add(identity)
            cls.check_schema(target.contents)
            check(spec.create_resource(target.contents), target.resolver, at_root)
            resolving.remove(identity)
        # Traverse actual subschemas, not literal values in const, enum or examples.
        for child in resource.subresources():
            check(child, resolver.in_subresource(child))

    check(root, registry.resolver_with_root(root), True)
    return text, cls(schema, registry=registry)


def register(mcp: FastMCP) -> None:
    @mcp.tool(name=TOOL_NAME, structured_output=False)
    async def extract_json(
        text: str,
        json_schema: dict[str, Any],
        ctx: Context,
        model: str = settings.DEFAULT_MODEL,
    ) -> dict[str, Any]:
        """Extract structured data from private/sensitive text locally, per a
        caller-supplied JSON Schema, using Ollama's constrained decoding.

        Supply a trusted object schema (default draft 2020-12), with only
        non-recursive # references. Format is annotation only.
        This server sends the schema and text only to the configured Ollama endpoint;
        the MCP client, and the model behind it, still sees both and the result.
        Temperature is fixed at 0 for determinism, per Ollama's own
        structured-output guidance (also restated in the prompt).
        """
        if len(text) > settings.MAX_PROMPT_CHARS:
            raise InputTooLongError(TOOL_NAME, len(text), settings.MAX_PROMPT_CHARS)

        await ctx.debug(f"{TOOL_NAME}: model={model} text_len={len(text)}")

        try:
            schema_text, validator = _prepare_schema(json_schema)
        except Exception:
            # Library exceptions can include private schema fragments.
            raise ToolError("Invalid or unsupported JSON schema") from None

        client = build_client()
        prompt = _PROMPT_TEMPLATE.format(schema=schema_text, text=text)
        try:
            response = await chat(
                client,
                tool_name=TOOL_NAME,
                model=model,
                messages=[{"role": "user", "content": prompt}],
                options={"temperature": 0},
                format=json_schema,
            )
        except ResponseError:
            raise ToolError("Ollama rejected the extraction request") from None
        try:
            result = json.loads(
                response.message.content,
                object_pairs_hook=_unique_object,
                parse_constant=_finite_number,
                parse_float=_finite_number,
            )
            if not isinstance(result, dict) or not validator.is_valid(result):
                raise ValueError("schema mismatch")
        except Exception:
            # Validation errors may include the caller's schema and private model output.
            raise ToolError(
                "Model returned invalid JSON for the given schema"
            ) from None
        return result
