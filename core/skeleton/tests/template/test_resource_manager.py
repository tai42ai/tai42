"""ResourceManager tests: dead by default (raises loudly with no provider) and
renders through a registered in-memory Storage provider."""

from __future__ import annotations

import mimetypes

import pytest
from tai42_contract.storage import ObjectStat, Storage
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import NoStorageProviderError, ResourceManager

from .._fakes.listing import keys_under
from .._fakes.template_holders import app_held_templates, app_write_refused_by


class _InMemoryStorage(Storage):
    def __init__(self, items: dict[str, str] | None = None) -> None:
        self.items: dict[str, str] = dict(items or {})

    async def load(self, path: str) -> str:
        try:
            return self.items[path]
        except KeyError as exc:
            raise FileNotFoundError(path) from exc

    async def list(self, directory: str | None = None) -> list[str]:
        return keys_under(sorted(self.items), directory)

    async def upload(self, path: str, content: str) -> None:
        self.items[path] = content

    async def delete(self, path: str) -> None:
        self.items.pop(path, None)

    async def delete_dir(self, path: str) -> None:
        prefix = path.rstrip("/") + "/"
        for key in [k for k in self.items if k.startswith(prefix)]:
            del self.items[key]

    async def stat(self, path: str) -> ObjectStat:
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=len(await self.load_bytes(path)))

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        return (await self.load_bytes(path))[start : start + length]


async def test_dead_by_default_raises_loudly() -> None:
    """An unconfigured manager (no provider) raises a clear error on use —
    never a silent no-op."""
    manager = ResourceManager(
        StorageRegistry().provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )  # provider is None

    with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
        await manager.fetch_template("greeting.j2")

    with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
        await manager.list_resources()


async def test_render_by_id_with_registered_provider() -> None:
    """A registered in-memory provider serves templates the manager renders."""
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(_InMemoryStorage):
        def __init__(self) -> None:
            super().__init__({"greeting.j2": "Hello {{ name }}!"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    rendered = await manager.render_by_id("greeting.j2", {"name": "World"})
    assert rendered == "Hello World!"


async def test_render_by_content_needs_no_provider() -> None:
    """Inline content renders without touching storage, even unconfigured."""
    manager = ResourceManager(
        StorageRegistry().provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    rendered = await manager.render_templated_text(TemplatedText(content="Hi {{ who }}", kwargs={"who": "there"}))
    assert rendered == "Hi there"


async def test_upload_then_render() -> None:
    """A template uploaded through the manager is rendered back by id."""
    registry = StorageRegistry()
    registry.register_storage(_InMemoryStorage)

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    await manager.upload_template("msg.j2", "Count: {{ n }}")
    rendered = await manager.render_by_id("msg.j2", {"n": 3})
    assert rendered == "Count: 3"


# --- read-seam containment guard (empty-scheme branch of load) --------------


async def test_load_rejects_traversal_id() -> None:
    """The empty-scheme branch guards the bare storage id against a root escape
    BEFORE it reaches the provider — the single seam every unguarded read funnels
    through."""
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()
    registry.register_storage(_InMemoryStorage)
    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    with pytest.raises(UnsafeTemplatePathError):
        await manager.load("../x")


async def test_load_accepts_clean_id() -> None:
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(_InMemoryStorage):
        def __init__(self) -> None:
            super().__init__({"clean/name.j2": "hello"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )
    data, _mime = await manager.load("clean/name.j2", with_mime=False)
    assert data == b"hello"


@pytest.mark.parametrize("key", ["./a", "a/../b", "a//b", "a/", "/a", ".", "a/.."])
async def test_load_and_fetch_refuse_a_non_canonical_key_with_the_guard_message(key: str) -> None:
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()

    @registry.register_storage
    class Provider(_InMemoryStorage):
        def __init__(self) -> None:
            super().__init__({"a": "x", "b": "y", "a/b.txt": "z"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )
    message = f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"
    with pytest.raises(UnsafeTemplatePathError) as loaded:
        await manager.load(key)
    assert str(loaded.value) == message
    with pytest.raises(TemplateNotFoundError) as fetched:
        await manager.fetch_template(key)
    assert str(fetched.value) == message
    assert isinstance(fetched.value.__cause__, UnsafeTemplatePathError)
    assert await manager.fetch_template("a/b.txt") == "z"


async def test_resolve_image_rejects_traversal_id() -> None:
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()
    registry.register_storage(_InMemoryStorage)
    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    with pytest.raises(UnsafeTemplatePathError):
        await manager.resolve_image("../x")


# --- render/fetch/schema by-id containment guard (_load_by_id seam) ----------


async def test_render_and_fetch_by_id_reject_traversal() -> None:
    """Every by-id read — fetch/render/schema/undeclared-vars — funnels through
    ``_load_by_id``, which runs the id through ``safe_template_path`` BEFORE the
    provider. A ``../x`` id names no stored template: it is refused with the contract
    ``TemplateNotFoundError`` carrying the guard's reason, never passed into storage."""
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()

    @registry.register_storage
    class Provider(_InMemoryStorage):
        def __init__(self) -> None:
            super().__init__({"greeting.j2": "Hello {{ name }}!"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    with pytest.raises(TemplateNotFoundError) as fetched:
        await manager.fetch_template("../x")
    assert isinstance(fetched.value.__cause__, UnsafeTemplatePathError)
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager.render_by_id("../x")
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager._render_cache.compiled("../x")
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager.get_template_schema(template_id="../x")
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager.find_undeclared_variables(template_id="../x")

    # A clean id still fetches and renders through the same seam.
    assert await manager.fetch_template("greeting.j2") == "Hello {{ name }}!"
    assert await manager.render_by_id("greeting.j2", {"name": "World"}) == "Hello World!"


async def test_delete_template_missing_is_noop_at_the_store_seam() -> None:
    """A missing template's delete is the documented idempotent no-op: the store
    seam maps the backends' ``FileNotFoundError`` to success (never a leaked 500)."""

    registry = StorageRegistry()

    @registry.register_storage
    class _RaisingProvider(_InMemoryStorage):
        async def delete(self, path: str) -> None:
            raise FileNotFoundError(f"Object not found: {path}")

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    # No raise despite the provider raising FileNotFoundError for the absent key.
    await manager.delete_template("never-existed.j2")


def test_every_manager_carries_a_new_epoch() -> None:
    first = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )
    second = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )
    assert second.epoch > first.epoch
    assert first.generation == second.generation == 0


@pytest.mark.parametrize(
    "evict",
    [
        lambda rm: rm.evict_compiled("a/b.txt"),
        lambda rm: rm.evict_dir("a"),
        lambda rm: rm.clear_cache(),
    ],
)
def test_each_local_eviction_seam_bumps_the_generation_once(evict) -> None:
    rm = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )
    evict(rm)
    assert rm.generation == 1
    evict(rm)
    assert rm.generation == 2


def test_cache_enabled_reads_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.template import resource_manager as rm_module
    from tai42_skeleton.template.settings import TemplateCacheSettings

    monkeypatch.setattr(rm_module, "template_cache_settings", lambda: TemplateCacheSettings(ttl=0))
    assert (
        ResourceManager(
            None,
            on_evicted=lambda _eviction: None,
            held_templates=app_held_templates,
            write_refused_by=app_write_refused_by,
        ).cache_enabled
        is False
    )
    monkeypatch.setattr(rm_module, "template_cache_settings", lambda: TemplateCacheSettings(ttl=None, max_size=10))
    assert (
        ResourceManager(
            None,
            on_evicted=lambda _eviction: None,
            held_templates=app_held_templates,
            write_refused_by=app_write_refused_by,
        ).cache_enabled
        is True
    )
