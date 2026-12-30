"""A refused bind fails loud and changes nothing: a duplicate name, a permission check no run would ask.

The tool surface refuses a second bind of an existing tool name with the contract's
``ToolAlreadyRegisteredError`` instead of a silent last-write-win. Every legitimate
rebind removes the name first, so an in-boot duplicate is always a genuine collision.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest
from fastmcp.tools import tool as standalone_tool
from fastmcp.tools.function_tool import FunctionTool
from pydantic import ValidationError
from tai42_contract.tools import (
    TOOL_META_PAUSES,
    TOOL_META_RUN_KIND,
    ToolAlreadyRegisteredError,
    ToolRetryPolicy,
)

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__, "door_context", "as_the_platform")

_TOOLS = "tests.app._fixtures.pause_tools"
_EXTENSIONS = "tests.app._fixtures.pause_extensions"


def test_duplicate_tool_name_bind_raises():
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            def dup(x: int) -> int:
                """First binding."""
                return x

            with pytest.raises(ToolAlreadyRegisteredError, match="tool 'dup' is already registered"):

                @app.tools.tool(force=True, name="dup")
                def dup_again(x: int) -> int:
                    """Second binding of the same tool name ``dup``."""
                    return x

    asyncio.run(run())


def _held(x: int) -> int:
    """The tool that holds the name."""
    return x


def _late(x: int) -> int:
    """A tool bound later under a held name."""
    return -x


def test_a_refused_bind_changes_nothing_the_holder_of_the_name_has():
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True, name="held")(_held)

            with pytest.raises(ToolAlreadyRegisteredError, match="tool 'held' is already registered"):
                app._tool_binding.bind_tool_func(
                    name="held", meta={TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: "model-call"}
                )(_late)

            assert not await app.tools.pauses("held")
            assert await app.tools.run_kind("held") == "tool"
            assert await app.tools.run_tool("held", {"x": 1}) == 1

    asyncio.run(run())


def test_a_refused_tool_leaves_what_the_holder_of_the_name_declared():
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True, name="held")(_held)

            with pytest.raises(ToolAlreadyRegisteredError, match="tool 'held' is already registered"):
                app.tools.tool(
                    force=True,
                    name="held",
                    retry=ToolRetryPolicy(retryable=True, max_attempts=2, idempotent=True),
                    tier="fenced",
                    extras_keys=frozenset({"late"}),
                    tool_refs=lambda kwargs: [],
                    template_refs=lambda kwargs: [],
                )(_late)

            assert app._tool_retry_registry.get("held") is None
            assert app._registration_tier_registry.get("held") is None
            assert await app._tool_binding.declared_extras("held") == frozenset()
            assert app._tool_binding.tool_refs_extractor("held") is None
            assert app._tool_binding.template_refs_extractor("held") is None

    asyncio.run(run())


def test_a_tool_whose_retry_policy_is_malformed_is_not_bound():
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            with pytest.raises(ValidationError):
                app.tools.tool(force=True, name="held", retry=cast("Any", {"no_such_field": 1}))(_held)
            assert app._tool_binding.name_holder("held") is None

    asyncio.run(run())


def test_a_preset_whose_branch_is_refused_records_no_branch():
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({"extensions_modules": [_EXTENSIONS]})):
            app.tools.tool(force=True, name="base")(_held)
            app.tools.tool(force=True, name="set_plainwrap")(_held)

            with pytest.raises(ToolAlreadyRegisteredError, match="tool 'set_plainwrap' is already registered"):
                await app.preset_manager.register("set", "base", {}, [["plainwrap"]], "a preset")

            assert "set_plainwrap" not in app.tools.branches_of("set")
            assert app.tools.base_of("set_plainwrap") == "set_plainwrap"
            assert await app.tools.run_tool("set_plainwrap", {"x": 1}) == 1

    asyncio.run(run())


def test_a_bound_name_says_who_holds_it():
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_EXTENSIONS],
            "tools": [{"title": "a pack", "module": _TOOLS, "extensions": {"echo": [["plainwrap"]]}}],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            holder = app._tool_binding.name_holder
            app.tools.tool(force=True, name="own")(_held)
            app._tool_binding.bind_tool_func(owner="a server", name="served")(_held)
            await app.preset_manager.register("set", "echo", {}, [["plainwrap"]], "a preset")

            assert holder("own") == "the platform"
            assert holder("served") == "the manifest entry a server"
            assert holder("echo") == holder("echo_plainwrap") == "the manifest entry a pack"
            assert holder("set") == holder("set_plainwrap") == "preset set"
            assert holder("unbound") is None

            await app.preset_manager.remove("set")
            assert holder("set") is None
            assert holder("set_plainwrap") is None

    asyncio.run(run())


def _marked() -> Any:
    return standalone_tool(auth=lambda context: False)(_held)


@pytest.mark.parametrize(
    ("made", "options"),
    [
        (lambda: _held, {"auth": lambda context: False}),
        (lambda: FunctionTool.from_function(_held, auth=lambda context: False), {}),
        (_marked, {}),
    ],
    ids=["an-option", "a-ready-made-tool", "a-marked-function"],
)
def test_a_tool_carrying_the_server_librarys_permission_check_is_refused(
    made: Callable[[], Any], options: dict[str, Any]
):
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            with pytest.raises(TypeError, match=r"tool '\w+' carries an 'auth' option"):
                app._tool_binding.bind_tool_func(**options)(made())
            assert "_held" not in await app.tools.get_tools()

    asyncio.run(run())


def test_an_extension_adding_the_server_librarys_permission_check_is_refused_with_its_tool():
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.tools._signature_extensions"],
            "tools": [{"title": "a pack", "module": _TOOLS, "extensions": {"echo": [["guards"]]}}],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — the boot stops before the body runs

    with pytest.raises(CorePluginBootError, match="tool 'echo_guards' carries an 'auth' option"):
        asyncio.run(run())
