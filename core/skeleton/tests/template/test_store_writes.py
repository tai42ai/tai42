"""Store writes, through their resource manager: an upload evicts the stale compiled entry it
replaced; ``delete_template``, ``delete_objects`` and ``delete_template_dir`` delegate to storage
and evict exactly the compiled entries they remove, even when a set delete fails part-way; a delete of an object a
stored object names, and a write of content a holder of the text refuses, raise the template layer's typed refusal
and change nothing. A holder record that cannot be read is the typed unreadable refusal; a fault of the store a check
reads propagates as itself. All storage is an in-memory ``Storage`` double."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from typing import Any

import pytest
from tai42_contract.errors import OperationError
from tai42_contract.template import TemplateEviction
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.template import (
    HolderUnreadableError,
    PartialDirectoryDeleteError,
    StoredObjectHeldError,
    StoredTextRefusedError,
)
from tai42_skeleton.template import resource_manager as rm_mod
from tai42_skeleton.template.errors import NoStorageProviderError
from tai42_skeleton.template.resource_manager import ResourceManager
from tai42_skeleton.template.settings import TemplateCacheSettings
from tai42_skeleton.template.store_writes import WriteJudgment

from .._fakes.owner_share import record_held_checks
from .._fakes.stored_use import EveryStoredIdUsable
from ._manager_fixtures import (
    _held_through_no_store,
    _manager,
    _no_holders,
    _no_write_referee,
    compiled_cache_size,
    write_referee_judging,
)


async def _warm_cache(monkeypatch: pytest.MonkeyPatch) -> tuple[ResourceManager, Any]:
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, store = _manager({"dir/a.j2": "{{ x }}"})
    await manager.render_by_id("dir/a.j2", {"x": 1})
    return manager, store


# --- upload invalidates the compiled-template cache -------------------------


async def test_upload_template_evicts_stale_compiled_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-uploading to the same id must not keep serving the old compiled body:
    the single key is evicted on upload, so the next render reflects new content
    (cache enabled)."""
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, _ = _manager({"m.j2": "v1 {{ x }}"})
    assert await manager.render_by_id("m.j2", {"x": 1}) == "v1 1"  # populate cache

    await manager.upload_template("m.j2", "v2 {{ x }}")
    # Uploading evicts the compiled entry, so the next render reflects v2.
    assert await manager.render_by_id("m.j2", {"x": 1}) == "v2 1"


# --- delete invalidates the compiled-template cache (targeted) --------------


async def test_delete_template_delegates_and_evicts_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, store = _manager({"d.j2": "{{ x }}"})
    await manager.render_by_id("d.j2", {"x": 1})  # populate cache
    assert compiled_cache_size(manager) == 1

    await manager.delete_template("d.j2", standing=nullcontext())
    assert store.deleted == ["d.j2"]
    assert compiled_cache_size(manager) == 0


async def test_delete_template_evicts_only_deleted_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting one template evicts only that compiled entry; others stay cached
    (no whole-cache flush)."""
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, _ = _manager({"a.j2": "{{ x }}", "b.j2": "{{ y }}"})
    await manager.render_by_id("a.j2", {"x": 1})
    await manager.render_by_id("b.j2", {"y": 2})
    assert compiled_cache_size(manager) == 2

    await manager.delete_template("a.j2", standing=nullcontext())
    assert compiled_cache_size(manager) == 1
    # The surviving entry is served from cache (no re-fetch needed).
    assert await manager.render_by_id("b.j2", {"y": 9}) == "9"


async def test_delete_template_dir_evicts_prefix_even_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dir delete is non-atomic: entries under the prefix must be evicted in the
    ``finally`` even when the provider's set delete raises."""
    manager, store = await _warm_cache(monkeypatch)
    assert compiled_cache_size(manager) == 1

    async def boom(paths: object) -> None:
        raise RuntimeError("partial delete")

    monkeypatch.setattr(store, "delete_objects", boom)
    with pytest.raises(PartialDirectoryDeleteError, match="partial delete") as caught:
        await manager.delete_template_dir("dir", ["dir/a.j2"], standing=nullcontext())
    assert caught.value.path == "dir"
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert compiled_cache_size(manager) == 0


async def test_delete_template_dir_deletes_an_object_already_absent_and_still_evicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id whose object is already gone is deleted already: the rest are deleted and the prefix evicted."""
    manager, store = await _warm_cache(monkeypatch)

    await manager.delete_template_dir("dir", ["dir/gone.j2", "dir/a.j2"], standing=nullcontext())

    assert store.items == {}
    assert compiled_cache_size(manager) == 0


async def test_delete_template_dir_evicts_only_under_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dir delete evicts only compiled templates under that prefix; templates
    outside the dir stay cached."""
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, _ = _manager({"dir/a.j2": "{{ x }}", "other.j2": "{{ y }}"})
    await manager.render_by_id("dir/a.j2", {"x": 1})
    await manager.render_by_id("other.j2", {"y": 2})
    assert compiled_cache_size(manager) == 2

    await manager.delete_template_dir("dir", ["dir/a.j2"], standing=nullcontext())
    assert compiled_cache_size(manager) == 1
    assert await manager.render_by_id("other.j2", {"y": 7}) == "7"


async def test_delete_template_dir_deletes_the_set_in_one_provider_call() -> None:
    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"})
    await manager.delete_template_dir("dir", ["dir/a.j2", "dir/b.j2"], standing=nullcontext())
    assert store.set_deletes == [["dir/a.j2", "dir/b.j2"]]
    assert store.items == {}


async def test_delete_objects_deletes_the_set_in_one_provider_call_and_evicts_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, store = _manager({"dir/a.j2": "{{ x }}", "dir/b.j2": "B", "other.j2": "{{ y }}"})
    await manager.render_by_id("dir/a.j2", {"x": 1})
    await manager.render_by_id("other.j2", {"y": 2})

    await manager.delete_objects(["dir/a.j2", "dir/b.j2", "dir/gone.j2"], standing=nullcontext())

    assert store.set_deletes == [["dir/a.j2", "dir/b.j2", "dir/gone.j2"]]
    assert store.items == {"other.j2": "{{ y }}"}
    assert compiled_cache_size(manager) == 1


async def test_delete_objects_evicts_each_path_when_the_provider_s_set_delete_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    manager, store = _manager({"dir/a.j2": "{{ x }}", "dir/b.j2": "B", "other.j2": "{{ y }}"})
    for template_id in store.items:
        await manager.render_by_id(template_id, {"x": 1, "y": 2})

    async def boom(paths: object) -> None:
        raise RuntimeError("partial delete")

    monkeypatch.setattr(store, "delete_objects", boom)
    with pytest.raises(RuntimeError, match="partial delete"):
        await manager.delete_objects(["dir/a.j2", "dir/b.j2"], standing=nullcontext())

    assert compiled_cache_size(manager) == 1


async def test_delete_objects_evicts_every_path_when_an_eviction_raises_and_propagates_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=300, max_size=8))
    notified: list[str | None] = []

    def on_evicted(eviction: TemplateEviction) -> None:
        notified.append(eviction.path)
        if eviction.path == "dir/a.j2":
            raise RuntimeError("eviction handler failed")

    manager, store = _manager({"dir/a.j2": "{{ x }}", "dir/b.j2": "B", "other.j2": "{{ y }}"}, on_evicted=on_evicted)
    for template_id in store.items:
        await manager.render_by_id(template_id, {"x": 1, "y": 2})

    with pytest.raises(ExceptionGroup) as caught:
        await manager.delete_objects(["dir/a.j2", "dir/b.j2"], standing=nullcontext())

    assert [str(failure) for failure in caught.value.exceptions] == ["eviction handler failed"]
    assert notified == ["dir/a.j2", "dir/b.j2"]
    assert compiled_cache_size(manager) == 1
    assert store.items == {"other.j2": "{{ y }}"}


async def test_delete_template_dir_with_caching_disabled_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """With caching off there is no compiled-template cache to invalidate; the
    dir delete still delegates and must not raise."""
    monkeypatch.setattr(rm_mod, "template_cache_settings", lambda: TemplateCacheSettings(ttl=0, max_size=8))
    manager, store = _manager({"dir/a.j2": "A"})
    assert manager.get_cache_info() is None  # caching disabled

    await manager.delete_template_dir("dir", ["dir/a.j2"], standing=nullcontext())
    assert store.deleted == ["dir/a.j2"]
    assert store.items == {}


# --- a held object is refused with the template layer's typed errors --------

_HOLDER = ReferenceHolder(kind="hook", tag="hooks", name="h", summary="hook 'h' names 'dir/a.j2' at condition")


async def _holds_dir_a() -> dict[str, list[ReferenceHolder]]:
    return {"dir/a.j2": [_HOLDER]}


async def _unreadable() -> dict[str, list[ReferenceHolder]]:
    raise ValueError("bad value 'secret'")


class _RefereeOwnError(OperationError):
    status = 409


async def _answers_its_own_error() -> dict[str, list[ReferenceHolder]]:
    raise _RefereeOwnError("a referee's own typed answer")


async def test_a_held_object_raises_the_held_error_and_deletes_nothing() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, held_templates=_holds_dir_a)
    with pytest.raises(StoredObjectHeldError) as caught:
        await manager.delete_object("dir/a.j2", standing=nullcontext())
    assert caught.value.head == "file dir/a.j2 cannot be deleted"
    assert caught.value.holders == [_HOLDER]
    assert str(caught.value) == ("file dir/a.j2 cannot be deleted\nhook 'h' names 'dir/a.j2' at condition")
    assert store.deleted == []
    assert store.items == {"dir/a.j2": "A"}


async def test_a_held_directory_raises_the_held_error_and_deletes_nothing() -> None:
    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_templates=_holds_dir_a)
    with pytest.raises(StoredObjectHeldError) as caught:
        await manager.delete_template_dir("dir", ["dir/a.j2", "dir/b.j2"], standing=nullcontext())
    assert caught.value.head == "directory 'dir' cannot be deleted"
    assert caught.value.holders == [_HOLDER]
    assert store.deleted == []
    assert set(store.items) == {"dir/a.j2", "dir/b.j2"}


async def test_a_held_object_of_a_set_raises_the_held_error_naming_it_and_deletes_nothing() -> None:
    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_templates=_holds_dir_a)
    with pytest.raises(StoredObjectHeldError) as caught:
        await manager.delete_objects(["dir/b.j2", "dir/a.j2"], standing=nullcontext())
    assert caught.value.head == "file dir/a.j2 cannot be deleted"
    assert caught.value.holders == [_HOLDER]
    assert store.deleted == []
    assert store.set_deletes == []
    assert set(store.items) == {"dir/a.j2", "dir/b.j2"}


async def test_a_set_no_holder_holds_is_held_checked_once_as_one_set(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[frozenset[str]] = []

    async def held_through_store(ids: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(ids)
        return {}

    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_through_store=held_through_store)
    events: list[str] = []
    record_held_checks(monkeypatch, manager, events)

    await manager.delete_objects(["dir/b.j2", "dir/a.j2", "dir/gone.j2"], standing=nullcontext())

    assert events == ["holders"]
    assert asked == [frozenset({"dir/a.j2", "dir/b.j2", "dir/gone.j2"})]
    assert store.set_deletes == [["dir/b.j2", "dir/a.j2", "dir/gone.j2"]]


async def test_a_set_whose_held_check_finds_a_holder_is_refused_whatever_a_later_read_answers() -> None:
    asks: list[frozenset[str]] = []

    async def held_through_store(ids: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asks.append(ids)
        return {"dir/a.j2": [_LIBRARY_HOLDER]} if len(asks) == 1 else {}

    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_through_store=held_through_store)
    with pytest.raises(StoredObjectHeldError) as caught:
        await manager.delete_objects(["dir/b.j2", "dir/a.j2"], standing=nullcontext())
    assert caught.value.head == "file dir/a.j2 cannot be deleted"
    assert caught.value.holders == [_LIBRARY_HOLDER]
    assert asks == [frozenset({"dir/a.j2", "dir/b.j2"})]
    assert store.set_deletes == []
    assert set(store.items) == {"dir/a.j2", "dir/b.j2"}


# --- a set member held through another member is refused as its own delete is --------

_INCLUDING_A = {"dir/a.j2": '{% include "dir/b.j2" %}', "dir/b.j2": "B"}

_TOP_HOLDER = ReferenceHolder(kind="hook", tag="hooks", name="h", summary="hook 'h' names 'top/h.j2' at condition")

# ``top/h.j2`` includes ``top/x.j2``, which includes ``dir/c.j2``, which includes ``dir/d.j2``.
_CHAIN = {
    "top/h.j2": '{% include "top/x.j2" %}',
    "top/x.j2": '{% include "dir/c.j2" %}',
    "dir/c.j2": '{% include "dir/d.j2" %}',
    "dir/d.j2": "D",
}


async def _holds_top_h() -> dict[str, list[ReferenceHolder]]:
    return {"top/h.j2": [_TOP_HOLDER]}


async def _held_error(delete: Awaitable[None]) -> StoredObjectHeldError:
    with pytest.raises(StoredObjectHeldError) as caught:
        await delete
    return caught.value


@pytest.mark.parametrize(
    ("items", "held_templates", "paths"),
    [
        pytest.param(_INCLUDING_A, _holds_dir_a, ["dir/b.j2", "dir/a.j2"], id="included-member-first"),
        pytest.param(_INCLUDING_A, _holds_dir_a, ["dir/a.j2", "dir/b.j2"], id="including-member-first"),
        pytest.param(_CHAIN, _holds_top_h, ["dir/d.j2", "dir/c.j2"], id="through-a-text-outside-the-set"),
    ],
)
async def test_a_set_is_refused_with_the_error_a_delete_of_its_first_held_path_raises(
    items: dict[str, str],
    held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]],
    paths: list[str],
) -> None:
    manager, store = _manager(items, held_templates=held_templates)

    refused = await _held_error(manager.delete_objects(paths, standing=nullcontext()))
    single = await _held_error(manager.delete_object(paths[0], standing=nullcontext()))

    assert (refused.head, refused.holders) == (single.head, single.holders)
    assert refused.head == f"file {paths[0]} cannot be deleted"
    assert store.set_deletes == []
    assert store.items == items


@pytest.mark.parametrize(
    ("items", "held_templates", "ids", "holders"),
    [
        pytest.param(_INCLUDING_A, _holds_dir_a, ["dir/a.j2", "dir/b.j2"], [_HOLDER], id="held-member"),
        pytest.param(_CHAIN, _holds_top_h, ["dir/c.j2", "dir/d.j2"], [_TOP_HOLDER], id="through-a-text-outside"),
    ],
)
async def test_a_directory_whose_members_one_holder_reaches_is_refused_naming_it_once(
    items: dict[str, str],
    held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]],
    ids: list[str],
    holders: list[ReferenceHolder],
) -> None:
    manager, store = _manager(items, held_templates=held_templates)

    refused = await _held_error(manager.delete_template_dir("dir", ids, standing=nullcontext()))

    assert refused.head == "directory 'dir' cannot be deleted"
    assert refused.holders == holders
    assert store.items == items


# ``dir/x.j2``, held, includes ``dir/m``, held too.
_INCLUDING_HELD_M = {"dir/x.j2": '{% include "dir/m" %}', "dir/m": "M"}

_X_HOLDER = ReferenceHolder(kind="hook", tag="hooks", name="hx", summary="hook 'hx' names 'dir/x.j2' at condition")

_M_HOLDER = ReferenceHolder(kind="hook", tag="hooks", name="hm", summary="hook 'hm' names 'dir/m' at condition")


async def _holds_dir_x_and_m() -> dict[str, list[ReferenceHolder]]:
    return {"dir/x.j2": [_X_HOLDER], "dir/m": [_M_HOLDER]}


@pytest.mark.parametrize(
    ("items", "held_templates", "delete", "holders", "loads"),
    [
        pytest.param(
            _INCLUDING_A,
            _holds_dir_a,
            lambda m: m.delete_object("dir/a.j2", standing=nullcontext()),
            [_HOLDER],
            [],
            id="object",
        ),
        pytest.param(
            _INCLUDING_A,
            _holds_dir_a,
            lambda m: m.delete_objects(["dir/a.j2", "dir/b.j2"], standing=nullcontext()),
            [_HOLDER],
            [],
            id="objects",
        ),
        pytest.param(
            _INCLUDING_A,
            _holds_dir_a,
            lambda m: m.delete_template_dir("dir", ["dir/a.j2", "dir/b.j2"], standing=nullcontext()),
            [_HOLDER],
            [],
            id="dir",
        ),
        pytest.param(
            _INCLUDING_HELD_M,
            _holds_dir_x_and_m,
            lambda m: m.delete_object("dir/m", standing=nullcontext()),
            [_X_HOLDER, _M_HOLDER],
            ["dir/x.j2"],
            id="object-a-held-text-includes",
        ),
        pytest.param(
            _INCLUDING_HELD_M,
            _holds_dir_x_and_m,
            lambda m: m.delete_objects(["dir/m", "dir/x.j2"], standing=nullcontext()),
            [_X_HOLDER, _M_HOLDER],
            ["dir/x.j2"],
            id="objects-a-held-text-includes",
        ),
        pytest.param(
            _INCLUDING_HELD_M,
            _holds_dir_x_and_m,
            lambda m: m.delete_template_dir("dir", ["dir/m", "dir/x.j2"], standing=nullcontext()),
            [_X_HOLDER, _M_HOLDER],
            [],
            id="dir-a-held-text-includes",
        ),
    ],
)
async def test_a_held_object_judged_first_is_never_read(
    items: dict[str, str],
    held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]],
    delete: Callable[[ResourceManager], Awaitable[None]],
    holders: list[ReferenceHolder],
    loads: list[str],
) -> None:
    manager, store = _manager(items, held_templates=held_templates)

    refused = await _held_error(delete(manager))

    assert refused.holders == holders
    assert store.calls == [("load", path) for path in loads]


async def test_an_unreadable_holder_of_a_set_names_its_first_path() -> None:
    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_templates=_unreadable)
    with pytest.raises(HolderUnreadableError) as caught:
        await manager.delete_objects(["dir/b.j2", "dir/a.j2"], standing=nullcontext())
    assert str(caught.value) == "file dir/b.j2 cannot be deleted: a holder could not be read (ValueError)"
    assert store.set_deletes == []


async def test_an_unreadable_holder_raises_the_unreadable_error_chained_to_its_fault() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, held_templates=_unreadable)
    with pytest.raises(HolderUnreadableError) as caught:
        await manager.delete_object("dir/a.j2", standing=nullcontext())
    assert str(caught.value) == "file dir/a.j2 cannot be deleted: a holder could not be read (ValueError)"
    assert isinstance(caught.value.__cause__, ValueError)
    assert store.deleted == []


async def test_a_referees_own_operation_error_passes_through_as_it_is() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, held_templates=_answers_its_own_error)
    with pytest.raises(_RefereeOwnError, match="a referee's own typed answer"):
        await manager.delete_object("dir/a.j2", standing=nullcontext())
    assert store.deleted == []


async def test_a_referees_own_operation_error_on_a_directory_delete_passes_through_as_it_is() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, held_templates=_answers_its_own_error)
    with pytest.raises(_RefereeOwnError, match="a referee's own typed answer"):
        await manager.delete_template_dir("dir", ["dir/a.j2"], standing=nullcontext())
    assert store.deleted == []


# --- the owner's standing is entered first, around the held check and the provider's delete ----


def _recording(
    monkeypatch: pytest.MonkeyPatch, events: list[str], manager: ResourceManager, store: Any
) -> AbstractAsyncContextManager[None]:
    """A standing that records its entry, the provider's deletes made inside it, and its exit; the held check too."""
    record_held_checks(monkeypatch, manager, events)

    def provider_deletes() -> int:
        return len(store.deleted) + len(store.set_deletes)

    @asynccontextmanager
    async def standing() -> AsyncIterator[None]:
        events.append("standing entered")
        before = provider_deletes()
        yield
        if provider_deletes() > before:
            events.append("deleted")
        events.append("standing exited")

    return standing()


_DELETES_UNDER_STANDING = [
    pytest.param(lambda m, s: m.delete_object("dir/a.j2", standing=s), id="object"),
    pytest.param(lambda m, s: m.delete_template("dir/a.j2", standing=s), id="template"),
    pytest.param(lambda m, s: m.delete_template_dir("dir", ["dir/a.j2"], standing=s), id="directory"),
    pytest.param(lambda m, s: m.delete_objects(["dir/a.j2"], standing=s), id="objects"),
]


@pytest.mark.parametrize("delete", _DELETES_UNDER_STANDING)
async def test_a_delete_holds_the_standing_around_its_holders_read_and_the_provider_s_delete(
    monkeypatch: pytest.MonkeyPatch, delete: Any
) -> None:
    events: list[str] = []
    manager, store = _manager({"dir/a.j2": "A"})

    await delete(manager, _recording(monkeypatch, events, manager, store))

    assert events == ["standing entered", "holders", "deleted", "standing exited"]
    assert store.items == {}


@pytest.mark.parametrize("delete", _DELETES_UNDER_STANDING)
async def test_a_held_delete_reads_its_holders_inside_the_standing_and_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch, delete: Any
) -> None:
    events: list[str] = []
    manager, store = _manager({"dir/a.j2": "A"}, held_templates=_holds_dir_a)

    with pytest.raises(StoredObjectHeldError):
        await delete(manager, _recording(monkeypatch, events, manager, store))

    assert events == ["standing entered", "holders"]
    assert store.items == {"dir/a.j2": "A"}


@pytest.mark.parametrize("delete", _DELETES_UNDER_STANDING)
async def test_a_delete_with_no_provider_registered_fails_inside_the_standing_with_the_manager_s_error(
    monkeypatch: pytest.MonkeyPatch, delete: Any
) -> None:
    events: list[str] = []
    unregistered = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=_no_holders,
        held_through_store=_held_through_no_store,
        write_referee=_no_write_referee,
        stored_uses=EveryStoredIdUsable,
    )
    _, unused = _manager()

    with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
        await delete(unregistered, _recording(monkeypatch, events, unregistered, unused))

    assert events == ["standing entered", "holders"]


async def test_a_template_delete_of_an_absent_object_completes_the_standing_s_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    manager, store = _manager({})
    standing = _recording(monkeypatch, events, manager, store)

    async def absent(path: str) -> None:
        raise FileNotFoundError(path)

    monkeypatch.setattr(store, "delete", absent)

    await manager.delete_template("gone.j2", standing=standing)

    assert events == ["standing entered", "holders", "standing exited"]


_EVICTING_DELETES = [delete for delete in _DELETES_UNDER_STANDING if delete.id in {"template", "directory", "objects"}]


@asynccontextmanager
async def _exit_fails() -> AsyncIterator[None]:
    yield
    raise ConnectionError("the standing's exit failed")


class _EntryRefused:
    """A standing refused at its entry, before any delete is made under it."""

    async def __aenter__(self) -> None:
        raise ConnectionError("the standing was refused")

    async def __aexit__(self, *exc_info: object) -> None:
        return None


@pytest.mark.parametrize("delete", _EVICTING_DELETES)
async def test_a_delete_whose_standing_s_exit_raises_evicts_and_propagates_the_failure(
    monkeypatch: pytest.MonkeyPatch, delete: Any
) -> None:
    manager, store = await _warm_cache(monkeypatch)

    with pytest.raises(ConnectionError, match="the standing's exit failed"):
        await delete(manager, _exit_fails())

    assert compiled_cache_size(manager) == 0
    assert store.items == {}


@pytest.mark.parametrize("delete", _EVICTING_DELETES)
async def test_a_standing_refused_at_entry_deletes_and_evicts_nothing(
    monkeypatch: pytest.MonkeyPatch, delete: Any
) -> None:
    manager, store = await _warm_cache(monkeypatch)

    with pytest.raises(ConnectionError, match="the standing was refused"):
        await delete(manager, _EntryRefused())

    assert compiled_cache_size(manager) == 1
    assert store.items == {"dir/a.j2": "{{ x }}"}


# --- a write a holder refuses is refused with the template layer's typed errors --------

_WRITE_HOLDER = ReferenceHolder(
    kind="state template", tag="states", name="t", summary="state template 't' uses 'dir/a.j2' at check; it fails"
)


async def _refuses_bad_at_dir_a(path: str, content: str | bytes) -> list[ReferenceHolder]:
    return [_WRITE_HOLDER] if path == "dir/a.j2" and content in ("bad", b"bad") else []


async def _write_unreadable(path: str, content: str | bytes) -> WriteJudgment:
    raise ValueError("bad value 'secret'")


async def _write_answers_its_own_error(path: str, content: str | bytes) -> WriteJudgment:
    raise _RefereeOwnError("a referee's own typed answer")


class _StoreFaultError(Exception):
    """A fault of the store a judgment reads."""


async def _judgment_store_fault(path: str, content: str | bytes) -> list[ReferenceHolder]:
    raise _StoreFaultError("the store is not configured")


async def _upload_text(manager: ResourceManager) -> None:
    await manager.upload_template("dir/a.j2", "bad")


async def _upload_bytes(manager: ResourceManager) -> None:
    await manager.upload_bytes("dir/a.j2", b"bad")


@pytest.mark.parametrize("upload", [_upload_text, _upload_bytes])
async def test_a_refused_write_raises_the_refused_error_and_writes_nothing(
    upload: Callable[[ResourceManager], Awaitable[None]],
) -> None:
    manager, store = _manager({"dir/a.j2": "A"}, write_referee=write_referee_judging(_refuses_bad_at_dir_a))
    with pytest.raises(StoredTextRefusedError) as caught:
        await upload(manager)
    assert caught.value.head == "stored text 'dir/a.j2' cannot be written"
    assert caught.value.holders == [_WRITE_HOLDER]
    assert str(caught.value) == (
        "stored text 'dir/a.j2' cannot be written\nstate template 't' uses 'dir/a.j2' at check; it fails"
    )
    assert store.items == {"dir/a.j2": "A"}


async def test_a_write_no_holder_refuses_is_stored() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, write_referee=write_referee_judging(_refuses_bad_at_dir_a))
    await manager.upload_template("dir/a.j2", "good")
    await manager.upload_bytes("dir/b.j2", b"bad")
    assert store.items == {"dir/a.j2": "good", "dir/b.j2": "bad"}


async def test_a_write_holder_record_that_cannot_be_read_refuses_the_write() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, write_referee=_write_unreadable)
    with pytest.raises(HolderUnreadableError) as caught:
        await manager.upload_template("dir/a.j2", "good")
    assert str(caught.value) == "stored text 'dir/a.j2' cannot be written: a holder could not be read (ValueError)"
    assert store.items == {"dir/a.j2": "A"}


async def test_a_write_referees_own_operation_error_passes_through_as_it_is() -> None:
    manager, store = _manager({"dir/a.j2": "A"}, write_referee=_write_answers_its_own_error)
    with pytest.raises(_RefereeOwnError, match="a referee's own typed answer"):
        await manager.upload_bytes("dir/a.j2", b"good")
    assert store.items == {"dir/a.j2": "A"}


@pytest.mark.parametrize("upload", [_upload_text, _upload_bytes])
async def test_a_store_fault_of_the_write_judgment_propagates_as_itself_and_writes_nothing(
    upload: Callable[[ResourceManager], Awaitable[None]],
) -> None:
    manager, store = _manager({"dir/a.j2": "A"}, write_referee=write_referee_judging(_judgment_store_fault))
    with pytest.raises(_StoreFaultError, match="the store is not configured"):
        await upload(manager)
    assert store.items == {"dir/a.j2": "A"}


# --- a holder through the store refuses a delete; its store fault propagates as itself --------

_LIBRARY_HOLDER = ReferenceHolder(
    kind="jq library", tag="jq-library", name="jq-library", summary="jq library 'jq-library' reads 'dir/a.j2'"
)


async def _library_holds_dir_a(ids: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {"dir/a.j2": [_LIBRARY_HOLDER]} if "dir/a.j2" in ids else {}


async def _store_fault_through_store(ids: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    raise _StoreFaultError("the store is not configured")


_HELD_DELETES = [
    pytest.param(lambda m: m.delete_object("dir/a.j2", standing=nullcontext()), id="object"),
    pytest.param(lambda m: m.delete_template("dir/a.j2", standing=nullcontext()), id="template"),
    pytest.param(lambda m: m.delete_template_dir("dir", ["dir/a.j2", "dir/b.j2"], standing=nullcontext()), id="dir"),
    pytest.param(lambda m: m.delete_objects(["dir/b.j2", "dir/a.j2"], standing=nullcontext()), id="objects"),
]


@pytest.mark.parametrize("delete", _HELD_DELETES)
async def test_a_delete_a_holder_through_the_store_holds_is_refused_naming_it_after_the_record_holders(
    delete: Any,
) -> None:
    manager, store = _manager(
        {"dir/a.j2": "A", "dir/b.j2": "B"}, held_templates=_holds_dir_a, held_through_store=_library_holds_dir_a
    )
    with pytest.raises(StoredObjectHeldError) as caught:
        await delete(manager)
    assert caught.value.holders == [_HOLDER, _LIBRARY_HOLDER]
    assert store.deleted == []
    assert store.set_deletes == []


@pytest.mark.parametrize("delete", _HELD_DELETES)
async def test_a_store_fault_of_a_holder_through_the_store_propagates_as_itself_and_deletes_nothing(
    delete: Any,
) -> None:
    manager, store = _manager({"dir/a.j2": "A", "dir/b.j2": "B"}, held_through_store=_store_fault_through_store)
    with pytest.raises(_StoreFaultError, match="the store is not configured"):
        await delete(manager)
    assert store.deleted == []
    assert store.set_deletes == []
