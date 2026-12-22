"""Thin wrapper around the official `ollama` Python client.

Centralizes: the httpx timeout (the upstream client defaults to `timeout=None`,
i.e. wait forever), the `num_ctx` default, and
translation of transport-level failures into the structured `ToolError`
subclasses in errors.py so tool code never has to catch raw httpx/ollama
exceptions itself.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx
import ollama

from . import settings
from .errors import (
    CloudModelRefusedError,
    ModelNotFoundError,
    OllamaTimeoutError,
    OllamaUnavailableError,
)


def build_client() -> ollama.AsyncClient:
    return ollama.AsyncClient(
        host=settings.OLLAMA_HOST,
        timeout=httpx.Timeout(settings.OLLAMA_READ_TIMEOUT, connect=settings.OLLAMA_CONNECT_TIMEOUT),
    )


def _has_cloud_tag(model: str) -> bool:
    """`gemma4:cloud` and `gpt-oss:120b-cloud` run in Ollama's cloud, pulled or not."""
    tag = model.rpartition(":")[2].strip().lower() if ":" in model else ""
    return tag == "cloud" or ("/" not in tag and tag.endswith("-cloud"))


def _is_remote(entry: dict[str, Any]) -> bool:
    """Whether a raw /api/tags entry runs elsewhere. The remote_* fields also catch
    a cloud model that was saved under another name."""
    return bool(entry.get("remote_host") or entry.get("remote_model")) or _has_cloud_tag(entry["model"])


def _full_name(model: str) -> str:
    """Spell a name the way /api/tags does: scheme, default host and namespace
    dropped, default tag added. Ollama ignores case, so this does too."""
    name = model.strip().lower().rpartition("://")[2]
    for prefix in ("registry.ollama.ai/", "ollama.com/", "library/"):
        name = name.removeprefix(prefix)
    return name if ":" in name.rpartition("/")[2] else f"{name}:latest"


# How Ollama accepts a model ID, like the one `ollama list` prints: 12 to 64 characters of
# the digest, with an optional sha256 or runner prefix (manifest/paths.go, model_resolver.go).
_DIGEST_NAME = re.compile(
    r"(?:(?:mlx|mlxrunner|ggml|llamacpp|llama\.cpp|llama-cpp|llama_cpp):)?(?:sha256[:-])?([0-9a-f]{12,64})"
)


def _names(entry: dict[str, Any], model: str) -> bool:
    """Whether `model` refers to this raw /api/tags entry, by name or by digest."""
    name = _full_name(model)
    if _full_name(entry["model"]) == name:
        return True
    digest = _DIGEST_NAME.fullmatch(name.removesuffix(":latest"))
    return bool(digest) and entry.get("digest", "").removeprefix("sha256:").startswith(digest[1])


async def _list_raw(client: ollama.AsyncClient) -> list[dict[str, Any]]:
    # client.list() drops remote_host / remote_model (checked against 0.6.2), so read
    # the JSON itself. _request_raw keeps the client's host, timeout and error handling.
    response = await client._request_raw("GET", "/api/tags")
    return response.json()["models"]


async def ensure_local(client: ollama.AsyncClient, model: str) -> None:
    """Raise unless `model` runs on the configured Ollama host itself.

    Ollama forwards cloud models to ollama.com even when OLLAMA_HOST is local, so this
    runs before any text is sent. A model that is not listed passes: Ollama answers
    404 for it, and pull_model may still download it.
    """
    if _has_cloud_tag(model):
        raise CloudModelRefusedError(model)
    for entry in await _list_raw(client):
        if _names(entry, model) and _is_remote(entry):
            raise CloudModelRefusedError(model)


async def chat(
    client: ollama.AsyncClient,
    *,
    tool_name: str,
    model: str,
    messages: list[dict[str, str]],
    options: dict[str, Any] | None = None,
    format: str | dict[str, Any] | None = None,
) -> ollama.ChatResponse:
    """Call `client.chat()` with num_ctx defaulted in, translating failures.
    Cloud models are refused before any message is sent."""
    merged_options = {"num_ctx": settings.DEFAULT_NUM_CTX, **(options or {})}
    try:
        await ensure_local(client, model)
        return await client.chat(
            model=model,
            messages=messages,
            options=merged_options,
            format=format,
        )
    except httpx.TimeoutException as exc:
        raise OllamaTimeoutError(tool_name, settings.OLLAMA_READ_TIMEOUT) from exc
    except ConnectionError as exc:
        # The `ollama` client itself catches httpx.ConnectError and re-raises as the
        # builtin ConnectionError (see ollama._client._request_raw) — NOT httpx.ConnectError,
        # so that's what we must catch here. Verified against the installed 0.6.2 source.
        raise OllamaUnavailableError(settings.OLLAMA_HOST) from exc
    except ollama.ResponseError as exc:
        if exc.status_code == 404:
            raise ModelNotFoundError(model) from exc
        raise


def _context_length(model_info: dict[str, Any] | None) -> int | None:
    """Ollama exposes context length under an architecture-prefixed key (e.g.
    'llama.context_length', 'qwen3.context_length') — there is no fixed key
    name, so scan for one ending in '.context_length'.
    """
    if not model_info:
        return None
    for key, value in model_info.items():
        if key.endswith(".context_length"):
            return value
    return None


async def list_local_models_info(client: ollama.AsyncClient) -> list[dict[str, Any]]:
    """Local model catalogue with parameter size, quantization, family, and
    context length. Cloud models are left out. Shared by the list_local_models
    tool and the models://local resource so the two primitives never drift apart."""
    try:
        local = [entry for entry in await _list_raw(client) if not _is_remote(entry)]
        listing = ollama.ListResponse.model_validate({"models": local})
        shows = await asyncio.gather(*(client.show(entry.model) for entry in listing.models))
    except ConnectionError as exc:
        raise OllamaUnavailableError(settings.OLLAMA_HOST) from exc

    result = []
    for entry, show in zip(listing.models, shows):
        details = entry.details
        result.append(
            {
                "name": entry.model,
                "parameter_size": details.parameter_size if details else None,
                "quantization_level": details.quantization_level if details else None,
                "family": details.family if details else None,
                "context_length": _context_length(show.modelinfo),
                "size_bytes": int(entry.size) if entry.size is not None else None,
            }
        )
    return result
