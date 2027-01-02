"""A stored template resolves to its variant in the first language of the list that has one, then to the
bare id, and is refused loudly when none exists; the ``list_format`` filter formats a sequence with the
first language's CLDR patterns."""

from __future__ import annotations

import pytest
from tai42_contract.template import TemplateBodyError, TemplatedText, TemplateNotFoundError

from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager

from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates


def _manager(items: dict[str, str]) -> ResourceManager:
    registry = StorageRegistry()

    @registry.register_storage
    class Provider(InMemoryTextStorage):
        def __init__(self) -> None:
            super().__init__(items)

    return ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )


async def test_locale_variant_chain_prefers_specific_then_language_then_default() -> None:
    manager = _manager(
        {
            "welcome": "default",
            "welcome@he": "shalom",
            "welcome@he-IL": "shalom israel",
        }
    )
    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he-IL", "he")) == "shalom israel"
    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he",)) == "shalom"
    # No he-IL variant present -> falls back to the language variant.
    manager2 = _manager({"welcome": "default", "welcome@he": "shalom"})
    assert await manager2.render_templated_text(TemplatedText(id="welcome"), ("he-IL", "he")) == "shalom"
    # No locale variant at all -> the bare default variant is the last chain link.
    assert await manager2.render_templated_text(TemplatedText(id="welcome"), ("en-US", "en")) == "default"


async def test_the_languages_are_tried_in_their_order_before_the_bare_id() -> None:
    manager = _manager({"welcome": "default", "welcome@it": "ciao", "welcome@he": "shalom"})
    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("de-CH", "de", "it", "he")) == "ciao"
    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he", "it")) == "shalom"


async def test_no_variant_and_no_default_refuses_loudly() -> None:
    manager = _manager({"welcome@fr": "bonjour"})
    with pytest.raises(TemplateNotFoundError, match=r"welcome.*he"):
        await manager.render_templated_text(TemplatedText(id="welcome"), ("he",))


async def test_none_locale_renders_bare_template_unchanged() -> None:
    manager = _manager({"welcome": "hi {{ name }}", "welcome@he": "shalom"})
    assert await manager.render_templated_text(TemplatedText(id="welcome", kwargs={"name": "Ada"}), ()) == "hi Ada"


async def test_list_format_uses_the_render_locale() -> None:
    manager = _manager({})
    text = TemplatedText(content="{{ x | list_format }}", kwargs={"x": ["a", "b", "c"]})
    he = await manager.render_templated_text(text, ("he",))
    en = await manager.render_templated_text(text, ("en", "he"))
    assert he != en
    assert "and" in en


async def test_list_format_without_a_locale_raises() -> None:
    manager = _manager({})
    with pytest.raises(TemplateBodyError, match=r"^is not a renderable template: .*needs the subject's locale"):
        await manager.render_templated_text(
            TemplatedText(content="{{ x | list_format }}", kwargs={"x": ["a", "b"]}), ()
        )


async def test_list_format_unknown_locale_raises() -> None:
    manager = _manager({})
    with pytest.raises(TemplateBodyError, match=r"^is not a renderable template: .*no CLDR list patterns"):
        await manager.render_templated_text(
            TemplatedText(content="{{ x | list_format }}", kwargs={"x": ["a", "b"]}), ("zz",)
        )


async def test_reserved_locale_context_key_collision_raises() -> None:
    manager = _manager({})
    with pytest.raises(TemplateBodyError, match=r"^is not a renderable template: .*reserved render variable"):
        await manager.render_templated_text(
            TemplatedText(content="{{ ok }}", kwargs={"_tai_locale": "he", "ok": "x"}), ("he",)
        )
