"""The kit-side renderer: it hands a templated text to the bound app's resource manager.

The helper adds no rendering of its own — it is the seam that lets code below the
skeleton render a templated text — so these tests pin what it passes through and what it
returns.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_kit.utils.render import (
    SchemaBodyError,
    TextBodyError,
    render_templated_text,
    resolve_schema_body,
    resolve_text_body,
)


class _FakeResourceManager:
    """Records every text it is handed and answers a stored id from a map.

    An unknown id raises the seam's ``TemplateNotFoundError``; ``fault``, when set, is raised
    instead of any render, standing for a failure that is not the author's.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[TemplatedText, tuple[str, ...]]] = []
        self.held: list[tuple[TemplatedText, str]] = []
        self.resources: dict[str, str] = {}
        self.fault: Exception | None = None

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        self.calls.append((text, locales))
        return self._rendered(text)

    async def render_held_text(self, text: TemplatedText, holder: Callable[[], Awaitable[str]]) -> str:
        self.held.append((text, await holder()))
        return self._rendered(text)

    def _rendered(self, text: TemplatedText) -> str:
        if self.fault is not None:
            raise self.fault
        if text.id is not None:
            if text.id not in self.resources:
                raise TemplateNotFoundError(f"references stored id {text.id!r}, which could not be fetched: not stored")
            return self.resources[text.id]
        return f"{text.content}|{sorted(text.kwargs.items())}"


@pytest.fixture
def manager():
    fake = _FakeResourceManager()
    app: Any = SimpleNamespace(storage=SimpleNamespace(resource_manager=fake))
    with tai42_app.bound(app):
        yield fake


async def test_inline_text_renders_through_the_manager(manager: _FakeResourceManager) -> None:
    text = TemplatedText(content="Hi {{ who }}", kwargs={"who": "Ada"})
    assert await render_templated_text(text) == "Hi {{ who }}|[('who', 'Ada')]"
    assert manager.calls == [(text, ())]


async def test_stored_text_renders_through_the_manager(manager: _FakeResourceManager) -> None:
    manager.resources["greeting"] = "Shalom"
    assert await render_templated_text(TemplatedText(id="greeting")) == "Shalom"


async def test_the_languages_reach_the_manager(manager: _FakeResourceManager) -> None:
    manager.resources["greeting"] = "Shalom"
    await render_templated_text(TemplatedText(id="greeting"), ("he-IL", "he"))
    assert manager.calls[0][1] == ("he-IL", "he")


async def test_a_manager_failure_propagates(manager: _FakeResourceManager) -> None:
    manager.fault = KeyError("absent")
    with pytest.raises(KeyError):
        await render_templated_text(TemplatedText(id="absent"))


@pytest.mark.parametrize("resolve", [resolve_schema_body, resolve_text_body])
async def test_a_failure_that_is_not_the_authors_propagates_out_of_the_body_resolvers(
    manager: _FakeResourceManager, resolve: Any
) -> None:
    manager.fault = ConnectionError("store down")
    with pytest.raises(ConnectionError, match="store down"):
        await resolve("f", TemplatedText(id="s"))


# --------------------------------------------------------------------------- #
# resolve_schema_body: the TemplatedText | dict authored-schema-body union      #
# --------------------------------------------------------------------------- #
async def test_resolve_schema_body_none_and_inline_dict_passthrough(manager: _FakeResourceManager) -> None:
    # ``None`` is the unset body; an inline dict is the schema document itself, returned as-is
    # with no render (the inline author sees no change).
    assert await resolve_schema_body("f", None) is None
    inline = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert await resolve_schema_body("f", inline) is inline
    assert manager.calls == []


async def test_resolve_schema_body_by_id_renders_and_parses(manager: _FakeResourceManager) -> None:
    manager.resources["s"] = '{"type": "object", "properties": {"n": {"type": "integer"}}}'
    assert await resolve_schema_body("f", TemplatedText(id="s")) == {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
    }


async def _alice() -> str:
    return "alice"


async def test_resolve_schema_body_a_record_holds_renders_in_its_holder_s_right(manager: _FakeResourceManager) -> None:
    manager.resources["s"] = '{"type": "object"}'
    text = TemplatedText(id="s")
    assert await resolve_schema_body("f", text, holder=_alice) == {"type": "object"}
    assert (manager.held, manager.calls) == ([(text, "alice")], [])


async def test_resolve_schema_body_a_record_holds_is_refused_naming_the_record_and_the_stored_id(
    manager: _FakeResourceManager,
) -> None:
    manager.resources["s"] = "not json at all"
    with pytest.raises(
        SchemaBodyError, match=r"^template 'demo' schema: its stored id 's' did not render to valid JSON"
    ):
        await resolve_schema_body("template 'demo' schema", TemplatedText(id="s"), holder=_alice)
    with pytest.raises(
        SchemaBodyError, match=r"^template 'demo' schema references stored id 'absent', which could not be fetched"
    ):
        await resolve_schema_body("template 'demo' schema", TemplatedText(id="absent"), holder=_alice)


async def test_resolve_schema_body_by_id_unfetchable_raises(manager: _FakeResourceManager) -> None:
    with pytest.raises(SchemaBodyError) as caught:
        await resolve_schema_body("myfield", TemplatedText(id="absent"))
    assert str(caught.value) == "myfield references stored id 'absent', which could not be fetched: not stored"


async def test_resolve_schema_body_invalid_json_raises(manager: _FakeResourceManager) -> None:
    manager.resources["s"] = "not json at all"
    with pytest.raises(SchemaBodyError, match="did not render to valid JSON"):
        await resolve_schema_body("myfield", TemplatedText(id="s"))


async def test_resolve_schema_body_non_object_raises(manager: _FakeResourceManager) -> None:
    manager.resources["s"] = "[1, 2, 3]"
    with pytest.raises(SchemaBodyError, match="rendered to a list, not a JSON object"):
        await resolve_schema_body("myfield", TemplatedText(id="s"))


async def test_resolve_text_body_none_and_plain_text(manager: _FakeResourceManager) -> None:
    assert await resolve_text_body("input_map", None) is None
    assert await resolve_text_body("input_map", "{a: .b}") == "{a: .b}"
    assert manager.calls == []


async def test_resolve_text_body_renders_inline_and_stored(manager: _FakeResourceManager) -> None:
    manager.resources["map"] = ".temp"
    assert await resolve_text_body("output_map", TemplatedText(id="map")) == ".temp"
    inline = TemplatedText(content="{x: .y}")
    assert await resolve_text_body("output_map", inline) == "{x: .y}|[]"
    assert manager.calls == [(TemplatedText(id="map"), ()), (inline, ())]


async def test_resolve_text_body_renders_a_held_body_in_its_holder_s_right(manager: _FakeResourceManager) -> None:
    async def alice() -> str:
        return "alice"

    manager.resources["map"] = ".temp"
    held = TemplatedText(id="map")
    assert await resolve_text_body("output_map", held, holder=alice) == ".temp"
    assert (manager.held, manager.calls) == ([(held, "alice")], [])


async def test_resolve_text_body_unrenderable_names_the_field_and_the_id(manager: _FakeResourceManager) -> None:
    with pytest.raises(TextBodyError) as caught:
        await resolve_text_body("preset 'p' input_map", TemplatedText(id="absent"))
    assert str(caught.value) == (
        "preset 'p' input_map references stored id 'absent', which could not be fetched: not stored"
    )


@pytest.mark.parametrize("value", ["", "   \n", TemplatedText(id="blank")])
async def test_resolve_text_body_refuses_an_empty_program(manager: _FakeResourceManager, value: object) -> None:
    manager.resources["blank"] = "  "
    with pytest.raises(TextBodyError) as caught:
        await resolve_text_body("output_map", value)  # pyright: ignore[reportArgumentType]
    assert str(caught.value) == "output_map is empty; send null to clear it"
