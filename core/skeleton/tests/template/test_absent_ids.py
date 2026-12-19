"""Absent template ids: an id storage answered "not found" for — a locale variant, a bare id or an
include target — is not read again until an eviction seam drops it or its TTL passes; a storage
error is never remembered. All storage is an in-memory ``Storage`` double logging its reads."""

from __future__ import annotations

import pytest
from tai42_contract.template import TemplateNotFoundError
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager

from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates, app_held_through_store, app_write_referee


class _CountingStorage(InMemoryTextStorage):
    """In-memory storage failing every read of an id in ``broken``."""

    def __init__(self, items: dict[str, str] | None = None) -> None:
        super().__init__(items)
        self.broken: set[str] = set()

    def stored(self, path: str) -> str:
        if path in self.broken:
            raise ConnectionError(f"storage unreachable for {path}")
        return super().stored(path)


def _counting_manager(items: dict[str, str]) -> tuple[ResourceManager, _CountingStorage]:
    storage = _CountingStorage(items)
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(_CountingStorage):
        def __new__(cls) -> _CountingStorage:  # type: ignore[misc]
            return storage

    return ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_through_store=app_held_through_store,
        write_referee=app_write_referee,
        stored_uses=EveryStoredIdUsable,
    ), storage


async def test_a_locale_render_reads_the_absent_variants_once_then_never() -> None:
    manager, storage = _counting_manager({"welcome": "default"})

    assert await manager.render_by_id("welcome", locale="he-IL") == "default"
    assert storage.calls == [("load", "welcome@he-IL"), ("load", "welcome@he"), ("load", "welcome")]
    storage.calls.clear()

    for _ in range(3):
        assert await manager.render_by_id("welcome", locale="he-IL") == "default"
    assert storage.calls == []


async def test_uploading_an_absent_variant_makes_the_next_render_use_it() -> None:
    manager, _storage = _counting_manager({"welcome": "default"})
    assert await manager.render_by_id("welcome", locale="he") == "default"

    await manager.upload_template("welcome@he", "shalom")

    assert await manager.render_by_id("welcome", locale="he") == "shalom"


async def test_a_bus_eviction_of_an_absent_variant_makes_the_next_render_use_it() -> None:
    manager, storage = _counting_manager({"welcome": "default"})
    assert await manager.render_by_id("welcome", locale="he") == "default"

    # Another worker stored the variant and broadcast the eviction this worker applies.
    storage.items["welcome@he"] = "shalom"
    manager.evict_compiled("welcome@he")

    assert await manager.render_by_id("welcome", locale="he") == "shalom"


async def test_a_directory_eviction_and_a_cache_clear_forget_absent_ids() -> None:
    manager, storage = _counting_manager({"dir/welcome": "default", "other": "x"})
    assert await manager.render_by_id("dir/welcome", locale="he") == "default"
    assert await manager.render_by_id("other", locale="he") == "x"

    storage.items["dir/welcome@he"] = "shalom"
    manager.evict_dir("dir")
    assert await manager.render_by_id("dir/welcome", locale="he") == "shalom"

    storage.items["other@he"] = "y"
    assert await manager.render_by_id("other", locale="he") == "x"  # still remembered absent
    manager.clear_cache()
    assert await manager.render_by_id("other", locale="he") == "y"


async def test_an_absent_bare_id_raises_each_time_without_a_read() -> None:
    manager, storage = _counting_manager({})

    for _ in range(2):
        with pytest.raises(TemplateNotFoundError, match="missing"):
            await manager.render_by_id("missing")
    assert storage.calls == [("load", "missing")]


async def test_an_absent_include_target_is_read_once() -> None:
    manager, storage = _counting_manager({"page": "a{% include 'part' ignore missing %}b"})

    assert await manager.render_by_id("page") == "ab"
    manager.evict_compiled("page")  # recompile the page; the include target stays absent
    storage.calls.clear()
    assert await manager.render_by_id("page") == "ab"

    assert storage.calls == [("load", "page")]


async def test_a_storage_error_is_raised_each_time_and_never_recorded() -> None:
    manager, storage = _counting_manager({"welcome": "default"})
    storage.broken.add("welcome@he")

    for _ in range(2):
        with pytest.raises(ConnectionError):
            await manager.render_by_id("welcome", locale="he")
    assert storage.calls.count(("load", "welcome@he")) == 2

    storage.broken.clear()
    assert await manager.render_by_id("welcome", locale="he") == "default"


async def test_the_absent_cache_honours_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.template import absent_ids as absent_ids_module

    clock = {"now": 1000.0}
    monkeypatch.setenv("TEMPLATE_CACHE_TTL", "30")
    reset_all_settings()
    monkeypatch.setattr(absent_ids_module.time, "monotonic", lambda: clock["now"])
    manager, storage = _counting_manager({"welcome": "default"})
    assert await manager.render_by_id("welcome", locale="he") == "default"

    storage.items["welcome@he"] = "shalom"  # created directly in the backend, outside the platform
    clock["now"] += 29
    assert await manager.render_by_id("welcome", locale="he") == "default"
    clock["now"] += 2
    manager.evict_compiled("welcome")  # the compiled default has its own TTL; drop it here
    assert await manager.render_by_id("welcome", locale="he") == "shalom"
    reset_all_settings()


async def test_the_absent_cache_is_bounded_by_the_max_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPLATE_CACHE_MAX_SIZE", "2")
    reset_all_settings()
    manager, storage = _counting_manager({})

    for name in ("a", "b", "c"):  # "a" is the oldest and is pushed out by "c"
        with pytest.raises(TemplateNotFoundError):
            await manager.render_by_id(name)
    storage.calls.clear()
    for name in ("b", "c", "a"):
        with pytest.raises(TemplateNotFoundError):
            await manager.render_by_id(name)

    assert storage.calls == [("load", "a")]
    reset_all_settings()


async def test_with_caching_off_every_render_reads_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPLATE_CACHE_TTL", "0")
    reset_all_settings()
    manager, storage = _counting_manager({"welcome": "default"})

    await manager.render_by_id("welcome", locale="he")
    await manager.render_by_id("welcome", locale="he")

    assert storage.calls.count(("load", "welcome@he")) == 2
    reset_all_settings()
