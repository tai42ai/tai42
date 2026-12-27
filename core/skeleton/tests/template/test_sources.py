"""Content sources, through their resource manager: ``load`` (scheme-disambiguated resolver,
no silent fallback), ``load_file`` (text vs MediaBlock), and ``resolve_image``
(an addressable image with its mime). Storage is an in-memory binary-native double."""

from __future__ import annotations

import base64

import httpx
import pytest
from fastmcp.utilities.types import Image
from tai42_contract.template import ImageReference

from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template import sources as sources_mod
from tai42_skeleton.template.errors import SourceRefusedError

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates, app_held_through_store, app_write_referee

# A 1x1 transparent PNG — real bytes so Magika classifies it as an image.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _manager(items: dict[str, bytes] | None = None) -> ResourceManager:
    return _manager_over(InMemoryBytesStorage(items))


def _manager_over(store: InMemoryBytesStorage) -> ResourceManager:
    registry = StorageRegistry()
    registry.register_storage(lambda: store)  # type: ignore[arg-type]
    return ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_through_store=app_held_through_store,
        write_referee=app_write_referee,
        stored_uses=EveryStoredIdUsable,
    )


# --- load: scheme disambiguation --------------------------------------------


async def test_load_http_routes_to_fetch_url(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str | None]:
        assert url == "https://example.com/a.bin"
        return b"remote-bytes", "application/octet-stream"

    monkeypatch.setattr(sources_mod, "fetch_url", fake_fetch)
    manager = _manager()
    assert await manager.load("https://example.com/a.bin") == (b"remote-bytes", "application/octet-stream")


async def test_load_data_uri_is_decoded() -> None:
    manager = _manager()
    data, mime = await manager.load("data:text/plain;base64,aGVsbG8=")
    assert data == b"hello"
    assert mime == "text/plain"


async def test_load_storage_id_reads_bytes_and_mime() -> None:
    store = InMemoryBytesStorage()
    store.put("docs/note.txt", b"body", "text/plain")
    data, mime = await _manager_over(store).load("docs/note.txt")
    assert data == b"body"
    assert mime == "text/plain"


async def test_load_missing_storage_id_raises_filenotfound_not_swallowed() -> None:
    manager = _manager({"present.txt": b"x"})
    with pytest.raises(FileNotFoundError, match=r"absent\.txt"):
        await manager.load("absent.txt")


@pytest.mark.parametrize("source", ["file:///etc/passwd", "ftp://host/x", "weird/id://escape"])
async def test_load_rejects_ambiguous_source(source: str) -> None:
    manager = _manager()
    with pytest.raises(SourceRefusedError, match="Cannot resolve source"):
        await manager.load(source)


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("data:text/plain", "missing ','"),
        ("data:text/plain;base64,a", "Cannot read the data: address"),
        ("http://127.0.0.1/x", "Set TAI_URL_GUARD_ALLOW_CIDRS"),
        ("http://[broken/x", "Invalid IPv6 URL"),
        ("http://host:port/x", "Invalid port"),
        ("http://", "missing"),
    ],
)
async def test_load_refuses_an_address_it_reads_nothing_from_with_the_reason(source: str, reason: str) -> None:
    manager = _manager()
    for read in (manager.load, manager.load_file):
        with pytest.raises(SourceRefusedError, match=reason):
            await read(source)


async def test_load_passes_on_the_failure_of_a_server_the_address_reaches(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreachable(url: str) -> tuple[bytes, str | None]:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(sources_mod, "fetch_url", unreachable)
    with pytest.raises(httpx.ConnectError):
        await _manager().load("https://example.com/a.bin")


# --- load_file: text vs MediaBlock ------------------------------------------


async def test_load_file_returns_text_for_document() -> None:
    manager = _manager({"note.txt": b"the quick brown fox\n"})
    result = await manager.load_file("note.txt")
    assert result == "the quick brown fox\n"


async def test_load_file_returns_media_block_for_image() -> None:
    manager = _manager({"logo.png": _PNG})
    result = await manager.load_file("logo.png")
    assert isinstance(result, Image)


# --- resolve_image: an addressable image with its asserted mime ---------------


async def test_resolve_image_passes_through_public_image_url_with_its_suffix_mime() -> None:
    manager = _manager()
    ref = await manager.resolve_image("https://example.com/pic.png")
    assert ref == ImageReference(url="https://example.com/pic.png", mime="image/png")


async def test_resolve_image_url_indeterminable_suffix_passes_through_with_no_mime() -> None:
    manager = _manager()
    ref = await manager.resolve_image("https://example.com/pic")
    assert ref == ImageReference(url="https://example.com/pic", mime=None)


async def test_resolve_image_non_image_url_raises() -> None:
    manager = _manager()
    with pytest.raises(ValueError, match="requires an image"):
        await manager.resolve_image("https://example.com/notes.txt")


async def test_resolve_image_passes_through_image_data_uri_with_its_mediatype() -> None:
    manager = _manager()
    uri = "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")
    ref = await manager.resolve_image(uri)
    assert ref == ImageReference(url=uri, mime="image/png")


async def test_resolve_image_non_image_data_uri_raises() -> None:
    manager = _manager()
    with pytest.raises(ValueError, match="requires an image"):
        await manager.resolve_image("data:text/plain;base64,aGk=")


async def test_resolve_image_storage_id_emits_base64_data_uri() -> None:
    store = InMemoryBytesStorage()
    store.put("logo.png", _PNG, "image/png")
    ref = await _manager_over(store).resolve_image("logo.png")
    expected = "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")
    assert ref == ImageReference(url=expected, mime="image/png")


async def test_resolve_image_non_image_storage_id_raises() -> None:
    manager = _manager({"notes.txt": b"hi"})
    with pytest.raises(ValueError, match="requires an image"):
        await manager.resolve_image("notes.txt")


async def test_resolve_image_raw_bytes_emits_base64_data_uri() -> None:
    manager = _manager()
    ref = await manager.resolve_image(_PNG)
    assert ref.mime == "image/png"
    assert ref.url.startswith("data:image/png;base64,")
    assert base64.b64decode(ref.url.split(",", 1)[1]) == _PNG


async def test_resolve_image_non_image_bytes_raises() -> None:
    manager = _manager()
    with pytest.raises(ValueError, match="requires an image"):
        await manager.resolve_image(b"just some plain text bytes, not an image")
