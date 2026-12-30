"""The dry-run combo check: ``check_combo`` binds a combo once against the live registry, mounts nothing.

It binds over the base the caller hands it.

``served_bases`` lists the bases the live serving generation serves.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.tools.base import Tool

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.tools.binding.branch import (
    added_branch_names,
    branch_names,
    refuse_ambiguous_branches,
    renamed_branches,
)
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding.surface import remove_surface_tool

from .._coroutine_running import run_within
from .._fakes.combo_check_app import booted_check_app, factory_calls
from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def _calls() -> list[str]:
    return factory_calls()


async def _surface() -> tuple[set[str], dict[str, str], list[list[Any]]]:
    tools = set(await app.tools.get_tools())
    links = dict(app._tool_registry._extend_tools)
    combos = list(app._tool_registry.tool_extensions_iterator("echo"))
    return tools, links, combos


async def _echo() -> Tool:
    return await app.tools.get_tool("echo")


def _refusal(tool: str, combo: list[Any], base: Tool | None) -> ExtensionComboRefusedError:
    with pytest.raises(ExtensionComboRefusedError) as caught:
        app.extensions.check_combo(tool, combo, base=base)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    return caught.value


_LABELLED_REQUIRED = (
    "extension 'labelled' config: value does not match schema at $: "
    "breaks the schema's 'required' rule: 'label' (the value is not shown)"
)


def test_a_factory_refusal_names_the_extension():
    async def body() -> None:
        before = await _surface()
        exc = _refusal("echo", [{"name": "refusing", "config": {"label": "x"}}], await _echo())
        assert str(exc) == "extension 'refusing' on tool 'echo' cannot bind: bad label"
        assert await _surface() == before

    run_within(booted_check_app(), body)


def test_the_refusing_element_of_a_stack_is_named():
    async def body() -> None:
        exc = _refusal(
            "echo",
            [{"name": "labelled", "config": {"label": "ok"}}, {"name": "refusing", "config": {"label": "x"}}],
            await _echo(),
        )
        assert str(exc) == "extension 'refusing' on tool 'echo' cannot bind: bad label"

    run_within(booted_check_app(), body)


def test_an_empty_factory_message_reads_as_its_type_name():
    async def body() -> None:
        exc = _refusal("echo", [{"name": "refusing", "config": {"label": "blank"}}], await _echo())
        assert str(exc) == "extension 'refusing' on tool 'echo' cannot bind: ValueError"

    run_within(booted_check_app(), body)


def test_locality_order_is_refused_in_the_binds_words():
    async def body() -> None:
        before = await _surface()
        exc = _refusal("echo", ["relocx", "localw"], await _echo())
        assert str(exc).startswith(
            "extension 'localw' on tool 'echo' cannot bind: tool 'echo': extension 'localw' requires body locality"
        )
        app.extensions.check_combo("echo", ["sameret"], base=await _echo())
        assert await _surface() == before

    run_within(booted_check_app(), body)


def test_a_passing_combo_runs_each_factory_once_and_mounts_nothing():
    async def body() -> None:
        before = await _surface()
        base = await _echo()
        _calls().clear()
        app.extensions.check_combo("echo", [{"name": "labelled", "config": {"label": "ok"}}, "localw"], base=base)
        assert _calls() == ["labelled", "localw"]
        assert await _surface() == before

    run_within(booted_check_app(), body)


def test_settings_are_checked_without_a_bound_base_and_beside_an_unregistered_extension():
    async def body() -> None:
        echo = await _echo()
        _calls().clear()
        exc = _refusal("fresh", [{"name": "labelled", "config": {}}], None)
        assert str(exc) == f"extension 'labelled' on tool 'fresh' cannot bind: {_LABELLED_REQUIRED}"
        exc = _refusal("echo", [{"name": "labelled", "config": {}}, "not_loaded"], echo)
        assert str(exc) == f"extension 'labelled' on tool 'echo' cannot bind: {_LABELLED_REQUIRED}"
        app.extensions.check_combo("fresh", [{"name": "refusing", "config": {"label": "x"}}], base=None)
        app.extensions.check_combo("echo", [{"name": "refusing", "config": {"label": "x"}}, "not_loaded"], base=echo)
        assert _calls() == []

    run_within(booted_check_app(), body)


def test_cardinality_is_refused_without_a_bound_base():
    async def body() -> None:
        _calls().clear()
        exc = _refusal("fresh", ["relocx", "relocy"], None)
        assert str(exc).startswith("extensions on tool 'fresh' cannot bind: Only one ")
        assert _calls() == []

    run_within(booted_check_app(), body)


def test_a_given_base_is_used_in_place_of_the_served_tool():
    async def body() -> None:
        served = await app.tools.get_tool("echo")
        _calls().clear()
        with pytest.raises(ExtensionComboRefusedError) as caught:
            app.extensions.check_combo("p", [{"name": "refusing", "config": {"label": "x"}}], base=served)
        assert str(caught.value) == "extension 'refusing' on tool 'p' cannot bind: bad label"
        assert _calls() == ["refusing"]

    run_within(booted_check_app(), body)


def test_the_callers_base_is_the_only_base():
    async def body() -> None:
        _calls().clear()
        app.extensions.check_combo("echo", [{"name": "labelled", "config": {"label": "ok"}}], base=None)
        assert _calls() == []

    run_within(booted_check_app(), body)


def test_served_bases_maps_every_served_name_to_the_tool_get_tool_returns():
    async def body() -> None:
        bases = await app.extensions.served_bases()
        assert bases["echo"] is await app.tools.get_tool("echo")
        assert set(bases) == set(await app.tools.get_tools())
        remove_surface_tool(app._fast_mcp, "echo")
        assert "echo" not in await app.extensions.served_bases()

    run_within(booted_check_app(), body)


def _set(name: str, **config: Any) -> dict[str, Any]:
    return {"name": name, "config": config}


def test_every_layer_of_every_combo_is_a_named_branch():
    combos = [[], ["a", _set("b", n=1)], ["b"]]

    assert branch_names("t", combos) == {"t_a", "t_a_b", "t_b"}
    assert branch_names("t", []) == frozenset()


def test_the_added_branches_are_those_the_replaced_combos_do_not_compose():
    assert added_branch_names("t", [["a"], ["a", "b"]], [["a"]]) == {"t_a_b"}
    assert added_branch_names("t", [["a"]], [["a"], ["b"]]) == frozenset()
    assert added_branch_names("t", [], [["a"]]) == frozenset()


def test_every_branch_pairs_with_its_name_under_the_new_tool():
    combos = [[], ["a", _set("b", n=1)], ["b"], ["a"]]

    assert renamed_branches("t", "u", combos) == [("t_a", "u_a"), ("t_a_b", "u_a_b"), ("t_b", "u_b")]
    assert renamed_branches("t", "u", []) == []


@pytest.mark.parametrize(
    "combos",
    [
        [[_set("a", n=1)], [_set("a", n=1), "b"]],
        [["a"], [_set("a"), "b"]],
        [[_set("a", n=1)], ["b", _set("a", n=2)]],
    ],
    ids=["a-shared-layer", "a-bare-name-and-empty-settings", "different-names"],
)
def test_combos_that_share_a_layer_or_nothing_pass(combos: list[list[Any]]):
    refuse_ambiguous_branches("t", combos)


@pytest.mark.parametrize(
    ("combos", "branch"),
    [
        ([[_set("a", n=1)], [_set("a", n=2), "b"]], "t_a"),
        ([["a", _set("b", n=1)], ["a", _set("b", n=2)]], "t_a_b"),
        ([[_set("a", n=1), "b"], [_set("a", n=1)], ["a_b"]], "t_a_b"),
    ],
    ids=["the-first-layer", "a-later-layer", "different-extensions"],
)
def test_two_combos_that_make_one_name_from_different_layers_are_refused(combos: list[list[Any]], branch: str):
    with pytest.raises(TaiValidationError) as caught:
        refuse_ambiguous_branches("t", combos)

    assert str(caught.value) == (
        f"tool 't': two extension combos make its branch '{branch}' with different extensions or settings"
    )
