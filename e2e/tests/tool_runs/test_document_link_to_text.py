"""The ``document_link_to_text`` builtin tool loads a resource from a storage id and
from an http(s) url and returns its extracted text.

Drives the real tool through the real MCP door on ``core_stack`` (which mounts the
tool and registers the active storage provider): a storage-id source is read back
through the provider, and a loopback-url source is fetched through the SSRF-pinned
url guard (the ``127.0.0.0/8`` range the base env allows). Both assert the loaded
text against exactly what was seeded/served — the tool actually parsed the bytes."""

from __future__ import annotations

import base64
from collections.abc import Callable

import pytest
from fastmcp.client.client import CallToolResult

from tai42_e2e.content_samples import locked_pdf, locked_pdf_message
from tai42_e2e.recording_proxy import TargetServer
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("setting:tool:document_link_to_text")


def _result_text(result: CallToolResult) -> str:
    """The concatenated text of an MCP result's content blocks. ``document_link_to_text``
    returns ``str | MediaBlock`` — a union carries no structured-output schema, so
    the loaded text rides text content blocks (``result.data`` is ``None``)."""
    return "".join(getattr(block, "text", "") for block in (result.content or []))


@pytest.mark.needs("kind:storage")
async def test_document_link_to_text_reads_storage_resource(core_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = core_stack.api()
    resource_id = f"{uniq('doc')}.txt"
    content = f"The storage document body marker is {uniq('smark')}."

    stored = await api.post("/api/storage/resources", json={"id": resource_id, "content_text": content})
    assert stored == {"id": resource_id, "stored": True}

    async with core_stack.mcp() as mcp:
        result = await mcp.call_tool("document_link_to_text", {"source": resource_id})

    text = _result_text(result)
    assert content in text, f"document_link_to_text did not return the seeded text: {text!r}"


@pytest.mark.needs("helper:target-server", "setting:TAI_URL_GUARD_ALLOW_CIDRS=loopback")
async def test_document_link_to_text_fetches_loopback_url(
    core_stack: TaiStack, target_server: TargetServer, uniq: Callable[[str], str]
) -> None:
    marker = uniq("umark")
    url = f"{target_server.url}/doc.txt?body={marker}"
    before = sum(1 for record in target_server.records if record.path == "/doc.txt")

    async with core_stack.mcp() as mcp:
        result = await mcp.call_tool("document_link_to_text", {"source": url})

    text = _result_text(result)
    assert marker in text, f"document_link_to_text did not return the served text: {text!r}"
    after = sum(1 for record in target_server.records if record.path == "/doc.txt")
    assert after == before + 1, "the guarded fetch never reached the target server"


@pytest.mark.needs("kind:storage")
async def test_document_link_to_text_on_a_locked_pdf_returns_the_extraction_error(
    core_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = core_stack.api()
    resource_id = f"{uniq('docs')}/locked.pdf"
    content = base64.b64encode(locked_pdf()).decode()
    await api.post("/api/storage/resources", json={"id": resource_id, "content_base64": content})
    try:
        async with core_stack.mcp() as mcp:
            result = await mcp.call_tool("document_link_to_text", {"source": resource_id}, raise_on_error=False)
        assert result.is_error
        assert locked_pdf_message(resource_id) in _result_text(result)
    finally:
        await api.delete(f"/api/storage/resources/{resource_id}")
