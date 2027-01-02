"""Every preset read surface returns the stored ``!ENV`` reference verbatim, never a
resolved value.

A ``fixed_kwargs`` scalar leaf written ``!ENV ${VAR}`` is a secret reference: the
store keeps the marker, ``preset_bind`` resolves it against ``os.environ`` at bind for
the in-memory tool only. These oracles set the referenced variable in the environment
(so a leak WOULD surface a real value) and assert every read door — HTTP
``get_preset`` / ``get_version`` / ``list_versions`` and the same operations projected
as MCP tools — returns the marker string unchanged, while the record-only
``list_presets`` view carries no ``fixed_kwargs`` body at all and so cannot ride the
value out either.
"""

from __future__ import annotations

import asyncio

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.operations.presets.read import get_preset, get_version, list_presets, list_versions

from ..._fakes.projected_tools import projected_operation_tools
from .conftest import _create, _manifest

_VAR = "PRESET_READ_SECRET_VAR"
_RESOLVED = "resolved-credential-value"
_MARKER = f"!ENV ${{{_VAR}}}"


@pytest.fixture(autouse=True)
def _referenced_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The referenced variable is PRESENT, so a resolving read would surface the real
    # value — the reads under test must still return only the marker.
    monkeypatch.setenv(_VAR, _RESOLVED)


def test_http_reads_return_the_reference_verbatim(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("ref", base_tool="echo", fixed_kwargs={"text": _MARKER})

            # get one: the active body carries the marker, not the resolved value.
            detail = await get_preset(name="ref")
            assert detail["fixed_kwargs"] == {"text": _MARKER}

            # get a version + list versions: the immutable version body carries the marker.
            version = await get_version(name="ref", version="1")
            assert version["body"]["fixed_kwargs"] == {"text": _MARKER}
            versions = await list_versions(name="ref")
            assert [v["body"]["fixed_kwargs"] for v in versions] == [{"text": _MARKER}]

            # The resolved value never appears on any read surface.
            assert _RESOLVED not in repr(detail)
            assert _RESOLVED not in repr(versions)

    asyncio.run(run())


def test_list_view_carries_no_kwargs_body(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("ref", base_tool="echo", fixed_kwargs={"text": _MARKER})

            row = next(r for r in await list_presets() if r["name"] == "ref")
            # The list view is record metadata only — it never carries the baked
            # ``fixed_kwargs`` body, so neither the marker nor a resolved value rides it.
            assert "fixed_kwargs" not in row
            assert _RESOLVED not in repr(row)

    asyncio.run(run())


def test_mcp_projected_reads_return_the_reference_verbatim(versioning_pg) -> None:
    async def run() -> None:
        from tai42_contract.manifest import ApiToolsConfig

        from tai42_skeleton.operations.registry import operation_registry

        async with instance.app.app_context(_manifest()):
            await _create("ref", base_tool="echo", fixed_kwargs={"text": _MARKER})

            # The MCP surface projects each read operation as a tool wrapping the SAME
            # function the HTTP door serves; project it and dispatch it directly.
            projected = projected_operation_tools(operation_registry, ApiToolsConfig(enabled=True))

            detail = await projected["get_preset"](name="ref")
            assert detail["fixed_kwargs"] == {"text": _MARKER}

            version = await projected["get_version"](name="ref", version="1")
            assert version["body"]["fixed_kwargs"] == {"text": _MARKER}

            assert _RESOLVED not in repr(detail)
            assert _RESOLVED not in repr(version)

    asyncio.run(run())
