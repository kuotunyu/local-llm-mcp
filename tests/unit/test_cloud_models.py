"""Ollama cloud models must be refused before any private text is sent.

A real `ollama.AsyncClient` talks to a fake httpx transport that records every
request, so these tests see exactly what would reach Ollama without needing one.
"""

from __future__ import annotations

import functools
import json
from unittest.mock import AsyncMock

import httpx
import ollama
import pytest
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from local_llm_mcp import resources
from local_llm_mcp.ollama_client import _has_cloud_tag
from local_llm_mcp.tools import (
    ask_local,
    extract_json,
    list_local_models,
    pull_model,
    summarize_private,
    translate_private,
)

REMOTE = {"remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b"}
DIGEST = "0123456789abcdef" * 4
TAGS = [
    {"name": "llama3:8b", "model": "llama3:8b", "size": 1},
    {"name": "gpt-oss:120b-cloud", "model": "gpt-oss:120b-cloud", "size": 1, **REMOTE},
    # A cloud model saved under a name that no longer says "cloud".
    {"name": "my-notes:latest", "model": "my-notes:latest", "digest": DIGEST, "size": 1, **REMOTE},
]
REPLIES = {
    "/api/tags": {"models": TAGS},
    "/api/show": {"model_info": {"llama.context_length": 8192}},
    "/api/chat": {"message": {"role": "assistant", "content": "local answer"}},
    "/api/pull": {"status": "success"},
}
PRIVATE_CALLS = [
    ("ask_local", {"prompt": "private"}),
    ("summarize_private", {"text": "private"}),
    ("translate_private", {"text": "private", "target_lang": "en"}),
    ("extract_json", {"text": "private", "json_schema": {"type": "object"}}),
]


@pytest.fixture
def mcp(monkeypatch):
    monkeypatch.setattr(Context, "debug", AsyncMock())  # see test_tools.py
    server = FastMCP("test-server")
    for module in (
        ask_local,
        summarize_private,
        translate_private,
        extract_json,
        list_local_models,
        pull_model,
        resources,
    ):
        module.register(server)
    return server


def use_transport(monkeypatch, handler) -> None:
    client = functools.partial(ollama.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(ollama, "AsyncClient", client)


@pytest.fixture
def requested(monkeypatch) -> list[str]:
    """Paths requested from the fake Ollama, in order."""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=REPLIES[request.url.path])

    use_transport(monkeypatch, handler)
    return paths


@pytest.mark.parametrize(
    "model",
    [
        "gemma4:cloud",
        "gpt-oss:120b-cloud",
        "my-notes",
        "library/My-Notes:latest",
        # The ID that `ollama list` prints, and the longer spellings of it.
        DIGEST[:12],
        f"sha256:{DIGEST}",
        f"sha256-{DIGEST.upper()}",
        f"{DIGEST[:12]}:latest",
        f"registry.ollama.ai/library/{DIGEST[:12]}",
        f"ggml:{DIGEST[:12]}",
    ],
)
@pytest.mark.parametrize(("tool", "arguments"), PRIVATE_CALLS)
@pytest.mark.asyncio
async def test_private_tools_refuse_cloud_models_before_sending_text(mcp, requested, tool, arguments, model):
    with pytest.raises(ToolError, match="refuses it"):
        await mcp.call_tool(tool, {**arguments, "model": model})
    assert "/api/chat" not in requested


@pytest.mark.asyncio
async def test_local_model_still_answers(mcp, requested):
    result = await mcp.call_tool("ask_local", {"prompt": "hi", "model": "llama3:8b"})
    assert "local answer" in str(result)
    assert requested == ["/api/tags", "/api/chat"]


@pytest.mark.asyncio
async def test_private_tools_say_what_the_mcp_client_still_sees(mcp):
    descriptions = {tool.name: tool.description for tool in await mcp.list_tools()}
    for tool, _ in PRIVATE_CALLS:
        assert "client, and the model behind it, still sees" in " ".join(descriptions[tool].split())


@pytest.mark.parametrize("model", ["gemma4:cloud", "my-notes"])
@pytest.mark.asyncio
async def test_pull_model_refuses_cloud_models(mcp, requested, model):
    with pytest.raises(ToolError, match="refuses it"):
        await mcp.call_tool("pull_model", {"model": model})
    assert "/api/pull" not in requested


@pytest.mark.asyncio
async def test_pull_model_still_downloads_a_model_that_is_not_listed_yet(mcp, requested):
    result = await mcp.call_tool("pull_model", {"model": "qwen2.5:3b"})
    assert "pulled successfully" in str(result)
    assert requested == ["/api/tags", "/api/pull"]


@pytest.mark.asyncio
async def test_model_lists_leave_out_cloud_models(mcp, requested):
    listed = str(await mcp.call_tool("list_local_models", {}))
    assert "llama3:8b" in listed
    assert "gpt-oss" not in listed
    assert "my-notes" not in listed

    (resource,) = await mcp.read_resource("models://local")
    assert [entry["name"] for entry in json.loads(resource.content)] == ["llama3:8b"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [*PRIVATE_CALLS, ("pull_model", {"model": "llama3:8b"}), ("list_local_models", {})],
)
@pytest.mark.asyncio
async def test_ollama_not_running_keeps_its_own_message(mcp, monkeypatch, tool, arguments):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    use_transport(monkeypatch, handler)
    with pytest.raises(ToolError, match="Cannot reach Ollama"):
        await mcp.call_tool(tool, arguments)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemma4:cloud", True),
        ("gemma4:CLOUD ", True),
        ("gpt-oss:120b-cloud", True),
        ("my-cloud", False),  # the name, not the tag
        ("my-cloud:8b", False),
        ("cwchang/llama3-taide-lx-8b-chat-alpha1", False),
        ("localhost:5000/team/word-cloud", False),  # the colon belongs to the registry port
    ],
)
def test_cloud_tag_detection(model, expected):
    assert _has_cloud_tag(model) is expected
