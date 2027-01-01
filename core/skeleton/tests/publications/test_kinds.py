"""The page kinds of a deployment: registered at a plugin's import, listed by name, rebuilt by a reload."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from tai42_contract.app import AppPageKinds

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.publications import kinds

from ..app._fixtures.reload import reload_with
from ._pages import PagesKind

_PAGES_MODULE = "tests.publications._page_kind_mod"
_RESERVED_MODULE = "tests.publications._reserved_page_kind_mod"


@pytest.fixture(autouse=True)
def _no_page_kind() -> Iterator[None]:
    kinds.abort_staging()
    kinds.reset_page_kind_registry()
    yield
    kinds.abort_staging()
    kinds.reset_page_kind_registry()


def _manifest(*modules: str) -> Manifest:
    return Manifest.model_validate({"channel_modules": list(modules)})


def _names() -> list[str]:
    return [kind.name for kind in kinds.installed_page_kinds()]


def test_the_facet_registers_a_page_kind() -> None:
    pages = PagesKind()
    assert isinstance(app.page_kinds, AppPageKinds)
    app.page_kinds.register(pages)
    assert kinds.page_kind("pages") is pages
    assert kinds.installed_page_kinds() == [pages]


def test_a_kind_no_plugin_registers_is_none() -> None:
    assert kinds.page_kind("pages") is None
    assert kinds.installed_page_kinds() == []


def test_the_page_kinds_are_listed_in_name_order() -> None:
    for name in ("polls", "boards", "pages"):
        kinds.register_page_kind(PagesKind(name))
    assert _names() == ["boards", "pages", "polls"]


@pytest.mark.parametrize("name", ["files", "app"])
def test_a_name_of_the_platform_s_own_kinds_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match=rf"^page kind {name}: the name is the platform's own kind$"):
        kinds.register_page_kind(PagesKind(name))
    assert kinds.page_kind(name) is None


def test_a_second_registration_of_one_name_is_refused() -> None:
    first = PagesKind()
    kinds.register_page_kind(first)
    with pytest.raises(ValueError, match=r"^page kind pages is already registered$"):
        kinds.register_page_kind(PagesKind())
    assert kinds.page_kind("pages") is first


def test_a_staged_registration_serves_only_once_committed() -> None:
    kinds.begin_staging()
    kinds.register_page_kind(PagesKind())
    assert _names() == []
    kinds.commit_staging()
    assert _names() == ["pages"]


def test_a_refused_page_kind_aborts_the_boot_naming_its_module_and_the_reason() -> None:
    async def boot() -> None:
        async with app.app_context(_manifest(_RESERVED_MODULE)):
            pass

    with pytest.raises(CorePluginBootError) as refused:
        asyncio.run(boot())
    assert _RESERVED_MODULE in str(refused.value)
    assert "page kind files: the name is the platform's own kind" in str(refused.value)


def test_a_second_boot_in_one_process_registers_the_kind_again() -> None:
    async def boot() -> None:
        async with app.app_context(_manifest(_PAGES_MODULE)):
            assert _names() == ["pages"]

    asyncio.run(boot())
    asyncio.run(boot())


def test_a_reload_registers_the_kind_again_and_drops_one_whose_plugin_left() -> None:
    async def run() -> None:
        async with app.app_context(_manifest(_PAGES_MODULE)):
            booted = kinds.page_kind("pages")
            assert booted is not None
            await reload_with(app, _manifest(_PAGES_MODULE))
            assert _names() == ["pages"]
            assert kinds.page_kind("pages") is not booted
            await reload_with(app, _manifest())
            assert _names() == []

    asyncio.run(run())


def test_a_failed_reload_keeps_the_served_page_kinds() -> None:
    async def run() -> None:
        async with app.app_context(_manifest(_PAGES_MODULE)):
            booted = kinds.page_kind("pages")
            with pytest.raises(CorePluginBootError):
                await reload_with(app, _manifest(_PAGES_MODULE, _RESERVED_MODULE))
            assert booted is not None
            assert kinds.page_kind("pages") is booted

    asyncio.run(run())
