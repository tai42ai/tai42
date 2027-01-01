"""Conformance + behavior tests for the copied hooks feature.

Conformance asserts the local managers satisfy the ``tai42_contract.hooks``
``HooksManager`` protocol they are meant to implement. Behavior exercises the
in-memory registry (register / list / unregister) plus jq validation at
registration time — none of which depend on the template manager (firing, which
renders condition/expr via the template impl, is verified at integration).
"""

import re

import pytest
from tai42_contract.hooks import HookParams, HooksManager, HookSubject
from tai42_contract.template import TemplatedText
from tests._fakes.memory_storage import InMemoryTextStorage

from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.managers.redis_hooks_manager import RedisHooksManager
from tai42_skeleton.hooks.settings import HooksSettings

from .._fakes.stored_file_ownership import install_held_stored_files


def _settings() -> HooksSettings:
    return HooksSettings()


def test_in_memory_manager_satisfies_contract_protocol():
    manager = InMemoryHooksManager(_settings())
    assert isinstance(manager, HooksManager)


def test_redis_manager_satisfies_contract_protocol():
    manager = RedisHooksManager(_settings())
    assert isinstance(manager, HooksManager)


@pytest.mark.usefixtures("process_app_bound")
async def test_in_memory_register_list_unregister():
    manager = InMemoryHooksManager(_settings())
    hook = HookParams(
        owner="k-fire",
        name="h1",
        topic="events",
        target_kind="tool",
        target_name="forward",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        condition=TemplatedText(content='.status == "ready"'),
    )

    assert await manager.register(hook) is True

    assert set((await manager.list_hooks()).keys()) == {"h1"}
    by_topic = await manager.list_hooks_by_topic("events")
    assert by_topic["h1"].target_name == "forward"
    assert await manager.list_hooks_by_topic("other") == {}

    assert await manager.unregister("h1") is True
    assert await manager.list_hooks() == {}
    assert await manager.unregister("h1") is False


@pytest.mark.usefixtures("process_app_bound")
async def test_register_rejects_invalid_jq():
    manager = InMemoryHooksManager(_settings())
    bad = HookParams(
        owner="k-fire",
        name="bad",
        topic="t",
        target_kind="tool",
        target_name="noop",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        condition=TemplatedText(content="this is ( not jq"),
    )

    with pytest.raises(ValueError, match="condition is refused"):
        await manager.register(bad)


_STORED_JQ = "jq/x"


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> InMemoryTextStorage:
    storage = InMemoryTextStorage({_STORED_JQ: ".a"})
    install_held_stored_files(monkeypatch, storage)
    return storage


def _hook_naming(field: str, text: TemplatedText) -> HookParams:
    if field == "subject.key_expr":
        extra: dict[str, object] = {
            "subject": HookSubject(target_kind="tool", target_name="forward", kind="person", key_expr=text)
        }
    else:
        extra = {field: text}
    return HookParams(
        owner="k-fire",
        name="h",
        topic="events",
        target_kind="tool",
        target_name="forward",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        **extra,  # type: ignore[arg-type]
    )


_HOOK_SITES = ["condition", "subject.key_expr", "start_expr", "cancel_expr", "resume_expr", "extras_expr"]


@pytest.mark.parametrize("site", _HOOK_SITES)
async def test_register_refuses_a_stored_id_the_store_lacks(stored: InMemoryTextStorage, site: str) -> None:
    manager = InMemoryHooksManager(_settings())
    line = f"stored id 'jq/missing' at {site} is not a stored template"
    with pytest.raises(ValueError, match="^" + re.escape(line) + "$"):
        await manager.register(_hook_naming(site, TemplatedText(id="jq/missing")))
    assert await manager.list_hooks() == {}


@pytest.mark.parametrize("site", _HOOK_SITES)
async def test_register_stores_a_hook_whose_stored_ids_exist(stored: InMemoryTextStorage, site: str) -> None:
    manager = InMemoryHooksManager(_settings())
    assert await manager.register(_hook_naming(site, TemplatedText(id=_STORED_JQ))) is True
    assert set(await manager.list_hooks()) == {"h"}


async def test_register_refuses_a_non_canonical_id_with_the_guard_line(stored: InMemoryTextStorage) -> None:
    manager = InMemoryHooksManager(_settings())
    prefix = "stored id './x' at subject.key_expr: non-canonical store key './x'"
    with pytest.raises(ValueError, match="^" + re.escape(prefix)):
        await manager.register(_hook_naming("subject.key_expr", TemplatedText(id="./x")))
    assert await manager.list_hooks() == {}


@pytest.mark.parametrize(
    "sharing", [{}, {"visibility": "shared", "shared_with": ["root"]}], ids=["private", "shared-with-the-restorer"]
)
async def test_a_restored_hook_whose_inline_condition_computes_its_include_name_renders_nothing(monkeypatch, sharing):
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.app.build import build_app

    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
    from .._fakes.memory_storage import InMemoryBytesStorage

    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/part", ".ready", owner="x", **sharing)
        manager = InMemoryHooksManager(_settings())
        hook = HookParams(
            owner="x",
            name="held",
            topic="t",
            target_kind="tool",
            target_name="noop",
            condition=TemplatedText(content='{% include "x/pa" ~ "rt" %}'),
        )
        provider = instance.app.storage.provider
        assert isinstance(provider, InMemoryBytesStorage)

        with bound_caller_identity("root", is_admin=True):
            assert await manager.restore(hook) is True

        assert [call for call in provider.calls if call[0] != "stat"] == []
        assert list(await manager.list_hooks()) == ["held"]
