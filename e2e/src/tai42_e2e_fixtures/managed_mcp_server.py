"""A self-contained managed MCP server the fixtures launch over stdio or http.

The fixture connector descriptors (built in ``tai42_e2e.manifests``) point a sub-service's
``mcp_server`` at this module, so the connectors engine spawns it as a stdio child on
connect and its tools bind onto the fleet's MCP surface. Launched as ``python -m
tai42_e2e_fixtures.managed_mcp_server`` — no network, no package index, no ``uvx``.

The MCP-connection-resilience scenario launches the SAME server over streamable-http on a
fixed loopback port it owns (``--transport http --port <p>``), so the test binds a manifest
``mcp`` entry at ``http://127.0.0.1:<p>/mcp``, then SIGKILLs and restarts the process
mid-test to drive the real disconnect/reconnect shapes the dispatch seam must survive.

A REAL FastMCP server, never a mock. It carries no connector auth glue: the injected OAuth
token (via ``_meta``) and no-auth ``config_values`` (via env) are handled engine-side of the
wire contract. ``reflect_env`` exposes the injected ``config_values`` so a scenario can read
one back. ``ping`` advertises a display title and a read-only hint, so a scenario can read
them back from the fleet's own MCP listing of the bound tool. ``media`` answers MCP content
holding media in the form its argument names, so a scenario reads what the fleet made of it.
``pause`` answers as late as it is asked to, and its list argument nests its input schema two
levels deep, one more than every other tool's."""

from __future__ import annotations

import argparse
import os
from typing import Literal

import anyio
from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations

from tai42_e2e_fixtures.media_results import (
    CAPTION,
    IMAGE_ANNOTATIONS,
    PDF_BASE64,
    PDF_URI,
    PLAIN_BASE64,
    PLAIN_URI,
    PNG_BASE64,
    PNG_URI,
    STRUCTURED,
    WAV_BASE64,
    WAV_URI,
    audio_content,
    blob_resource,
    image_content,
    text_content,
    text_resource,
)

mcp = FastMCP("e2e-managed-mcp")

PING_TITLE = "Ping"
PING_ANNOTATIONS = ToolAnnotations(readOnlyHint=True)


# Every tool returns an object (never a bare scalar): FastMCP wraps a scalar under
# ``{"result": ...}``, which the connector proxy's asymmetric schema-unwrap double-wraps
# and output-schema validation rejects. No key is named ``result`` (the proxy unwrap treats
# it specially).


@mcp.tool(title=PING_TITLE, annotations=PING_ANNOTATIONS)
def ping() -> dict:
    """Return the known object ``{"ok": "pong"}`` — the trivially-callable liveness
    tool a scenario calls to prove the managed server launched and serves."""
    return {"ok": "pong"}


@mcp.tool
def echo(payload: str) -> dict:
    """Return ``{"echoed": payload}`` — proves argument round-tripping across the
    managed stdio transport."""
    return {"echoed": payload}


@mcp.tool
def reflect_env(key: str) -> dict:
    """Return ``{"value": <env[key]>}`` (``""`` if unset).

    A no-auth connection's ``config_values`` are injected into the launch env on
    the stdio transport, so a scenario reads an injected config value back through
    this tool."""
    return {"value": os.environ.get(key, "")}


@mcp.tool
async def pause(steps: list[float]) -> dict:
    """Wait each of ``steps`` seconds in turn, then return ``{"paused": <their sum>}``."""
    for step in steps:
        await anyio.sleep(step)
    return {"paused": sum(steps)}


MountedMediaForm = Literal[
    "image",
    "text-and-image",
    "audio",
    "structured-and-image",
    "structured-image-and-text",
    "text-resource-and-image",
    "annotated-image",
    "blob-pdf",
    "blob-png",
    "blob-text",
    "blob-audio",
    "error-image",
    "error-audio",
]


def _media_result(form: MountedMediaForm) -> ToolResult:
    match form:
        case "image":
            return ToolResult(content=[image_content()])
        case "text-and-image":
            return ToolResult(content=[text_content(CAPTION), image_content()])
        case "audio":
            return ToolResult(content=[audio_content()])
        case "structured-and-image":
            return ToolResult(content=[image_content()], structured_content=STRUCTURED)
        case "structured-image-and-text":
            return ToolResult(content=[image_content(), text_content(CAPTION)], structured_content=STRUCTURED)
        case "text-resource-and-image":
            return ToolResult(content=[text_resource(), image_content()])
        case "annotated-image":
            return ToolResult(content=[image_content(IMAGE_ANNOTATIONS)])
        case "blob-pdf":
            return ToolResult(content=[blob_resource(PDF_URI, "application/pdf", PDF_BASE64)])
        case "blob-png":
            return ToolResult(content=[blob_resource(PNG_URI, "image/png", PNG_BASE64)])
        case "blob-text":
            return ToolResult(content=[blob_resource(PLAIN_URI, "text/plain", PLAIN_BASE64)])
        case "blob-audio":
            return ToolResult(content=[blob_resource(WAV_URI, "audio/wav", WAV_BASE64)])
        case "error-image":
            return ToolResult(content=[image_content()], is_error=True)
        case "error-audio":
            return ToolResult(content=[audio_content()], is_error=True)


@mcp.tool
def media(form: MountedMediaForm) -> ToolResult:
    """Answer MCP content holding media in the form ``form`` names."""
    return _media_result(form)


if __name__ == "__main__":
    # ``show_banner=False`` keeps the FastMCP banner off the child's stderr — it is
    # spawned as a managed child, never run interactively. ``stdio`` is the default so a
    # bare ``-m`` launch (the connector fixtures) is unchanged; ``http`` binds a fixed
    # loopback port the resilience scenario owns.
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if args.transport == "http":
        if args.port <= 0:
            parser.error("--transport http requires a positive --port")
        mcp.run(transport="http", host=args.host, port=args.port, show_banner=False)
    else:
        mcp.run(transport="stdio", show_banner=False)
