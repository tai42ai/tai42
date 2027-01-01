"""Content sources, through their resource manager: ``load`` (scheme-disambiguated resolver,
no silent fallback), ``load_file`` (text vs MediaBlock), and ``resolve_image``
(an addressable image with its mime). Storage is an in-memory binary-native double."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import NoReturn

import httpx
import pytest
from fastmcp.utilities.types import Image
from tai42_contract.interactions import (
    MEDIA_ROUTE_PREFIX,
    MediaKind,
    MediaNotFoundError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
)
from tai42_contract.template import ImageReference

from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template import sources as sources_mod
from tai42_skeleton.template.errors import ContentNotLoadableError, NoStorageProviderError, SourceRefusedError
from tai42_skeleton.template.settings import file_loading_settings

from .._deployment_settings import set_public_base_url
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.served_references import unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates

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
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=deployment_media_id,
        load_served_media=unread_served_media,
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


# --- a served reference of this deployment -----------------------------------

_MEDIA_ID = "m" * 43
_PATH = f"{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}"
_PUBLIC_BASE = "https://cb.example"
_PRIVATE_BASE = "https://10.0.0.5:8443"

_EVERY_REFERENCE = pytest.mark.parametrize(
    ("base", "source"),
    [
        pytest.param(_PUBLIC_BASE, _PATH, id="public-path"),
        pytest.param(_PUBLIC_BASE, f"{_PUBLIC_BASE}{_PATH}", id="public-link"),
        pytest.param(_PRIVATE_BASE, _PATH, id="private-path"),
        pytest.param(_PRIVATE_BASE, f"{_PRIVATE_BASE}{_PATH}", id="private-link"),
        pytest.param(None, _PATH, id="no-address-path"),
    ],
)


@dataclass
class _ServedMediaStore:
    """The served media of a deployment: one item or the fault its read raises, and every read asked of it."""

    data: bytes = b"served text\n"
    mime: str = "text/plain"
    fault: Exception | None = None
    reads: list[tuple[str, int | None]] = field(default_factory=list)

    async def load(self, media_id: str, /, *, max_bytes: int | None) -> ServedMediaRecord:
        self.reads.append((media_id, max_bytes))
        if self.fault is not None:
            raise self.fault
        return ServedMediaRecord(mime=self.mime, data=self.data, kind=MediaKind.DOCUMENT, filename=None, expires_in=60)


def _serving_manager(monkeypatch: pytest.MonkeyPatch, served: _ServedMediaStore, base: str | None) -> ResourceManager:
    """A manager at the public address ``base`` that fails the test on a request or a stored id's use check."""

    async def no_request(url: str) -> NoReturn:
        raise AssertionError(f"{url} was asked of the guarded fetch")

    def no_stored_use(_holder: object = None) -> NoReturn:
        raise AssertionError("a stored id was asked for")

    set_public_base_url(monkeypatch, base)
    monkeypatch.setattr(sources_mod, "fetch_url", no_request)
    return ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=no_stored_use,
        deployment_media_id=deployment_media_id,
        load_served_media=served.load,
    )


@_EVERY_REFERENCE
async def test_a_served_reference_is_read_in_the_process(
    monkeypatch: pytest.MonkeyPatch, base: str | None, source: str
) -> None:
    served = _ServedMediaStore()
    manager = _serving_manager(monkeypatch, served, base)
    assert await manager.load(source) == (b"served text\n", "text/plain")
    assert await manager.load(source, with_mime=False) == (b"served text\n", "text/plain")
    assert await manager.load_file(source) == "served text\n"
    assert served.reads == [
        (_MEDIA_ID, None),
        (_MEDIA_ID, None),
        (_MEDIA_ID, file_loading_settings().max_bytes),
    ]


@_EVERY_REFERENCE
async def test_a_pending_media_is_not_found(monkeypatch: pytest.MonkeyPatch, base: str | None, source: str) -> None:
    manager = _serving_manager(monkeypatch, _ServedMediaStore(fault=MediaNotFoundError("stored media not found")), base)
    for read in (manager.load, manager.load_file):
        with pytest.raises(FileNotFoundError) as caught:
            await read(source)
        assert _MEDIA_ID not in str(caught.value)


async def test_a_served_media_over_the_cap_is_not_loadable(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serving_manager(monkeypatch, _ServedMediaStore(fault=MediaTooLargeError("too large")), None)
    cap = file_loading_settings().max_bytes
    with pytest.raises(ContentNotLoadableError, match=f"over the {cap}-byte FILE_LOADING_MAX_BYTES cap"):
        await manager.load_file(_PATH)


async def test_a_served_media_with_no_storage_provider_answers_as_a_stored_id_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _serving_manager(
        monkeypatch, _ServedMediaStore(fault=MediaStoreUnavailableError("media store unavailable")), None
    )
    for read in (manager.load, manager.load_file):
        with pytest.raises(NoStorageProviderError):
            await read(_PATH)


async def test_a_fault_of_the_served_media_store_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serving_manager(monkeypatch, _ServedMediaStore(fault=ConnectionError("store down")), None)
    for read in (manager.load, manager.load_file):
        with pytest.raises(ConnectionError, match="store down"):
            await read(_PATH)


@pytest.mark.parametrize("base", [_PUBLIC_BASE, _PRIVATE_BASE, None])
async def test_another_hosts_served_link_goes_to_the_guarded_fetch(
    monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    link = f"https://other.example{_PATH}"
    fetched: list[str] = []

    async def fetch(url: str) -> tuple[bytes, str | None]:
        fetched.append(url)
        return b"remote text\n", "text/plain"

    served = _ServedMediaStore()
    manager = _serving_manager(monkeypatch, served, base)
    monkeypatch.setattr(sources_mod, "fetch_url", fetch)
    assert await manager.load(link) == (b"remote text\n", "text/plain")
    assert await manager.load_file(link) == "remote text\n"
    assert fetched == [link, link]
    assert served.reads == []


async def test_resolve_image_reads_the_path_of_a_served_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serving_manager(monkeypatch, _ServedMediaStore(data=_PNG, mime="image/png"), None)
    ref = await manager.resolve_image(_PATH)
    expected = "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")
    assert ref == ImageReference(url=expected, mime="image/png")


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
