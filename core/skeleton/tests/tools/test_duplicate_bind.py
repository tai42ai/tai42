"""Duplicate tool binds fail loud.

The tool surface refuses a second bind of an existing tool name with the contract's
``ToolAlreadyRegisteredError`` instead of a silent last-write-win. Every legitimate
rebind removes the name first, so an in-boot duplicate is always a genuine collision.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.tools import ToolAlreadyRegisteredError

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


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
