"""The preset map rules: both texts resolved, the input map paired with an input schema, both compiled."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_kit.utils.render import TextBodyError

from tai42_skeleton.presets.maps import (
    INPUT_MAP_VARIABLES,
    OUTPUT_MAP_VARIABLES,
    PresetMapError,
    resolve_preset_maps,
)

from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.template_renderer import FakeTemplateRenderer


async def _alice() -> str:
    return "alice"


@pytest.fixture
def manager():
    fake = FakeTemplateRenderer({"in": "{city: .where, unit: $fixed.unit}", "out": ".temp"})
    app: Any = SimpleNamespace(storage=SimpleNamespace(resource_manager=fake))
    with tai42_app.bound(app):
        yield fake


def test_the_declared_variables() -> None:
    assert INPUT_MAP_VARIABLES == ("fixed", "converted")
    assert OUTPUT_MAP_VARIABLES == ()


async def test_no_maps_resolve_to_none(manager: FakeTemplateRenderer) -> None:
    assert await resolve_preset_maps("p", None, None, has_input_schema=False, owner=_alice) == (None, None)


async def test_text_and_stored_maps_resolve_and_compile(manager: FakeTemplateRenderer) -> None:
    assert await resolve_preset_maps(
        "p", TemplatedText(id="in"), TemplatedText(id="out"), has_input_schema=True, owner=_alice
    ) == (
        "{city: .where, unit: $fixed.unit}",
        ".temp",
    )
    assert await resolve_preset_maps("p", None, "{mapped: .}", has_input_schema=False, owner=_alice) == (
        None,
        "{mapped: .}",
    )


async def test_an_input_map_needs_an_input_schema(manager: FakeTemplateRenderer) -> None:
    with pytest.raises(PresetMapError) as caught:
        await resolve_preset_maps("p", ".", None, has_input_schema=False, owner=_alice)
    assert str(caught.value) == "an input map needs an input schema that describes what the caller sends"


async def test_an_input_map_that_does_not_compile(manager: FakeTemplateRenderer) -> None:
    with pytest.raises(PresetMapError, match=r"^input_map is refused: .*\$nope is not defined"):
        await resolve_preset_maps("p", ".a + $nope", None, has_input_schema=True, owner=_alice)
    with pytest.raises(PresetMapError, match=r"^input_map is refused: "):
        await resolve_preset_maps("p", "{a: ", None, has_input_schema=True, owner=_alice)


@pytest.mark.parametrize("variable", ["fixed", "converted"])
async def test_an_output_map_cannot_read_an_input_map_s_variable(manager: FakeTemplateRenderer, variable: str) -> None:
    with pytest.raises(PresetMapError, match=rf"^output_map is refused: .*\${variable} is not defined"):
        await resolve_preset_maps("p", None, f".a + ${variable}.b", has_input_schema=False, owner=_alice)


async def test_an_input_map_reads_the_converted_files(manager: FakeTemplateRenderer) -> None:
    program = "{texts: [.documents[] | $converted[.].text]}"
    assert await resolve_preset_maps("p", program, None, has_input_schema=True, owner=_alice) == (program, None)


async def test_an_unrenderable_or_empty_map_is_a_text_body_error(manager: FakeTemplateRenderer) -> None:
    with pytest.raises(
        TextBodyError, match=r"^preset 'p' input_map references stored id 'absent', which could not be fetched"
    ):
        await resolve_preset_maps("p", TemplatedText(id="absent"), None, has_input_schema=True, owner=_alice)
    with pytest.raises(TextBodyError, match=r"^preset 'p' output_map is empty; send null to clear it$"):
        await resolve_preset_maps("p", None, "  ", has_input_schema=False, owner=_alice)


async def test_the_maps_are_rendered_and_composed_as_their_owner(manager: FakeTemplateRenderer) -> None:
    asked = serve_owner_views(alice="def mine: .;", bob="def his: .;")
    assert manager.stored is not None
    manager.stored |= {"in": "mine", "out": "his"}
    assert await resolve_preset_maps("p", TemplatedText(id="in"), None, has_input_schema=True, owner=_alice) == (
        "mine",
        None,
    )
    assert (manager.holders, asked) == (["alice"], ["alice"])
    with pytest.raises(PresetMapError, match=r"^output_map is refused: .*his/0 is not defined"):
        await resolve_preset_maps("p", None, TemplatedText(id="out"), has_input_schema=False, owner=_alice)
