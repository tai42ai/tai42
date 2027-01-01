"""ResourceManager tests: dead by default (raises loudly with no provider) and
renders through a registered in-memory Storage provider."""

from __future__ import annotations

from contextlib import nullcontext

import pytest
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import NoStorageProviderError, ResourceManager

from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates


async def test_dead_by_default_raises_loudly() -> None:
    """An unconfigured manager (no provider) raises a clear error on use —
    never a silent no-op."""
    manager = ResourceManager(
        StorageRegistry().provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )  # provider is None

    with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
        await manager.get_template_schema(template_id="greeting.j2")


async def test_a_stored_text_renders_with_a_registered_provider() -> None:
    """A registered in-memory provider serves templates the manager renders."""
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(InMemoryTextStorage):
        def __init__(self) -> None:
            super().__init__({"greeting.j2": "Hello {{ name }}!"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    rendered = await manager.render_templated_text(TemplatedText(id="greeting.j2", kwargs={"name": "World"}))
    assert rendered == "Hello World!"


async def test_render_by_content_needs_no_provider() -> None:
    """Inline content renders without touching storage, even unconfigured."""
    manager = ResourceManager(
        StorageRegistry().provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    rendered = await manager.render_templated_text(TemplatedText(content="Hi {{ who }}", kwargs={"who": "there"}))
    assert rendered == "Hi there"


async def test_upload_then_render() -> None:
    """A template uploaded through the manager is rendered back by id."""
    registry = StorageRegistry()
    registry.register_storage(InMemoryTextStorage)

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    await manager.upload_template("msg.j2", "Count: {{ n }}")
    rendered = await manager.render_templated_text(TemplatedText(id="msg.j2", kwargs={"n": 3}))
    assert rendered == "Count: 3"


# --- read-seam containment guard (empty-scheme branch of load) --------------


async def test_load_rejects_traversal_id() -> None:
    """The empty-scheme branch guards the bare storage id against a root escape
    BEFORE it reaches the provider — the single seam every unguarded read funnels
    through."""
    from tai42_kit.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()
    registry.register_storage(InMemoryTextStorage)
    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    with pytest.raises(UnsafeTemplatePathError):
        await manager.load("../x")


async def test_load_accepts_clean_id() -> None:
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(InMemoryTextStorage):
        def __init__(self) -> None:
            super().__init__({"clean/name.j2": "hello"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    data, _mime = await manager.load("clean/name.j2", with_mime=False)
    assert data == b"hello"


@pytest.mark.parametrize("key", ["./a", "a/../b", "a//b", "a/", "/a", ".", "a/.."])
async def test_load_and_schema_read_refuse_a_non_canonical_key_with_the_guard_message(key: str) -> None:
    from tai42_kit.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()

    @registry.register_storage
    class Provider(InMemoryTextStorage):
        def __init__(self) -> None:
            super().__init__({"a": "x", "b": "y", "a/b.txt": "z"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    message = f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"
    with pytest.raises(UnsafeTemplatePathError) as loaded:
        await manager.load(key)
    assert str(loaded.value) == message
    with pytest.raises(TemplateNotFoundError) as read:
        await manager.get_template_schema(template_id=key)
    assert str(read.value) == message
    assert isinstance(read.value.__cause__, UnsafeTemplatePathError)
    assert await manager.render_templated_text(TemplatedText(id="a/b.txt")) == "z"


async def test_resolve_image_rejects_traversal_id() -> None:
    from tai42_kit.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()
    registry.register_storage(InMemoryTextStorage)
    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    with pytest.raises(UnsafeTemplatePathError):
        await manager.resolve_image("../x")


# --- render/schema by-id containment guard (_load_by_id seam) ----------


async def test_render_and_read_by_id_reject_traversal() -> None:
    """Every by-id read — render/schema/undeclared-vars — funnels through
    ``_load_by_id``, which runs the id through ``safe_template_path`` BEFORE the
    provider. A ``../x`` id names no stored template: it is refused with the contract
    ``TemplateNotFoundError`` carrying the guard's reason, never passed into storage."""
    from tai42_kit.template.path_guard import UnsafeTemplatePathError

    registry = StorageRegistry()

    @registry.register_storage
    class Provider(InMemoryTextStorage):
        def __init__(self) -> None:
            super().__init__({"greeting.j2": "Hello {{ name }}!"})

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    with pytest.raises(TemplateNotFoundError, match="non-canonical store key") as read:
        await manager.get_template_schema(template_id="../x")
    assert isinstance(read.value.__cause__, UnsafeTemplatePathError)
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager.render_templated_text(TemplatedText(id="../x"))
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager._render_cache.compiled("../x")
    with pytest.raises(TemplateNotFoundError, match="non-canonical store key"):
        await manager.find_undeclared_variables(template_id="../x")

    # A clean id still reads and renders through the same seam.
    assert await manager.find_undeclared_variables(template_id="greeting.j2") == {"name"}
    assert (
        await manager.render_templated_text(TemplatedText(id="greeting.j2", kwargs={"name": "World"})) == "Hello World!"
    )


async def test_delete_template_missing_is_noop_at_the_store_seam() -> None:
    """A missing template's delete is the documented idempotent no-op: the store
    seam maps the backends' ``FileNotFoundError`` to success (never a leaked 500)."""

    registry = StorageRegistry()

    @registry.register_storage
    class _RaisingProvider(InMemoryTextStorage):
        async def delete(self, path: str) -> None:
            raise FileNotFoundError(f"Object not found: {path}")

    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )

    # No raise despite the provider raising FileNotFoundError for the absent key.
    await manager.delete_template("never-existed.j2", standing=nullcontext())


def test_every_manager_carries_a_new_epoch() -> None:
    first = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    second = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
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
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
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
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
        ).cache_enabled
        is False
    )
    monkeypatch.setattr(rm_module, "template_cache_settings", lambda: TemplateCacheSettings(ttl=None, max_size=10))
    assert (
        ResourceManager(
            None,
            on_evicted=lambda _eviction: None,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
        ).cache_enabled
        is True
    )
