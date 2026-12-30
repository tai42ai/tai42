"""Whether a manifest shows that nothing binds a tool its ``extensions`` maps name, and what the refusal says."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.manifest import Manifest
from tai42_skeleton.manifest.curated_operation import CuratedOperation, KeptOut
from tai42_skeleton.manifest.extended_tools import may_bind_tool, refuse_extensions_of_unbound_tools

_COMBOS = [["ext"]]


def _tools(title: str = "a", **rest: Any) -> dict[str, Any]:
    return {"title": title, "module": f"m.{title}", **rest}


def _mcp(title: str = "acme", **rest: Any) -> dict[str, Any]:
    return {"title": title, "config": {"type": "http", "url": "http://x/mcp"}, **rest}


def _no_operation(_name: str, _config: Any) -> None:
    return None


def _kept_out(name: str, _config: Any) -> CuratedOperation | None:
    return CuratedOperation(KeptOut("the tool is shut", "open it")) if name == "list_things" else None


def _may_bind(name: str, **document: Any) -> bool:
    return may_bind_tool(Manifest.model_validate(document), name, _no_operation)


@pytest.mark.parametrize(
    ("name", "document", "bound"),
    [
        pytest.param("acme__send", {"mcp": [_mcp()]}, True, id="server picks all"),
        pytest.param("acme__send", {"mcp": [_mcp(exclude=["acme__send"])]}, False, id="server excludes"),
        pytest.param("acme__send", {"mcp": [_mcp(include=["acme__read"])]}, False, id="server includes others"),
        pytest.param(
            "acme__send",
            {"mcp": [_mcp(include=["acme__send"], exclude=["acme__send"])]},
            True,
            id="server includes and excludes",
        ),
        pytest.param("ac_me__send", {"mcp": [_mcp("Ac-Me", exclude=["ac_me__send"])]}, False, id="title as served"),
        pytest.param(
            "acme__send",
            {"mcp": [_mcp(exclude=["acme__send"])], "tools": [_tools()]},
            False,
            id="a module with no include does not hold a server's name",
        ),
        pytest.param(
            "acme__send",
            {"mcp": [_mcp(exclude=["acme__send"])], "tools": [_tools(include=["acme__send"])]},
            True,
            id="a module's include names it",
        ),
        pytest.param("send", {"mcp": [_mcp(include=["send"])]}, True, id="server includes a name without its prefix"),
        pytest.param("send", {"mcp": [_mcp()]}, False, id="no prefix"),
        pytest.param("other__send", {"mcp": [_mcp()]}, True, id="a prefix no entry has"),
        pytest.param("send", {"tools": [_tools()]}, True, id="module exposes all"),
        pytest.param("send", {"tools": [_tools(exclude=["send"])]}, False, id="module excludes"),
        pytest.param("send", {"tools": [_tools(include=["read"])]}, False, id="module includes others"),
        pytest.param("send", {"tools": [_tools(exclude=["send"]), _tools("b")]}, True, id="another module may hold it"),
        pytest.param("send", {"lifecycle_modules": ["m"]}, True, id="a lifecycle module may hold it"),
        pytest.param("send", {"backend_module": "m"}, True, id="a slot's module may hold it"),
    ],
)
def test_what_a_manifest_shows_of_a_tool(name: str, document: dict[str, Any], bound: bool) -> None:
    assert _may_bind(name, **document) is bound


def test_an_operation_the_curation_lets_through_may_bind() -> None:
    manifest = Manifest.model_validate({"api_tools": {"exclude": ["other"]}})
    asked = []

    def curated_operation(name: str, config: Any) -> CuratedOperation:
        asked.append((name, config))
        return CuratedOperation()

    assert may_bind_tool(manifest, "list_things", curated_operation)
    assert asked == [("list_things", manifest.api_tools)]


@pytest.mark.parametrize(
    ("document", "refusal"),
    [
        pytest.param(
            {"mcp": [_mcp(exclude=["acme__send"], extensions={"acme__send": _COMBOS})]},
            "mcp[acme].extensions[acme__send]: the tool is on the exclude list of mcp[acme], so the server would not "
            "start; take it off that list, or remove its extensions",
            id="excluded by its server",
        ),
        pytest.param(
            {"mcp": [_mcp(include=["acme__read"], extensions={"acme__send": _COMBOS})]},
            "mcp[acme].extensions[acme__send]: the include list of mcp[acme] does not name the tool, so the server "
            "would not start; add it to that list, or remove its extensions",
            id="missing from its server's include",
        ),
        pytest.param(
            {"tools": [_tools(exclude=["send"])], "mcp": [_mcp(extensions={"send": _COMBOS})]},
            "mcp[acme].extensions[send]: the tool is on the exclude list of tools[a], so the server would not start; "
            "take it off that list, or remove its extensions",
            id="extended by one entry, excluded by another",
        ),
        pytest.param(
            {"tools": [_tools(include=["read"], extensions={"send": _COMBOS})]},
            "tools[a].extensions[send]: the include list of tools[a] does not name the tool, so the server would not "
            "start; add it to that list, or remove its extensions",
            id="missing from its module's include",
        ),
        pytest.param(
            {"tools": [_tools()], "api_tools": {"extensions": {"list_things": _COMBOS}}},
            "api_tools.extensions[list_things]: the tool is shut, so the server would not start; open it, or remove "
            "its extensions",
            id="operation api_tools keeps out, beside a module that may hold its name",
        ),
        pytest.param(
            {
                "tools": [_tools(exclude=["list_things"], extensions={"list_things": _COMBOS})],
                "api_tools": {"exclude": ["list_things"]},
            },
            "tools[a].extensions[list_things]: the tool is on the exclude list of tools[a] and api_tools, so the "
            "server would not start; take it off that list, or remove its extensions",
            id="excluded operation, extended and excluded by a module",
        ),
        pytest.param(
            {"mcp": [_mcp(extensions={"send": _COMBOS})]},
            "mcp[acme].extensions[send]: no entry of the manifest binds the tool, so the server would not start; "
            "bind it in an entry, or remove its extensions",
            id="nowhere",
        ),
    ],
)
def test_the_refusal_names_the_entry_the_tool_and_what_keeps_it_out(document: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValueError) as caught:  # noqa: PT011 the whole text is compared
        refuse_extensions_of_unbound_tools(Manifest.model_validate(document), _kept_out)
    assert str(caught.value) == refusal


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(
            {
                "tools": [_tools(include=["list_things"])],
                "api_tools": {"exclude": ["list_things"], "extensions": {"list_things": _COMBOS}},
            },
            id="a module's include names the excluded operation",
        ),
        pytest.param(
            {
                "tools": [_tools(extensions={"list_things": _COMBOS})],
                "api_tools": {"exclude": ["list_things"]},
            },
            id="a module extends the name of the excluded operation",
        ),
        pytest.param(
            {"tools": [_tools()], "api_tools": {"extensions": {"send": _COMBOS}}},
            id="api_tools extends a name no operation has",
        ),
    ],
)
def test_an_extended_tool_a_module_may_hold_passes(document: dict[str, Any]) -> None:
    refuse_extensions_of_unbound_tools(Manifest.model_validate(document), _kept_out)


def test_a_tool_with_nothing_to_let_it_in_is_refused_with_its_extensions_to_remove() -> None:
    def never_a_tool(_name: str, _config: Any) -> CuratedOperation:
        return CuratedOperation(KeptOut("the tool is shut", None))

    manifest = Manifest.model_validate({"api_tools": {"extensions": {"run": _COMBOS}}})
    with pytest.raises(ValueError, match=r"the tool is shut, so the server would not start; remove its extensions$"):
        refuse_extensions_of_unbound_tools(manifest, never_a_tool)
