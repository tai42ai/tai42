"""ResourceManager rendering: the sandboxed engine, ``render_templated_text`` from inline content
and from a stored id, and the fetch + compile path of a stored template. All storage is an
in-memory ``Storage`` double."""

from __future__ import annotations

import asyncio

import pytest
from jinja2.exceptions import SecurityError
from tai42_contract.template import TemplateBodyError, TemplatedText, TemplateNotFoundError

from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.dependency_preload import DependencyPreload
from tai42_skeleton.template.include_checks import IncludeChecks
from tai42_skeleton.template.render_locale import with_locale

from .._fakes.stored_use import EveryStoredIdUsable
from ._manager_fixtures import _manager

# --- sandboxed engine (SSTI is blocked) -------------------------------------


async def test_sandbox_blocks_dunder_traversal_chain() -> None:
    """The shared engine is a ``SandboxedEnvironment``: a full dunder traversal +
    call chain (the classic SSTI-to-RCE reach for subprocess primitives) is refused at render
    as a body that does not render, caused by the sandbox's ``SecurityError``, never run."""
    manager, _ = _manager()
    with pytest.raises(TemplateBodyError, match=r"^is not a renderable template: ") as refused:
        await manager.render_templated_text(TemplatedText(content="{{ ''.__class__.__mro__[1].__subclasses__() }}"))
    cause = refused.value.__cause__
    assert cause is not None
    assert isinstance(cause.__cause__, SecurityError)


async def test_sandbox_leaves_normal_rendering_intact() -> None:
    """Ordinary variable/filter rendering is unaffected by the sandbox."""
    manager, _ = _manager()
    rendered = await manager.render_templated_text(TemplatedText(content="{{ name | upper }}", kwargs={"name": "ada"}))
    assert rendered == "ADA"


# --- render_templated_text: the two sources ---------------------------------


async def test_render_templated_text_empty_content_renders_blank() -> None:
    """An explicit empty inline template renders as '' (content is honoured, not
    skipped as falsy)."""
    manager, _ = _manager()
    assert await manager.render_templated_text(TemplatedText(content="")) == ""


async def test_render_templated_text_via_stored_id() -> None:
    manager, _ = _manager({"g.j2": "Hi {{ name }}"})
    rendered = await manager.render_templated_text(TemplatedText(id="g.j2", kwargs={"name": "Z"}))
    assert rendered == "Hi Z"


_REFERENCE_TEXTS = [
    TemplatedText(content=""),
    TemplatedText(content="Hi {{ who }}", kwargs={"who": "there"}),
    TemplatedText(content="{{ x | upper }}", kwargs={"x": "ada"}),
]


async def _reference_render(manager: ResourceManager, text: TemplatedText, locales: tuple[str, ...]) -> str:
    """The rendering path of an inline text spelled out: its content compiles in the sandboxed
    engine and renders with the text's own kwargs under the resolved locale."""
    assert text.content is not None
    context = with_locale(text.kwargs, locales)
    content = text.content
    loop = asyncio.get_running_loop()

    def _render() -> str:
        preload = DependencyPreload(manager._render_cache, manager._load_by_id)
        with manager._render_scope(loop, preload, IncludeChecks(EveryStoredIdUsable(), None, frozenset())):
            return manager._render_cache.inline(content).template.render(**context)

    return await asyncio.to_thread(_render)


@pytest.mark.parametrize("text", _REFERENCE_TEXTS)
@pytest.mark.parametrize("locales", [(), ("he",)])
async def test_render_templated_text_matches_the_reference_render(
    text: TemplatedText, locales: tuple[str, ...]
) -> None:
    manager, _ = _manager({"g.j2": "Hi {{ name }}", "empty.j2": ""})
    assert await manager.render_templated_text(text, locales) == await _reference_render(manager, text, locales)


@pytest.mark.parametrize(
    ("text", "rendered"),
    [(TemplatedText(id="g.j2", kwargs={"name": "Z"}), "Hi Z"), (TemplatedText(id="empty.j2"), "")],
)
@pytest.mark.parametrize("locales", [(), ("he",)])
async def test_a_stored_text_with_no_variant_renders_as_stored_for_every_locale(
    text: TemplatedText, rendered: str, locales: tuple[str, ...]
) -> None:
    manager, _ = _manager({"g.j2": "Hi {{ name }}", "empty.j2": ""})
    assert await manager.render_templated_text(text, locales) == rendered


# --- fetch + compile error path ---------------------------------------------


async def test_fetch_and_compile_empty_content_renders_empty() -> None:
    """A present-but-empty stored template is valid: it renders to empty, never
    mistaken for a missing template."""
    manager, _ = _manager({"empty.j2": ""})
    assert await manager.render_templated_text(TemplatedText(id="empty.j2")) == ""


async def test_fetch_and_compile_missing_template_raises() -> None:
    """A genuinely missing template (storage raises FileNotFoundError) surfaces
    as a typed ``TemplateNotFoundError`` (mapped to 404 by the HTTP surface)."""
    manager, _ = _manager({"present.j2": "x"})
    with pytest.raises(TemplateNotFoundError, match="not found"):
        await manager.render_templated_text(TemplatedText(id="absent.j2"))
