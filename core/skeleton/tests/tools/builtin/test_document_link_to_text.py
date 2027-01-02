"""The ``document_link_to_text`` builtin: a thin pass-through to
``ResourceManager.load_file`` that accepts a url OR a resource id and returns text
OR a media block, forwarding the source verbatim and never swallowing an error.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastmcp.utilities.types import Image

from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.template import ContentNotLoadableError
from tai42_skeleton.tools.builtin import document_link_to_text as builtin_document_link_to_text

from ..._fakes.content_fixtures import FILES_INSTALL_LINE, LOCKED_PDF_MESSAGE, locked_pdf
from ..._fakes.memory_storage import InMemoryBytesStorage
from ..._fakes.resource_loader import ScriptedResourceLoader
from ..._fakes.served_references import no_media_of_this_deployment, unread_served_media
from ..._fakes.stored_use import EveryStoredIdUsable
from ..._fakes.template_holders import app_held_templates


class _Storage:
    def __init__(self, resource_manager: ScriptedResourceLoader) -> None:
        self.resource_manager = resource_manager


class _FakeApp:
    def __init__(self, resource_manager: ScriptedResourceLoader) -> None:
        self.storage = _Storage(resource_manager)


async def test_document_link_to_text_returns_text_for_url(bind_app) -> None:
    manager = ScriptedResourceLoader(loaded="downloaded file body")
    bind_app(_FakeApp(manager))

    result = await builtin_document_link_to_text.document_link_to_text("https://example.com/doc.txt")

    assert result == "downloaded file body"
    assert manager.load_calls == ["https://example.com/doc.txt"]


async def test_document_link_to_text_returns_media_for_resource_id(bind_app) -> None:
    block = Image(data=b"\x89PNG\r\n", format="png")
    manager = ScriptedResourceLoader(loaded=block)
    bind_app(_FakeApp(manager))

    result = await builtin_document_link_to_text.document_link_to_text("images/logo.png")

    assert result is block
    assert manager.load_calls == ["images/logo.png"]


async def test_document_link_to_text_propagates_error(bind_app) -> None:
    manager = ScriptedResourceLoader(raise_exc=ValueError("Unsupported file type"))
    bind_app(_FakeApp(manager))

    with pytest.raises(ValueError, match="Unsupported file type"):
        await builtin_document_link_to_text.document_link_to_text("blob.bin")


async def test_document_link_to_text_rejects_traversal_id(bind_app) -> None:
    # document_link_to_text funnels through ResourceManager.load's empty-scheme branch, so the
    # read-side guard fires on a traversal storage id before any storage read.
    from tai42_kit.template.path_guard import UnsafeTemplatePathError

    from tai42_skeleton.storage import StorageRegistry
    from tai42_skeleton.template import ResourceManager

    from ..._fakes.memory_storage import InMemoryTextStorage

    registry = StorageRegistry()
    registry.register_storage(InMemoryTextStorage)
    real_manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    bind_app(SimpleNamespace(storage=SimpleNamespace(resource_manager=real_manager)))

    with pytest.raises(UnsafeTemplatePathError):
        await builtin_document_link_to_text.document_link_to_text("../x")


def _bind_recording(bind_app, objects: dict[str, bytes]) -> InMemoryBytesStorage:
    from tai42_skeleton.template import ResourceManager

    provider = InMemoryBytesStorage(objects)
    manager = ResourceManager(
        provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    bind_app(SimpleNamespace(storage=SimpleNamespace(resource_manager=manager)))
    return provider


async def test_document_link_to_text_raises_an_extractors_failure_with_its_text(bind_app) -> None:
    _bind_recording(bind_app, {"docs/locked.pdf": locked_pdf()})
    with pytest.raises(ContentNotLoadableError) as caught:
        await builtin_document_link_to_text.document_link_to_text("docs/locked.pdf")
    assert str(caught.value) == LOCKED_PDF_MESSAGE


@pytest.mark.usefixtures("files_extra_missing")
async def test_document_link_to_text_without_the_files_extra_is_the_501(bind_app) -> None:
    provider = _bind_recording(bind_app, {"a.txt": b"hello"})
    with pytest.raises(NotSupportedError) as caught:
        await builtin_document_link_to_text.document_link_to_text("a.txt")
    assert caught.value.message == FILES_INSTALL_LINE
    assert caught.value.status == 501
    assert provider.calls == []
