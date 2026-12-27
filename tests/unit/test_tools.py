"""Unit tests for tool input validation and request/response wiring.

Each tool's Ollama call is mocked out (patching `chat` in the tool's own
module namespace — `from ..ollama_client import chat` binds a local
reference there, so that's what must be patched) so these tests never
require a running Ollama; only validation logic and the request/response
wiring are exercised. Tools are invoked through a real FastMCP instance's
`call_tool()` (in-process, no transport), so the exact registration/schema
wiring is exercised too — not just the bare Python functions.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from local_llm_mcp import settings
from local_llm_mcp.tools import ask_local, extract_json, summarize_private, translate_private

# `FastMCP.Tool.run()` catches every exception raised inside a tool body —
# including our own ToolError subclasses — and re-raises a fresh generic
# ToolError(f"Error executing tool {name}: {original}"). So the *type* that
# actually propagates out of call_tool() is always plain ToolError; the
# specific subclass's message survives as a substring. This matches what the
# Phase 2/3 e2e tests observed over stdio/HTTP (`"Error executing tool ask_local: ..."`).


def make_fake_response(content: str):
    """A minimal stand-in for ollama.ChatResponse — only `.message.content` is used."""

    class _Message:
        pass

    class _Response:
        pass

    resp = _Response()
    resp.message = _Message()
    resp.message.content = content
    return resp


@pytest.fixture
def mcp(monkeypatch):
    # ctx.debug() (used for tracing inside each tool) needs a bound request
    # context that only exists inside a real client-server session. These are
    # pure unit tests calling FastMCP.call_tool() directly (no transport, no
    # session), so stub it out — we're testing tool logic here, not SDK
    # logging plumbing (that's already exercised by the Phase 2/3 e2e tests).
    monkeypatch.setattr(Context, "debug", AsyncMock())

    server = FastMCP("test-server")
    ask_local.register(server)
    summarize_private.register(server)
    translate_private.register(server)
    extract_json.register(server)
    return server


@pytest.mark.asyncio
async def test_ask_local_rejects_oversized_input(mcp):
    huge = "x" * (settings.MAX_PROMPT_CHARS + 1)
    with pytest.raises(ToolError, match="exceeding the .* limit"):
        await mcp.call_tool("ask_local", {"prompt": huge})


@pytest.mark.asyncio
async def test_ask_local_happy_path(mcp, monkeypatch):
    fake_chat = AsyncMock(return_value=make_fake_response("hello back"))
    monkeypatch.setattr(ask_local, "chat", fake_chat)

    result = await mcp.call_tool("ask_local", {"prompt": "hi", "temperature": 0.5})

    assert fake_chat.await_args.kwargs["model"] == settings.DEFAULT_MODEL
    assert fake_chat.await_args.kwargs["options"]["temperature"] == 0.5
    assert "hello back" in str(result)


@pytest.mark.asyncio
async def test_summarize_private_rejects_oversized_input(mcp):
    huge = "x" * (settings.MAX_SUMMARIZE_CHARS + 1)
    with pytest.raises(ToolError, match="exceeding the .* limit"):
        await mcp.call_tool("summarize_private", {"text": huge})


@pytest.mark.asyncio
async def test_summarize_private_single_chunk_happy_path(mcp, monkeypatch):
    fake_chat = AsyncMock(return_value=make_fake_response("a short summary"))
    monkeypatch.setattr(summarize_private, "chat", fake_chat)

    result = await mcp.call_tool("summarize_private", {"text": "some short text to summarize"})

    fake_chat.assert_awaited_once()
    assert "a short summary" in str(result)


@pytest.mark.asyncio
async def test_summarize_private_sends_entire_unpunctuated_input(mcp, monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_NUM_CTX", 8192)
    monkeypatch.setattr(settings, "MAX_SUMMARIZE_CHARS", 200_000)
    monkeypatch.setattr(summarize_private, "report_progress", AsyncMock())
    fake_chat = AsyncMock(return_value=make_fake_response("summary"))
    monkeypatch.setattr(summarize_private, "chat", fake_chat)
    text = "甲" * 199_996 + "結尾核對"
    await mcp.call_tool("summarize_private", {"text": text})
    prompts = [call.kwargs["messages"][0]["content"] for call in fake_chat.await_args_list]
    budget = summarize_private.max_chunk_chars(settings.DEFAULT_NUM_CTX)
    expected = [
        summarize_private._CHUNK_PROMPT.format(text=text[i:i + budget])
        for i in range(0, len(text), budget)
    ]
    assert prompts[:-1] == expected
    assert prompts[-1].count("summary") >= len(expected)


@pytest.mark.asyncio
async def test_translate_private_rejects_oversized_input(mcp):
    huge = "x" * (settings.MAX_PROMPT_CHARS + 1)
    with pytest.raises(ToolError, match="exceeding the .* limit"):
        await mcp.call_tool("translate_private", {"text": huge, "target_lang": "en"})


@pytest.mark.asyncio
async def test_translate_private_happy_path(mcp, monkeypatch):
    fake_chat = AsyncMock(return_value=make_fake_response("Good morning"))
    monkeypatch.setattr(translate_private, "chat", fake_chat)

    result = await mcp.call_tool("translate_private", {"text": "早安", "target_lang": "en"})

    assert "Good morning" in str(result)
    assert fake_chat.await_args.kwargs["model"] == settings.DEFAULT_MODEL


@pytest.mark.asyncio
async def test_extract_json_rejects_oversized_input(mcp):
    huge = "x" * (settings.MAX_PROMPT_CHARS + 1)
    with pytest.raises(ToolError, match="exceeding the .* limit"):
        await mcp.call_tool("extract_json", {"text": huge, "json_schema": {"type": "object"}})


@pytest.mark.asyncio
async def test_extract_json_happy_path(mcp, monkeypatch):
    fake_chat = AsyncMock(return_value=make_fake_response('{"name": "Ming", "age": 28}'))
    monkeypatch.setattr(extract_json, "chat", fake_chat)

    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "required": ["name", "age"],
    }
    result = await mcp.call_tool("extract_json", {"text": "Ming is 28.", "json_schema": schema})

    assert fake_chat.await_args.kwargs["format"] == schema
    assert fake_chat.await_args.kwargs["options"]["temperature"] == 0
    assert "Ming" in str(result)


@pytest.mark.asyncio
async def test_extract_json_raises_tool_error_on_invalid_json(mcp, monkeypatch):
    fake_chat = AsyncMock(return_value=make_fake_response("not json at all"))
    monkeypatch.setattr(extract_json, "chat", fake_chat)

    with pytest.raises(ToolError):
        await mcp.call_tool("extract_json", {"text": "x", "json_schema": {"type": "object"}})


@pytest.mark.parametrize(
    "payload",
    [
        "{}",
        '{"n":"private-value"}',
        '{"n":true}',
        '{"n":1.5}',
        '{"n":1,"n":2}',
        '{"n":1,"other":NaN}',
        '{"n":1,"other":1e999}',
        "[]",
    ],
)
async def test_extract_json_rejects_invalid_results(mcp, monkeypatch, payload):
    monkeypatch.setattr(
        extract_json, "chat", AsyncMock(return_value=make_fake_response(payload))
    )
    schema = {"required": ["n"], "properties": {"n": {"type": "integer"}}}
    with pytest.raises(ToolError) as error:
        await mcp.call_tool(
            "extract_json", {"text": "private-input", "json_schema": schema}
        )
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "private-invalid-type"},
        {"$schema": "https://invalid.example/private"},
        {"$ref": "https://invalid.example/private"},
    ],
)
async def test_extract_json_rejects_bad_schema_before_chat(mcp, monkeypatch, schema):
    fake = AsyncMock(return_value=make_fake_response("{}"))
    monkeypatch.setattr(extract_json, "chat", fake)
    with pytest.raises(ToolError) as error:
        await mcp.call_tool(
            "extract_json", {"text": "private-input", "json_schema": schema}
        )
    fake.assert_not_awaited()
    assert "private" not in str(error.value)


async def test_extract_json_accepts_local_reference(mcp, monkeypatch):
    schema = {
        "$defs": {"item": {"type": "integer"}},
        "properties": {"n": {"$ref": "#/$defs/item"}},
    }
    fake = AsyncMock(return_value=make_fake_response('{"n":12}'))
    monkeypatch.setattr(extract_json, "chat", fake)
    result = await mcp.call_tool("extract_json", {"text": "x", "json_schema": schema})
    assert "12" in str(result)


@pytest.mark.parametrize("ref", ["#/$defs/item", "#/$defs/missing"])
async def test_extract_json_checks_local_reference(mcp, monkeypatch, ref):
    schema = {
        "$defs": {"item": {"type": "integer"}},
        "properties": {"n": {"$ref": ref}},
    }
    fake = AsyncMock(return_value=make_fake_response('{"n":"private-value"}'))
    monkeypatch.setattr(extract_json, "chat", fake)
    with pytest.raises(ToolError) as error:
        await mcp.call_tool("extract_json", {"text": "x", "json_schema": schema})
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "schema",
    [
        {
            "components": {"code": {"type": "private-type"}},
            "properties": {"code": {"$ref": "#/components/code"}},
        },
        {"properties": {"optional": {"$ref": "#/$defs/missing"}}},
        {"type": "array"},
        {"$ref": "#"},
        {"$schema": 5},
        {"description": "x" * 32768},
        {"allOf": [{}] * 513},
        {"$defs": {"n": {"type": "array"}}, "$ref": "#/$defs/n"},
        {"title": "private-invalid", "$ref": "#/title"},
    ],
)
async def test_schema_errors_are_private_and_precede_inference(
    mcp, monkeypatch, schema
):
    fake = AsyncMock(return_value=make_fake_response('{"code":"private-output"}'))
    monkeypatch.setattr(extract_json, "chat", fake)
    with pytest.raises(ToolError) as error:
        await mcp.call_tool(
            "extract_json", {"text": "private-input", "json_schema": schema}
        )
    assert "private" not in str(error.value)
    fake.assert_not_awaited()


async def test_extract_json_allows_literal_ref_data(mcp, monkeypatch):
    fake = AsyncMock(return_value=make_fake_response('{"$ref":"label"}'))
    monkeypatch.setattr(extract_json, "chat", fake)
    schema = {"const": {"$ref": "label"}}
    result = await mcp.call_tool("extract_json", {"text": "x", "json_schema": schema})
    assert "label" in str(result)


async def test_extract_json_redacts_provider_error(mcp, monkeypatch):
    fake = AsyncMock(side_effect=extract_json.ResponseError("private-provider", 500))
    monkeypatch.setattr(extract_json, "chat", fake)
    with pytest.raises(ToolError, match="Ollama rejected") as error:
        await mcp.call_tool("extract_json", {"text": "x", "json_schema": {}})
    assert "private" not in str(error.value)
