"""The dispatch resolver: branch, preset, preset-over-branch, the arguments a preset makes
of the call's, the non-operation / cycle cases, and the refusal that keeps a rebuilding
operation surface from reading as "capability"."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import ArgTransform
from tai42_contract.tools import ComposedToolRef, ToolRefsExtractor

from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError, resolve_dispatch
from tai42_skeleton.operations import OperationRegistry, operation
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.tools.binding.preset_tool import AuthoredArguments, PresetTool
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._operation_faces import faced_operation


async def _wipe(target: str = "", mark: str = "") -> None:
    """The base tool every preset and branch here stands on."""


@dataclass
class _Body:
    base_tool: str
    fixed_kwargs: dict[str, Any] = field(default_factory=dict)


class _FakePresetManager:
    def __init__(self, specs: dict[str, _Body]) -> None:
        self._specs = specs

    def is_registered(self, name: str) -> bool:
        return name in self._specs

    def get_spec(self, name: str):
        return self._specs[name]


class _FakeTools:
    """The live tool surface: the tool ``wipe``, the ``branches`` over a base, and a live tool per preset of ``specs``.

    A preset named in ``authored`` takes any object and makes its base's arguments by what it names there.
    """

    def __init__(
        self,
        branches: dict[str, str] | None = None,
        *,
        specs: dict[str, _Body] | None = None,
        refs: dict[str, ToolRefsExtractor] | None = None,
        authored: dict[str, AuthoredArguments] | None = None,
    ) -> None:
        self._branches = branches or {}
        self._specs = specs or {}
        self._refs = refs or {}
        self._authored = authored or {}

    def base_of(self, name: str) -> str:
        return self._branches.get(name, name)

    def tool_refs_extractor(self, name: str) -> ToolRefsExtractor | None:
        return self._refs.get(name)

    async def get_tool(self, name: str) -> Tool:
        spec = self._specs.get(name)
        if spec is None:
            return FunctionTool.from_function(_wipe, name=name)
        tool = PresetTool.from_tool(
            await self.get_tool(spec.base_tool),
            name=name,
            transform_args={key: ArgTransform(hide=True, default=value) for key, value in spec.fixed_kwargs.items()},
        )
        assert isinstance(tool, PresetTool)
        tool.authored_arguments = self._authored.get(name)
        return tool


async def _never_made(_given: dict[str, Any], _converted: Mapping[str, Any], _owner: str | None) -> dict[str, Any]:
    raise AssertionError("the preset's arguments were made")


def _reg_with_op(name: str = "wipe") -> OperationRegistry:
    reg = OperationRegistry()

    @operation(name=name, summary="s", tags=["t"], registry=reg)
    async def _op(**_):
        return {}

    reg.record_projected({name})
    return reg


async def _calls(
    name: str,
    arguments: dict[str, Any],
    *,
    branches: dict[str, str] | None = None,
    specs: dict[str, _Body] | None = None,
    refs: dict[str, ToolRefsExtractor] | None = None,
    authored: dict[str, AuthoredArguments] | None = None,
    detached: bool = False,
) -> list[dict[str, Any]]:
    """The calls of ``wipe`` a dispatch of ``name`` with ``arguments`` is decided on."""
    resolved = await resolve_dispatch(
        name,
        arguments,
        tools=_FakeTools(branches, specs=specs, refs=refs, authored=authored),
        preset_manager=_FakePresetManager(specs or {}),
        registry=_reg_with_op("wipe"),
        detached=detached,
    )
    assert resolved is not None
    assert resolved.operation.name == "wipe"
    return resolved.calls


async def test_base_name_resolves_directly():
    assert await _calls("wipe", {"a": 1}) == [{"a": 1}]


async def test_branch_resolves_to_base_op():
    assert await _calls("wipe_cache", {}, branches={"wipe_cache": "wipe"}) == [{}]


async def test_a_branch_hands_on_the_arguments_the_tool_it_extends_presents():
    given = {"target": "a", "ttl": 5}
    assert await _calls("wipe_cache", given, branches={"wipe_cache": "wipe"}) == [{"target": "a"}]
    assert given == {"target": "a", "ttl": 5}


async def test_preset_over_branch_resolves():
    specs = {"p": _Body("wipe_cache")}
    assert await _calls("p", {}, branches={"wipe_cache": "wipe"}, specs=specs) == [{}]


async def test_a_preset_called_by_name_is_left_to_its_body():
    # Its body decides the arguments it makes, so none are made here.
    assert await _calls("p", {"where": "a"}, specs={"p": _Body("wipe")}, authored={"p": _never_made}) == []


async def test_a_presets_baked_kwargs_reach_the_call_arguments():
    # A baked value is a constant the caller cannot override, so the decision must see it.
    specs = {"p": _Body("wipe", {"target": "prod"})}
    assert await _calls("p", {"mark": "m"}, specs=specs, detached=True) == [{"mark": "m", "target": "prod"}]


async def test_layered_presets_bake_along_the_whole_chain():
    specs = {"outer": _Body("inner", {"mark": "m"}), "inner": _Body("wipe", {"target": "prod"})}
    assert await _calls("outer", {}, specs=specs, detached=True) == [{"mark": "m", "target": "prod"}]


async def _swapped(given: dict[str, Any], _converted: Mapping[str, Any], _owner: str | None) -> dict[str, Any]:
    return {"target": given["where"], "mark": given["target"]}


@pytest.mark.parametrize(("name", "detached"), [("p", True), ("p_cache", True), ("p_cache", False)])
async def test_a_preset_that_rearranges_its_inputs_is_decided_on_the_arguments_it_makes(name: str, detached: bool):
    # The caller's ``target`` is no target of the call: deciding on it would let ``where`` pass undecided.
    made = await _calls(
        name,
        {"target": "staging", "where": "prod"},
        branches={"p_cache": "p"},
        specs={"p": _Body("wipe")},
        authored={"p": _swapped},
        refs={"p_cache": lambda kwargs: [ComposedToolRef(name="p", tool_kwargs=kwargs)]},
        detached=detached,
    )
    assert made == [{"target": "prod", "mark": "staging"}]


async def test_a_call_whose_preset_cannot_make_its_arguments_is_decided_on_what_was_given():
    async def refuses_b(given: dict[str, Any], _converted: Mapping[str, Any], _owner: str | None) -> dict[str, Any]:
        if given["target"] == "b":
            raise ToolArgumentsRefusedError("p", "target: not b")
        return {**given, "mark": "made"}

    calls = await _calls(
        "p_each",
        {"items": [{"target": "a"}, {"target": "b"}]},
        branches={"p_each": "p"},
        specs={"p": _Body("wipe", {"mark": "fixed"})},
        authored={"p": refuses_b},
        refs={"p_each": _each_item("p")},
    )
    assert calls == [{"target": "a", "mark": "made"}, {"target": "b", "mark": "fixed"}]


async def test_a_decision_converts_no_file_and_makes_the_arguments_with_none():
    seen: list[Mapping[str, Any]] = []

    async def reads(given: dict[str, Any], converted: Mapping[str, Any], _owner: str | None) -> dict[str, Any]:
        seen.append(converted)
        return given

    given = {"target": "a", "mark": "m"}
    assert await _calls("p", given, specs={"p": _Body("wipe")}, authored={"p": reads}, detached=True) == [given]
    assert seen == [{}]


async def test_the_call_arguments_handed_in_are_never_mutated():
    arguments: dict[str, Any] = {}
    await _calls("p", arguments, specs={"p": _Body("wipe", {"target": "prod"})}, detached=True)
    assert arguments == {}


def _each_item(extended_tool: str) -> ToolRefsExtractor:
    """What reads a branch running ``extended_tool`` once per item of ``items``, and a further tool of its own."""

    def reads(kwargs: dict[str, Any]) -> list[ComposedToolRef]:
        if not isinstance(kwargs["items"], list):
            raise ValueError("items must be a list")
        return [
            *(ComposedToolRef(name=extended_tool, tool_kwargs=item) for item in kwargs["items"]),
            ComposedToolRef(name="follow_up", tool_kwargs={"target": "elsewhere"}),
        ]

    return reads


async def test_a_branch_declaring_calls_of_its_tool_stands_for_each_of_them():
    branches = {"p_each": "p", "wipe_each": "wipe"}
    specs = {"p": _Body("wipe", {"mark": "m"})}
    refs = {"p_each": _each_item("p"), "wipe_each": _each_item("wipe")}
    items = {"items": [{"target": "a"}, {"target": "b"}]}

    assert await _calls("wipe_each", items, branches=branches, refs=refs) == [{"target": "a"}, {"target": "b"}]
    assert await _calls("p_each", items, branches=branches, specs=specs, refs=refs) == [
        {"target": "a", "mark": "m"},
        {"target": "b", "mark": "m"},
    ]
    assert await _calls("wipe_each", {"items": []}, branches=branches, refs=refs) == [{}]


async def test_arguments_a_branch_cannot_read_its_calls_from_are_refused():
    with pytest.raises(BadRequestError, match=r"^arguments of 'wipe_each': items must be a list$"):
        await _calls(
            "wipe_each", {"items": "a"}, branches={"wipe_each": "wipe"}, refs={"wipe_each": _each_item("wipe")}
        )


async def test_a_preset_over_a_capability_tool_resolves_to_none_with_no_arguments_made():
    specs = {"p": _Body("toolbox_thing")}
    resolved = await resolve_dispatch(
        "p",
        {},
        tools=_FakeTools(specs=specs, authored={"p": _never_made}),
        preset_manager=_FakePresetManager(specs),
        registry=_reg_with_op("wipe"),
        detached=True,
    )
    assert resolved is None


async def test_non_operation_tool_resolves_to_none():
    reg = _reg_with_op("wipe")
    tools = _FakeTools({"toolbox_thing": "toolbox_base"})
    resolved = await resolve_dispatch("toolbox_thing", {}, tools=tools, preset_manager=None, registry=reg)
    assert resolved is None


async def test_resolution_cycle_terminates():
    reg = _reg_with_op("wipe")
    # A preset whose base is itself (pathological) must not loop forever.
    pm = _FakePresetManager({"loop": _Body("loop")})
    resolved = await resolve_dispatch("loop", {}, tools=_FakeTools(), preset_manager=pm, registry=reg)
    assert resolved is None


# -- the surface has to be settled for "not an operation" to mean anything ------


async def test_an_empty_operation_registry_refuses_instead_of_reading_as_a_capability():
    # A started app always holds leaf operations, so an empty registry is only ever the
    # cleared half of a rebuild; answering from it would classify a fenced operation as a
    # capability tool and dispatch it undecided.
    with pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        await resolve_dispatch("wipe", {}, tools=None, preset_manager=None, registry=OperationRegistry())


async def test_an_in_flight_rebuild_refuses_even_a_populated_registry():
    # The replay populates the registry as it goes, so only the rebuild mark says it is done.
    reg = _reg_with_op("wipe")

    with reg.rebuilding(), pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        await resolve_dispatch("toolbox_thing", {}, tools=None, preset_manager=None, registry=reg)

    # Finished: the settled surface classifies the same name as a capability again.
    assert await resolve_dispatch("toolbox_thing", {}, tools=None, preset_manager=None, registry=reg) is None


async def test_a_record_held_mid_rebuild_refuses_rather_than_resolving_without_its_route():
    # The replay restores records BEFORE the routers re-attach their route templates, so a
    # record held mid-rebuild has no template to synthesize a resource path from.
    reg = _reg_with_op("wipe")
    assert faced_operation(reg, "wipe").route_template is None

    with reg.rebuilding(), pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        await resolve_dispatch("wipe", {}, tools=None, preset_manager=None, registry=reg)

    # Settled again: the same name resolves to its record and the edge decision runs.
    resolved = await resolve_dispatch("wipe", {}, tools=None, preset_manager=None, registry=reg)
    assert resolved is not None
    assert resolved.operation.name == "wipe"


async def test_a_rebuild_that_raises_still_releases_the_unsettled_mark():
    # A reload that fails mid-rebuild must not refuse every dispatch for the process lifetime.
    reg = _reg_with_op("wipe")

    with pytest.raises(RuntimeError), reg.rebuilding():
        raise RuntimeError("reload body failed")

    assert await resolve_dispatch("toolbox_thing", {}, tools=None, preset_manager=None, registry=reg) is None


async def test_a_reload_gate_held_without_touching_the_operation_surface_does_not_refuse():
    # The reload gate has holders that never rebuild the operation registry (the periodic
    # failed-MCP re-probe), and a fire must not be dropped just because one is running.
    reg = _reg_with_op("wipe")

    async with reload_gate.synchronized():
        assert await resolve_dispatch("toolbox_thing", {}, tools=None, preset_manager=None, registry=reg) is None
        resolved = await resolve_dispatch("wipe", {}, tools=None, preset_manager=None, registry=reg)
        assert resolved is not None


async def test_a_face_under_a_declared_tool_name_resolves_to_its_operation():
    reg = OperationRegistry()

    @operation(name="send_it", summary="s", tags=["t"], tool_name="it", registry=reg)
    async def _op(**_):
        return {}

    reg.record_projected({"it"})
    resolved = await resolve_dispatch("it", {"a": 1}, tools=_FakeTools(), preset_manager=None, registry=reg)
    assert resolved is not None
    assert resolved.operation.name == "send_it"
    assert await resolve_dispatch("send_it", {}, tools=_FakeTools(), preset_manager=None, registry=reg) is None


async def test_a_registered_face_the_projection_left_out_resolves_to_no_operation():
    # The listed tools are the projection's: a registered operation it did not project is no
    # tool, so its name takes no per-call decision and its dispatch answers as an unknown tool.
    reg = _reg_with_op("wipe")

    @operation(name="list_things", summary="s", tags=["t"], registry=reg)
    async def _left_out(**_):
        return {}

    assert reg.face_names() == {"wipe", "list_things"}
    assert await resolve_dispatch("list_things", {}, tools=None, preset_manager=None, registry=reg) is None
    resolved = await resolve_dispatch("wipe", {}, tools=None, preset_manager=None, registry=reg)
    assert resolved is not None
    assert resolved.operation.name == "wipe"
