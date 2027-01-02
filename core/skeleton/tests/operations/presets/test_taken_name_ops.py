"""Oracles for the one list of tools' and connectors' names: what each name's holder is, and the one
refusal create, rename and the validate dry run answer for a held one."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastmcp.tools.base import Tool
from tai42_contract.manifest import ExtensionElement, MCPConfig, TaiMCPConfig
from tai42_contract.presets import PresetBody

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.presets import taken_name
from tai42_skeleton.operations.presets.rename import rename_preset
from tai42_skeleton.operations.presets.validate import validate_preset
from tai42_skeleton.tools.binding.surface import add_surface_tool
from tai42_skeleton.tools.naming import connector_names

from ...connectors.conftest import form_descriptor, install
from .conftest import _create, _manifest, stored_by_a_sibling


async def _nothing() -> None:
    return None


# Each case: the held name, how it comes to be held, and its holder.
_HELD: dict[str, tuple[str, Callable[[], Awaitable[None]], str]] = {
    "a bound tool": ("echo", _nothing, "the manifest entry fx"),
    "a bound tool over a stored preset": ("echo", lambda: stored_by_a_sibling("echo"), "the manifest entry fx"),
    "a bound preset": ("dup", lambda: _create("dup"), "preset dup"),
    "a bound preset's branch": ("dup_exta", lambda: _create("dup", extensions=[["exta"]]), "preset dup"),
    "a stored preset": ("held", lambda: stored_by_a_sibling("held"), "preset held"),
    "a stored preset's branch": (
        "held_exta_extb",
        lambda: stored_by_a_sibling("held", [["exta", "extb"]]),
        "preset held",
    ),
    "a connector": ("acme", _nothing, "connector acme"),
    "a connector's sub-service": ("acme_mail", _nothing, "connector acme"),
    "an mcp entry": ("remote_box", _nothing, "the manifest entry Remote-Box"),
}


@pytest.fixture
def _connectors_and_an_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connector of two sub-services and one of a single one installed, beside one ``mcp`` entry."""
    with registry.registrations_fresh():
        install(form_descriptor("acme", "mail", "files"), form_descriptor("solo", "api"))
        connectors = registry.list_connectors()
    _an_entry_titled(monkeypatch, "Remote-Box", connectors)


def _an_entry_titled(monkeypatch: pytest.MonkeyPatch, title: str, connectors: Any = None) -> None:
    """One ``mcp`` entry of ``title`` among the connectors' names, beside ``connectors`` or the installed ones."""
    entry = TaiMCPConfig(title=title, include=[], config=MCPConfig(type="http", url="http://x/mcp"))

    async def names(_asked: Collection[str]) -> dict[str, str]:
        return connector_names(registry.list_connectors() if connectors is None else connectors, [entry])

    monkeypatch.setattr(taken_name, "_live_connector_names", names)


async def _create_named(name: str) -> None:
    await _create(name)


async def _rename_to(name: str) -> None:
    await _create("src")
    await rename_preset("src", name)


async def _validate_named(name: str) -> Any:
    return await validate_preset(name=name, base_tool="weather")


_DOORS: dict[str, Callable[[str], Awaitable[Any]]] = {
    "create": _create_named,
    "rename": _rename_to,
    "validate": _validate_named,
}


@pytest.mark.usefixtures("_connectors_and_an_entry")
@pytest.mark.parametrize("held", list(_HELD))
@pytest.mark.parametrize("door", list(_DOORS))
def test_a_held_name_is_refused_alike_at_create_rename_and_validate(versioning_pg, held: str, door: str) -> None:
    name, hold, holder = _HELD[held]
    text = f"{name} is taken by {holder}"

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await hold()
            if door == "validate":
                assert await _DOORS[door](name) == {"valid": False, "error": text}
            else:
                with pytest.raises(ConflictError) as caught:
                    await _DOORS[door](name)
                assert caught.value.message == text

    asyncio.run(run())


@pytest.mark.parametrize("door", list(_DOORS))
def test_a_custom_connector_s_name_is_held_before_this_worker_mounts_it(
    versioning_pg, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    async def held(names: Collection[str]) -> set[str]:
        return {"beacon"} & set(names)

    monkeypatch.setattr(taken_name, "held_connector_names", held)
    text = "beacon is taken by connector beacon"

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            assert await taken_name.standing_holder("beacon__send") == "connector beacon"
            if door == "validate":
                assert await _DOORS[door]("beacon") == {"valid": False, "error": text}
            else:
                with pytest.raises(ConflictError) as caught:
                    await _DOORS[door]("beacon")
                assert caught.value.message == text

    asyncio.run(run())


@pytest.mark.usefixtures("_connectors_and_an_entry")
def test_a_free_name_is_not_refused(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            for free in ("fresh", "solo_api", "acme_other"):
                await taken_name.refuse_taken_name(free, [["exta"]])

    asyncio.run(run())


_EXTA: list[list[ExtensionElement]] = [["exta"]]
_EXTB: list[list[ExtensionElement]] = [["extb"]]
_EXTA_EXTB: list[list[ExtensionElement]] = [["exta", "extb"]]
_EXTA_PLUS_EXTB: list[list[ExtensionElement]] = [["exta"], ["extb"]]


@dataclass(frozen=True)
class _Holding:
    """How the deployment comes to hold a name before a new version of the preset ``p`` is written.

    ``p`` is created here (``created``), stored by a sibling and bound by nothing here (``stored``), or
    created here from ``bound`` while a later version of ``replaced`` was stored elsewhere and is not yet
    applied here (``replaced``). The holders, each under its own name: a tool that is no preset bound
    here, another preset created here, a sibling's stored preset with its extensions, a connector with
    its sub-services, an ``mcp`` entry by its title.
    """

    writer: str = "created"
    replaced: list[list[ExtensionElement]] = field(default_factory=lambda: _EXTA)
    bound: list[list[ExtensionElement]] = field(default_factory=lambda: _EXTA)
    tool: str | None = None
    preset_here: str | None = None
    sibling: tuple[str, list[list[ExtensionElement]]] | None = None
    connector: tuple[str, ...] | None = None
    entry: str | None = None


async def _held(holding: _Holding, monkeypatch: pytest.MonkeyPatch) -> PresetBody:
    """Make ``holding`` stand; the active body of ``p`` the write replaces."""
    if holding.tool is not None:
        add_surface_tool(instance.app._fast_mcp, Tool.from_function(lambda text: text, name=holding.tool))
    if holding.preset_here is not None:
        await _create(holding.preset_here)
    if holding.writer == "stored":
        await stored_by_a_sibling("p", holding.replaced)
    else:
        await _create("p", extensions=holding.bound if holding.writer == "replaced" else holding.replaced)
        if holding.writer == "replaced":
            await instance.app.presets.store.save_version("p", extensions=holding.replaced)
    if holding.sibling is not None:
        await stored_by_a_sibling(*holding.sibling)
    if holding.connector is not None:
        install(form_descriptor(*holding.connector))
    if holding.entry is not None:
        _an_entry_titled(monkeypatch, holding.entry)
    return (await instance.app.presets.get_active_versioned_body("p")).body


# A new version or a rollback of ``p`` over a version composing ``p_exta``: what the list answers for each name
# the write may ask, its own, a branch the replaced version holds and a branch the body adds, against each
# holder. Each row: the holding, the extensions the body composes, and the refusal, ``None`` where it passes.
# A row no state can hold is absent: the writer's record is the one under its name, and this worker binds
# every branch of a preset it binds or none.
_ASKED: dict[str, tuple[_Holding, list[list[ExtensionElement]], str | None]] = {
    "its own name, a connector's": (_Holding(connector=("p", "api")), _EXTA, None),
    "its own name, an mcp entry's": (_Holding(entry="P"), _EXTA, None),
    "its own name, a bound tool's": (_Holding(writer="stored", tool="p"), _EXTA, None),
    "a kept branch, a stored preset's name": (_Holding(sibling=("p_exta", [])), _EXTA, None),
    "a kept branch, a stored preset's branch": (
        _Holding(replaced=_EXTA_EXTB, sibling=("p_exta", _EXTB)),
        _EXTA_EXTB,
        None,
    ),
    "a kept branch, another preset's bound here": (_Holding(writer="stored", preset_here="p_exta"), _EXTA, None),
    "a kept branch, a bound tool's": (_Holding(writer="stored", tool="p_exta"), _EXTA, None),
    "a kept branch, a connector's": (_Holding(connector=("p_exta", "api")), _EXTA, None),
    "a kept branch, an mcp entry's": (_Holding(entry="P-Exta"), _EXTA, None),
    "an added branch, nobody's": (_Holding(), _EXTA_PLUS_EXTB, None),
    "an added branch, this worker's binding for p from a replaced version": (
        _Holding(writer="replaced", bound=_EXTA_PLUS_EXTB, replaced=_EXTA),
        _EXTA_PLUS_EXTB,
        None,
    ),
    "an added branch, another preset's bound here": (
        _Holding(preset_here="p_extb"),
        _EXTA_PLUS_EXTB,
        "p_extb is taken by preset p_extb",
    ),
    "an added branch, a bound tool's": (_Holding(tool="p_extb"), _EXTA_PLUS_EXTB, "p_extb is taken by the platform"),
    "an added branch, a stored preset's name": (
        _Holding(sibling=("p_extb", [])),
        _EXTA_PLUS_EXTB,
        "p_extb is taken by preset p_extb",
    ),
    "an added branch, a stored preset's branch": (
        _Holding(sibling=("p_exta", _EXTB)),
        _EXTA_EXTB,
        "p_exta_extb is taken by preset p_exta",
    ),
    "an added branch, a stored preset's name, this worker binding it for p from a replaced version": (
        _Holding(writer="replaced", bound=_EXTA, replaced=[], sibling=("p_exta", [])),
        _EXTA,
        "p_exta is taken by preset p_exta",
    ),
    "an added branch, a connector's": (
        _Holding(connector=("p_extb", "api")),
        _EXTA_PLUS_EXTB,
        "p_extb is taken by connector p_extb",
    ),
    "an added branch, a connector's sub-service, the connector under the own name and a kept branch too": (
        _Holding(connector=("p", "exta", "extb")),
        _EXTA_PLUS_EXTB,
        "p_extb is taken by connector p",
    ),
    "an added branch, an mcp entry's": (
        _Holding(entry="P-Extb"),
        _EXTA_PLUS_EXTB,
        "p_extb is taken by the manifest entry P-Extb",
    ),
}


@pytest.mark.parametrize("asked", list(_ASKED))
def test_what_a_new_version_asks_of_the_list_and_of_whom(
    versioning_pg, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    holding, extensions, refusal = _ASKED[asked]

    async def run() -> None:
        with registry.registrations_fresh():
            async with instance.app.app_context(_manifest()):
                replaced = await _held(holding, monkeypatch)
                if refusal is None:
                    await taken_name.refuse_taken_name("p", extensions, replaces=replaced)
                    return
                with pytest.raises(ConflictError) as caught:
                    await taken_name.refuse_taken_name("p", extensions, replaces=replaced)
                assert caught.value.message == refusal

    asyncio.run(run())


@pytest.mark.usefixtures("_connectors_and_an_entry")
def test_the_holders_of_several_names_are_read_at_once_and_a_free_one_is_absent(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await stored_by_a_sibling("held")
            assert await taken_name.name_holders(["fresh", "held", "acme_mail", "echo", "remote_box"]) == {
                "held": "preset held",
                "acme_mail": "connector acme",
                "echo": "the manifest entry fx",
                "remote_box": "the manifest entry Remote-Box",
            }

    asyncio.run(run())


def test_a_name_no_person_typed_is_refused_for_a_bound_tool_alone(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await stored_by_a_sibling("held")
            taken_name.refuse_bound_name("held")
            with pytest.raises(ConflictError, match=r"^echo is taken by the manifest entry fx$"):
                taken_name.refuse_bound_name("echo")

    asyncio.run(run())


@pytest.mark.usefixtures("_connectors_and_an_entry")
def test_what_a_name_stands_under_is_its_own_holder_or_its_prefix_s(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await stored_by_a_sibling("held", [["exta"]])
            assert {name: await taken_name.standing_holder(name) for name in (*_STANDS, *_FALLEN)} == {
                **_STANDS,
                **dict.fromkeys(_FALLEN),
            }
            assert await taken_name.tool_name_holder("acme") is None

    asyncio.run(run())


_STANDS = {
    "echo": "the manifest entry fx",
    "held_exta": "preset held",
    "acme_mail__send": "connector acme",
    "remote_box__send__now": "the manifest entry Remote-Box",
}
# A connector's own name is no tool's, and only the text before the first ``__`` is a prefix.
_FALLEN = ("gone", "gone__send", "acme", "acme_mail_send")
