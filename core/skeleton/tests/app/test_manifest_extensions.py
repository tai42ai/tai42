"""Behavior of the manifest ``extensions`` attachment map (decoupled from
``include``/``exclude`` selection).

Every case drives the REAL bind path (``app.app_context`` / a live
``ToolRegistry``): ``include``/``exclude`` stay pure selection, and the separate
``extensions`` map attaches a clip-on extension to a SELECTED tool, applied after
selection. A mapped tool that is not selected raises loudly via ``missing_tools``;
a ``"name:ext"`` colon is part of a literal tool name (not an extension
delimiter), so such a name never binds.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.manifest import MCPConfig, TaiMCPConfig

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.tools.registry import ToolRegistry

from .._fakes.mcp_surface import clean_server, remove_every_surface_tool

_EXTENDED_TOOLS = "tests.app._fixtures.extended_tools"
_EXT_MOD = "tests.app._fixtures.ext_mod"  # registers the WRAPPER ``loud``
_EXT_KINDS = "tests.app._fixtures.ext_kinds"  # marka/markb wrappers, backendx/backendy

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def _tools_manifest(
    *, include: list[str], extensions: dict[str, list[list[Any]]], ext_module: str = _EXT_MOD
) -> Manifest:
    return Manifest.model_validate(
        {
            "extensions_modules": [ext_module],
            "tools": [
                {"title": "fxt", "module": _EXTENDED_TOOLS, "include": include, "extensions": extensions},
            ],
        }
    )


async def _bound_tool_names(m: Manifest) -> set[str]:
    """The tool names the shared app binds on ``m``, every surface tool removed first."""
    # A test enters app_context twice on the shared singleton server; a second bind
    # would collide under on_duplicate="error".
    await remove_every_surface_tool()
    async with app.app_context(m):
        return set(await app.tools.get_tools())


# -- round-trip ---------------------------------------------------------------


def test_extensions_map_binds_branch_and_survives_dump_reload():
    manifest = _tools_manifest(include=["shout"], extensions={"shout": [["loud"]]})

    # The derived attachment map is available on the loaded model.
    assert manifest.tool_extensions == {"shout": [["loud"]]}

    tools = asyncio.run(_bound_tool_names(manifest))
    assert {"shout", "shout_loud"} <= tools

    # Dump -> reload: the ``extensions`` config field round-trips and the derived
    # map rebuilds, so the branch still binds.
    reloaded = Manifest.model_validate(manifest.model_dump())
    assert reloaded.tools[0].extensions == {"shout": [["loud"]]}
    assert reloaded.tool_extensions == {"shout": [["loud"]]}
    assert {"shout", "shout_loud"} <= asyncio.run(_bound_tool_names(reloaded))


# -- dynamic stays dynamic ----------------------------------------------------


def test_empty_include_with_extensions_stays_dynamic():
    # ``include: []`` is dynamic selection (every module tool binds). The mapped
    # ``shout`` gets its ``loud`` branch; the sibling ``ping`` (no map entry)
    # binds BARE — attaching an extension never froze selection to an allowlist.
    manifest = _tools_manifest(include=[], extensions={"shout": [["loud"]]})

    tools = asyncio.run(_bound_tool_names(manifest))
    assert {"shout", "shout_loud", "ping"} <= tools
    # No branch grew on the unmapped sibling.
    assert "ping_loud" not in tools

    # Siblings survive a dump->reload (no allowlist flip).
    reloaded = Manifest.model_validate(manifest.model_dump())
    reloaded_tools = asyncio.run(_bound_tool_names(reloaded))
    assert {"shout", "shout_loud", "ping"} <= reloaded_tools


# -- surgical MCP reload (replace_mcp) ----------------------------------------


def test_replace_mcp_rebuilds_tool_extensions():
    # The surgical MCP reload swaps the MCP rows and rebuilds the attachment map,
    # so a hot-added MCP row's ``extensions`` entry takes effect on reload.
    manifest = Manifest.model_validate(
        {"mcp": [TaiMCPConfig(title="old", include=[], config=MCPConfig(url="http://x/mcp")).model_dump()]}
    )
    assert manifest.tool_extensions == {}

    hot_added = [
        TaiMCPConfig(
            title="probed",
            include=[],
            extensions={"probed__ping": [["loud"]]},
            config=MCPConfig(type="http", url="http://x/mcp"),
        )
    ]
    manifest.replace_mcp(hot_added)

    # The rebuilt map picks up the hot-added entry, and a registry built from the
    # post-reload manifest carries the combo the MCP tool will bind through.
    assert manifest.tool_extensions == {"probed__ping": [["loud"]]}
    reg = ToolRegistry(manifest.tools_list, manifest.tool_extensions)
    assert list(reg.tool_extensions_iterator("probed__ping")) == [["loud"]]


def test_mcp_tool_binds_with_extension_branch(monkeypatch):
    # An MCP config carrying an ``extensions`` entry for its (normalized) tool
    # name binds the branch through the real probe -> bind path.
    from unittest.mock import AsyncMock

    cfg = TaiMCPConfig(
        title="probed",
        include=[],
        extensions={"probed__ping": [["loud"]]},
        config=MCPConfig(type="http", url="http://x/mcp"),
    )
    fake_tool = type(
        "_FakeMcpTool",
        (),
        {
            "name": "ping",
            "description": "ping",
            "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {},
            "title": None,
            "annotations": None,
            "icons": None,
        },
    )()
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=[fake_tool]))
    manifest = Manifest.model_validate({"extensions_modules": [_EXT_MOD], "mcp": [cfg.model_dump()]})

    async def run() -> set[str]:
        async with app.app_context(manifest):
            return set(await app.tools.get_tools())

    tools = asyncio.run(run())
    assert {"probed__ping", "probed__ping_loud"} <= tools


# -- an MCP server that is down at the start ----------------------------------


@pytest.mark.parametrize("include", [[], ["probed__ping"]], ids=["no-include", "tool-listed"])
def test_an_extended_tool_of_a_down_mcp_server_binds_when_the_server_returns(monkeypatch, include: list[str]):
    from unittest.mock import AsyncMock

    from mcp.types import Tool

    on_a_closed_port = TaiMCPConfig(
        title="probed",
        include=include,
        extensions={"probed__ping": [["loud"]]},
        config=MCPConfig(type="http", url="http://127.0.0.1:9/mcp"),
    )
    manifest = Manifest.model_validate({"extensions_modules": [_EXT_MOD], "mcp": [on_a_closed_port.model_dump()]})

    async def run() -> tuple[list[str], set[str], dict]:
        async with app.app_context(manifest):
            failed = [row["title"] for row in app._list_failed_mcps()]
            listing = [Tool(name="ping", inputSchema={"type": "object", "properties": {}})]
            monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=listing))
            reloaded = await app._reload_mcp("probed")
            return failed, set(await app.tools.get_tools()), reloaded

    failed, tools, reloaded = asyncio.run(run())
    assert failed == ["probed"]
    assert reloaded["status"] == "ok"
    assert {"probed__ping", "probed__ping_loud"} <= tools


# -- multiple combos ----------------------------------------------------------


def test_multiple_combos_bind_independent_and_stacked_branches():
    # ``{shout: [[marka], [marka, markb]]}`` -> one single-ext branch and one
    # stacked branch (mirrors ``report: [[chain], [chain, batch]]``).
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXT_KINDS],
            "tools": [
                {
                    "title": "fxt",
                    "module": _EXTENDED_TOOLS,
                    "include": ["shout"],
                    "extensions": {"shout": [["marka"], ["marka", "markb"]]},
                }
            ],
        }
    )

    async def run() -> set[str]:
        async with app.app_context(manifest):
            return set(await app.tools.get_tools())

    tools = asyncio.run(run())
    assert {"shout", "shout_marka", "shout_marka_markb"} <= tools


# -- one-per-kind -------------------------------------------------------------


def test_two_combos_making_one_branch_of_different_settings_are_refused_at_the_bind():
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXT_KINDS],
            "tools": [
                {
                    "title": "fxt",
                    "module": _EXTENDED_TOOLS,
                    "include": ["shout"],
                    "extensions": {
                        "shout": [
                            [{"name": "marka", "config": {"n": 1}}],
                            [{"name": "marka", "config": {"n": 2}}, "markb"],
                        ]
                    },
                }
            ],
        }
    )

    with pytest.raises(CorePluginBootError, match="tool 'shout': two extension combos make its branch 'shout_marka'"):
        asyncio.run(_bound_tool_names(manifest))


def test_a_layer_two_combos_share_is_one_branch():
    combos = [[{"name": "marka", "config": {"n": 1}}], [{"name": "marka", "config": {"n": 1}}, "markb"]]
    manifest = _tools_manifest(include=["shout"], extensions={"shout": combos}, ext_module=_EXT_KINDS)

    assert {"shout_marka", "shout_marka_markb"} <= asyncio.run(_bound_tool_names(manifest))


def test_two_backends_in_one_combo_rejected():
    # A single combo with two BACKEND extensions violates one-per-kind and raises
    # via ``ExtensionRegistry.validate`` at bind (independent combos would not).
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXT_KINDS],
            "tools": [
                {
                    "title": "fxt",
                    "module": _EXTENDED_TOOLS,
                    "include": ["shout"],
                    "extensions": {"shout": [["backendx", "backendy"]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(CorePluginBootError, match="Only one 'backend' extension is allowed"):
        asyncio.run(run())


# -- bind order: body locality vs execution relocation ------------------------


def test_locality_wrapper_outside_relocating_backend_rejected():
    # Extensions apply left-to-right, so the later element wraps (sits OUTSIDE)
    # the earlier ones. ``localwrap`` requires body locality; stacked AFTER the
    # relocating ``backendx`` it would wrap the worker-submitting stub in this
    # process and silently never apply — the bind must reject the combo loudly,
    # naming the tool, both extensions, and the required order.
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXT_KINDS],
            "tools": [
                {
                    "title": "fxt",
                    "module": _EXTENDED_TOOLS,
                    "include": ["shout"],
                    "extensions": {"shout": [["backendx", "localwrap"]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(CorePluginBootError) as excinfo:
        asyncio.run(run())
    message = str(excinfo.value)
    assert "tool 'shout'" in message
    assert "'localwrap'" in message
    assert "'backendx'" in message
    assert "INSIDE" in message


def test_locality_wrapper_inside_relocating_backend_binds():
    # The correct order — the locality-requiring wrapper BEFORE (inside) the
    # relocating backend — binds cleanly: the wrapper travels with the body.
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXT_KINDS],
            "tools": [
                {
                    "title": "fxt",
                    "module": _EXTENDED_TOOLS,
                    "include": ["shout"],
                    "extensions": {"shout": [["localwrap", "backendx"]]},
                }
            ],
        }
    )

    async def run() -> set[str]:
        async with app.app_context(manifest):
            return set(await app.tools.get_tools())

    tools = asyncio.run(run())
    assert {"shout", "shout_localwrap", "shout_localwrap_backendx"} <= tools


# -- extensions not selected --------------------------------------------------


def test_extension_on_unselected_tool_raises_missing():
    # ``include: [shout]`` selects only ``shout``; mapping an extension onto the
    # unselected ``ping`` never selects it, so ``ping`` stays unbound and the
    # ``missing_tools`` validation raises.
    manifest = _tools_manifest(include=["shout"], extensions={"ping": [["loud"]]})

    async def run() -> None:
        async with app.app_context(manifest):
            pass

    with pytest.raises(TaiValidationError, match="ping"):
        asyncio.run(run())


# -- suffix is dead -----------------------------------------------------------


def test_colon_suffix_include_is_a_literal_missing_tool():
    # ``include: ["shout:loud"]`` does not attach an extension — the colon is
    # part of a LITERAL tool name that never binds, so ``missing_tools`` raises
    # and no ``shout_loud`` branch appears.
    manifest = _tools_manifest(include=["shout:loud"], extensions={})
    assert manifest.tool_extensions == {}

    async def run() -> None:
        async with app.app_context(manifest):
            pass

    with pytest.raises(TaiValidationError, match="shout:loud"):
        asyncio.run(run())


# -- structured runtime attach (preset-engine path) ---------------------------


def test_register_tool_info_binds_runtime_branch():
    # The preset-engine path: attach an extension to a NOT-YET-bound tool through
    # the structured facade, then bind it — ``bind_tool_func`` reads the combo and
    # grows the branch, exactly as a reload would.
    manifest = _tools_manifest(include=["shout"], extensions={})

    async def run() -> set[str]:
        async with app.app_context(manifest):
            app.tools.register_tool_info("foo", [["loud"]])

            @app.tools.tool(force=True)
            def foo(text: str) -> str:
                """A runtime-attached tool."""
                return text

            return set(await app.tools.get_tools())

    tools = asyncio.run(run())
    assert {"foo", "foo_loud"} <= tools


def test_register_tool_two_independent_combos_not_stacked():
    # ``combos=[[e1], [e2]]`` -> TWO independent single-ext combos, never one
    # stacked ``[e1, e2]``.
    reg = ToolRegistry(set(), {})
    reg.register_tool("foo", [["e1"], ["e2"]])
    combos = list(reg.tool_extensions_iterator("foo"))
    assert combos == [[], ["e1"], ["e2"]]
    assert ["e1", "e2"] not in combos


def test_reregister_after_unregister_first_accrues_no_duplicate_combos():
    # Idempotency of the reload sequence: unregister-first THEN re-register with
    # the same combos leaves exactly one copy — no duplicate accrual.
    reg = ToolRegistry(set(), {})
    reg.register_tool("foo", [["loud"]])
    assert list(reg.tool_extensions_iterator("foo")) == [[], ["loud"]]

    reg.unregister_tool_base("foo")
    reg.register_tool("foo", [["loud"]])
    assert list(reg.tool_extensions_iterator("foo")) == [[], ["loud"]]
