"""The template-delete referee registry and its gather, the holders the delete gate reads."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import PLATFORM_TEMPLATE_DELETE_REFEREES
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.template.delete_referees import TemplateDeleteRefereeRegistry

from ..app._fixtures.reload import reload_with


def _holder(name: str, template_id: str = "jq/gate") -> ReferenceHolder:
    return ReferenceHolder(
        kind="hook", tag="hooks", name=name, summary=f"hook {name!r} names {template_id!r} at condition"
    )


async def _first() -> dict[str, list[ReferenceHolder]]:
    return {"jq/gate": [_holder("a")]}


async def _second() -> dict[str, list[ReferenceHolder]]:
    return {"jq/other": [_holder("b", "jq/other")], "jq/gate": [_holder("b")], "jq/none": []}


async def _not_a_dict() -> object:
    return [_holder("c")]


async def _an_empty_id() -> object:
    return {"": [_holder("c")]}


async def _a_non_string_id() -> object:
    return {1: [_holder("c")]}


async def _not_holders() -> object:
    return {"jq/gate": ["c"]}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> TemplateDeleteRefereeRegistry:
    fresh = TemplateDeleteRefereeRegistry()
    monkeypatch.setattr(instance.app._serving_core, "_template_delete_referee_registry", fresh)
    return fresh


def test_a_second_registration_of_one_referee_raises() -> None:
    reg = TemplateDeleteRefereeRegistry()
    reg.register(_first)
    with pytest.raises(ValueError, match="already registered"):
        reg.register(_first)


async def test_reset_clears_the_registry() -> None:
    reg = TemplateDeleteRefereeRegistry()
    reg.register(_first)
    reg.reset()
    assert await reg.held_templates() == {}


async def test_the_storage_facet_registers_into_the_registry(registry: TemplateDeleteRefereeRegistry) -> None:
    instance.app.storage.register_template_delete_referee(_first)
    assert await instance.app._template_delete_referee_registry.held_templates() == {"jq/gate": [_holder("a")]}


def test_each_epoch_holds_the_platform_referees_once_and_drops_a_plugins() -> None:
    manifest = Manifest.model_validate({})

    async def run() -> None:
        async with instance.app.app_context(manifest):
            assert instance.app._template_delete_referee_registry._referees == list(PLATFORM_TEMPLATE_DELETE_REFEREES)
            instance.app.storage.register_template_delete_referee(_first)
            await reload_with(instance.app, manifest)
            assert instance.app._template_delete_referee_registry._referees == list(PLATFORM_TEMPLATE_DELETE_REFEREES)

    asyncio.run(run())


async def test_the_gather_merges_every_referees_holdings_by_id_in_registration_order(
    registry: TemplateDeleteRefereeRegistry,
) -> None:
    registry.register(_second)
    registry.register(_first)
    held = await registry.held_templates()
    assert held == {"jq/other": [_holder("b", "jq/other")], "jq/gate": [_holder("b"), _holder("a")]}
    assert list(held) == ["jq/other", "jq/gate"]


@pytest.mark.parametrize("referee", [_not_a_dict, _an_empty_id, _a_non_string_id, _not_holders])
async def test_a_referee_answering_another_shape_raises_a_type_error_naming_it(
    registry: TemplateDeleteRefereeRegistry, referee: object
) -> None:
    registry.register(referee)  # type: ignore[arg-type]
    name = referee.__qualname__  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match=rf"referee .*{name} answered .*a referee answers a dict of held ids"):
        await registry.held_templates()
