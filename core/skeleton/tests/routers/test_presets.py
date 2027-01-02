"""The presets router — list/create/get/versions/rollback/delete over the REAL
engine + store.

Every case drives the route handlers directly (the router-test pattern) inside a
live ``app.app_context`` with the true ``PostgresVersionedStore`` +
``PresetStoreView`` over the stateful fake Postgres (the ``versioning_pg`` fixture) and the
real ``PresetManager`` — so create/edit atomicity, the emit matrix, and
the base-plus-branch teardown are exercised end-to-end, not mocked. ``emit`` swaps
the concrete server's ``emit_list_changed`` for a recorder so each mutation's
notification count is asserted exactly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNameConflictError, PresetNotFoundError
from tai42_contract.tools import ReferenceHolder
from tai42_kit.compute import ComputePool
from tai42_kit.settings import EnvReader, reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.data import jq_util

import tai42_skeleton.db.pool as pool_module
from tai42_skeleton.app import instance
from tai42_skeleton.app.build import _apply_preset_tool_reload
from tai42_skeleton.app.bus.models import (
    FleetResult,
    OpOutcome,
    WorkerIdentity,
    WorkerKind,
    WorkerResult,
    WorkerRow,
    WorkerState,
)
from tai42_skeleton.app.bus.ops import FleetOp, fleet_op_wire
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.config.deployment_env import published_env_readers
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers import presets as router
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.binding_save_seam import admit_every_state, patch_binding_save, patch_saved_binding
from .._fakes.client_ctx import client_ctx_raising
from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.preset_ownership import DEPLOYMENT_PRESET, DEPLOYMENT_PRESET_FIELDS, store_preset_body
from .._http_requests import json_request, raw_json_request
from .._http_responses import response_data, response_error, response_json
from .._writer_exit_edge import stand_in_edge
from ..versioning.conftest import serve_backup_over
from ._boot_seed_documents import non_boot_documents

pytestmark = [
    pytest.mark.usefixtures("door_context"),
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo", "plan_tool"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


# -- create body helpers -----------------------------------------------------


def _create_body(name: str, base_tool: str = "weather", **over: Any) -> dict[str, Any]:
    # ``description`` is required non-empty on every create, so the helper seeds a
    # default one; a test that exercises the description gate overrides it.
    body: dict[str, Any] = {"name": name, "base_tool": base_tool, "description": "d"}
    body.update(over)
    return body


async def _create_versioned(name: str, base_tool: str = "weather", **over: Any) -> None:
    resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body(name, base_tool, **over)))
    assert resp.status_code == 200, response_error(resp)


# -- list --------------------------------------------------------------------


def test_list_returns_store_backed_rows(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})

            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            assert [r["name"] for r in rows] == ["ver"]
            assert rows[0]["active_version"] == 1
            assert rows[0]["conflicted"] is False
            # No row carries an ``ephemeral`` key.
            assert "ephemeral" not in rows[0]

    asyncio.run(run())


def test_list_surfaces_conflicted_badge(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A stored preset whose NAME is a live base tool: seed through the
            # GENERIC store (the view's create-guard would block it), then rehydrate
            # so it lands in the quarantine set.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()

            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            row = next(r for r in rows if r["name"] == "weather")
            assert row["conflicted"] is True

    asyncio.run(run())


# -- create: happy paths + emit ----------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_create_persists_registers_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_create_body("wv", fixed_kwargs={"units": "imperial"}, description="d"),
                )
            )
            data = response_data(resp)
            assert data["active_version"] == 1
            # The record carries no ``ephemeral`` / ``persisted`` keys.
            assert "ephemeral" not in data
            assert "persisted" not in data
            # Live + runnable, the baked value served as a fixed constant.
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "imperial"}
            # Persisted, and exactly one notification.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["wv"]
            assert emit == ["tool"]

    asyncio.run(run())


def test_create_typed_schema_hides_baked_key(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "imperial"})
            tool = await instance.app.tools.get_tool("wv")
            props = tool.parameters.get("properties", {})
            assert "units" not in props  # baked key hidden
            assert props["city"]["type"] == "string"  # remaining arg keeps its typed schema

    asyncio.run(run())


# -- create: atomicity + guards ----------------------------------------------


def test_create_collision_guard_before_write_409_no_row_no_emit(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("weather", base_tool="echo"))
            )
            assert resp.status_code == 409
            assert non_boot_documents(versioning_pg) == []  # guard ran BEFORE the store write
            assert emit == []

    asyncio.run(run())


def test_create_bad_extension_rejected_before_write_no_emit(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # An unknown extension fails the pre-write registry validation, so the
            # create is a 400 that never writes a store row (validate-then-commit).
            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_create_body("bad", base_tool="echo", extensions=[["ghost_ext"]]),
                )
            )
            assert resp.status_code == 400
            assert "ghost_ext" in response_error(resp)
            assert non_boot_documents(versioning_pg) == []  # nothing committed
            assert "bad" not in await instance.app.tools.get_tools()
            assert emit == []

    asyncio.run(run())


def test_create_bad_fixed_kwargs_rejected_before_write(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A ``fixed_kwargs`` key that is not an argument of the base tool fails
            # the dry-run bake — a 400 with nothing committed.
            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_create_body("bad", base_tool="echo", fixed_kwargs={"nope": 1}),
                )
            )
            assert resp.status_code == 400
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


def test_create_residual_register_fail_preserves_soft_deleted_ghost(versioning_pg, emit, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A soft-deleted ghost of the same name already exists.
            await _create_versioned("g", base_tool="echo", fixed_kwargs={})
            await instance.app.presets.store.soft_delete("g")
            await instance.app.preset_manager.remove("g")
            ghost_docs = [dict(d) for d in non_boot_documents(versioning_pg)]  # the is_active=False row
            ghost_versions = [dict(v) for v in versioning_pg.versions]  # its audit history
            assert ghost_docs
            assert all(not d["is_active"] for d in ghost_docs)

            # Force a RESIDUAL (post-validation) register failure — the environment
            # changing after the pre-write checks passed — so the store write
            # commits and must be rolled back via the scoped HARD delete.
            async def _boom(*args, **kwargs):
                raise TaiValidationError("residual register failure")

            monkeypatch.setattr(instance.app.preset_manager, "register", _boom)

            with pytest.raises(TaiValidationError):
                await router.create_preset(
                    json_request("POST", "/api/presets", body=_create_body("g", base_tool="echo"))
                )

            # The scoped hard delete wiped ONLY the failed create's active row + its
            # versions; the audit ghost AND its version history remain intact.
            assert [dict(d) for d in non_boot_documents(versioning_pg)] == ghost_docs
            assert [dict(v) for v in versioning_pg.versions] == ghost_versions

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_create_over_existing_preset_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("dup", fixed_kwargs={"units": "e"})
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body("dup")))
            assert resp.status_code == 409
            # The live tool is untouched and no second store row was written.
            assert await instance.app.tools.run_tool("dup", {"city": "x"}) == {"city": "x", "units": "e"}
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["dup"]

    asyncio.run(run())


def test_create_quarantined_name_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await instance.app.presets.store.create_preset(
                _spec("orphan", base_tool="gone_tool"), extensions=[], ownership=DEPLOYMENT_PRESET
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("orphan")
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body("orphan")))
            assert resp.status_code == 409
            assert response_error(resp) == "orphan is taken by preset orphan"

    asyncio.run(run())


def test_create_preset_typed_base_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("basep", fixed_kwargs={"units": "v"})
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("chained", base_tool="basep"))
            )
            assert resp.status_code == 400

    asyncio.run(run())


def test_create_over_a_preset_branch_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``src`` binds a ``src_exta`` branch tool. That branch is a live tool, but it is
            # derived from a preset, so it is no more a legal base than ``src`` itself.
            await _create_versioned("src", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            assert "src_exta" in await instance.app.tools.get_tools()
            emit.clear()
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("onbranch", base_tool="src_exta"))
            )
            assert resp.status_code == 400
            assert response_error(resp) == "base tool 'src_exta' is derived from preset 'src'"
            assert not instance.app.preset_manager.is_registered("onbranch")
            assert all(d["name"] != "onbranch" for d in non_boot_documents(versioning_pg))
            assert emit == []

    asyncio.run(run())


def test_create_over_a_non_preset_branch_is_accepted(versioning_pg, emit):
    manifest = Manifest.model_validate(
        {**_MANIFEST, "tools": [{**_MANIFEST["tools"][0], "extensions": {"weather": [["exta"]]}}]}
    )

    async def run():
        async with instance.app.app_context(manifest):
            # ``weather_exta`` is a branch of a plain tool, not of a preset: a legal base.
            assert instance.app.tools.base_of("weather_exta") == "weather"
            await _create_versioned("onplainbranch", base_tool="weather_exta", fixed_kwargs={"units": "v"})
            assert instance.app.preset_manager.is_registered("onplainbranch")

    asyncio.run(run())


def test_create_unknown_base_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("x", base_tool="nope"))
            )
            assert resp.status_code == 400

    asyncio.run(run())


_EMPTY_COMBO_400 = (
    "invalid preset body: extensions.0: Value error, an extension combo must not be empty; "
    "a combo names at least one extension"
)


@pytest.mark.parametrize("sent", [{}, {"extensions": []}], ids=["left-out", "empty"])
def test_create_and_validate_with_no_extensions(versioning_pg, emit, sent):
    async def run():
        async with instance.app.app_context(_manifest()):
            body = _create_body("x", base_tool="echo", **sent)
            assert response_data(await _validate(body)) == {"valid": True, "error": None}
            resp = await router.create_preset(json_request("POST", "/api/presets", body=body))
            assert resp.status_code == 200, response_error(resp)
            view = response_data(await router.get_preset(json_request("GET", "/api/presets/x", name="x")))
            assert view["extensions"] == []

    asyncio.run(run())


def test_create_malformed_extensions_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("x", base_tool="echo", extensions=[[]]))
            )
            assert resp.status_code == 400
            assert response_error(resp) == _EMPTY_COMBO_400
            assert "input_value=" not in response_error(resp)
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("x", base_tool="echo", extensions="nope"))
            )
            assert resp.status_code == 400
            assert response_error(resp) == "invalid preset body: extensions: Input should be a valid list"

    asyncio.run(run())


def test_save_version_empty_combo_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body("x")))
            assert resp.status_code == 200, response_error(resp)
            resp = await router.save_version(
                json_request("POST", "/api/presets/x/versions", name="x", body={"extensions": [[]]})
            )
            assert resp.status_code == 400
            assert response_error(resp) == _EMPTY_COMBO_400
            assert "input_value=" not in response_error(resp)

    asyncio.run(run())


# -- get / versions ----------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_create_over_stale_requested_unbound_name_seeds_extensions(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # Model a manifest tool that is REQUESTED but never bound (its MCP server
            # was down at bind time): present in the registry's requested set + its
            # _tools entry, absent from the live tool set — so it slips past the
            # bound-only name-collision guard. Creating a preset on that name must
            # clear the stale requested entry first (the register unregister-first
            # step), so the preset's extension combos still seed and the branch
            # binds — never a silent drop.
            instance.app._tool_registry.register_tool("phantom")
            assert "phantom" not in await instance.app.tools.get_tools()

            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_create_body("phantom", base_tool="echo", extensions=[["exta"]]),
                )
            )
            assert resp.status_code == 200, response_error(resp)
            tools = set(await instance.app.tools.get_tools())
            assert {"phantom", "phantom_exta"} <= tools
            assert await instance.app.tools.run_tool("phantom_exta", {"text": "hi"}) == "hi|a"

    asyncio.run(run())


def test_get_preset_and_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            data = response_data(await router.get_preset(json_request("GET", "/api/presets/wv", name="wv")))
            assert data["fixed_kwargs"] == {"units": "v"}
            assert data["extensions"] == []
            # An absent name is a 404.
            assert (await router.get_preset(json_request("GET", "/api/presets/nope", name="nope"))).status_code == 404

    asyncio.run(run())


def test_versions_list_and_get(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            rows = response_data(await router.list_versions(json_request("GET", "/api/presets/wv/versions", name="wv")))
            assert [r["version"] for r in rows] == [1, 2]
            assert [r["is_current"] for r in rows] == [False, True]
            one = response_data(
                await router.get_version(json_request("GET", "/api/presets/wv/versions/1", name="wv", version="1"))
            )
            assert one["body"]["fixed_kwargs"] == {"units": "v1"}
            missing = await router.get_version(
                json_request("GET", "/api/presets/wv/versions/9", name="wv", version="9")
            )
            assert missing.status_code == 404

    asyncio.run(run())


# -- save-version + rollback -------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_reloads_and_serves_new_kwargs(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            assert response_data(resp)["version"] == 2
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v2"}

    asyncio.run(run())


def test_save_version_empty_body_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            resp = await router.save_version(json_request("POST", "/api/presets/wv/versions", name="wv", body={}))
            assert resp.status_code == 400

    asyncio.run(run())


def test_save_version_absent_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.save_version(
                json_request("POST", "/api/presets/nope/versions", name="nope", body={"fixed_kwargs": {"units": "x"}})
            )
            assert resp.status_code == 404

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_rollback_serves_old_kwargs(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            await instance.app.preset_manager.reload("wv")
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert response_data(resp)["active_version"] == 1
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v1"}

    asyncio.run(run())


def test_rollback_missing_version_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 9})
            )
            assert resp.status_code == 404

    asyncio.run(run())


# -- edit-path re-register atomicity -----------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_bad_extension_rejected_before_write(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]])
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            emit.clear()

            # A new version referencing an unknown ext is rejected BEFORE any store
            # write: a 400, the store version is unchanged, the branch survives, and
            # NO emit (validate-then-commit, no bricking quarantine).
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"extensions": [["ghost_ext"]]})
            )
            assert resp.status_code == 400
            assert "ghost_ext" in response_error(resp)
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/wv/versions", name="wv"))
            )
            assert [v["version"] for v in versions] == [1]  # nothing committed
            assert await instance.app.tools.run_tool("wv", {"text": "hi"}) == "hi"
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            assert emit == []

    asyncio.run(run())


def test_save_version_bad_fixed_kwargs_rejected_before_write(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            emit.clear()
            # A ``fixed_kwargs`` key that is not an argument of the base tool fails
            # the dry-run bake — a 400, store version unchanged, no emit.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"nope": 1}})
            )
            assert resp.status_code == 400
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/wv/versions", name="wv"))
            )
            assert [v["version"] for v in versions] == [1]
            assert emit == []

    asyncio.run(run())


def test_save_version_residual_reload_failure_repoints_active_and_emits(versioning_pg, emit, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            emit.clear()

            # Force a RESIDUAL reload failure (the environment changed after the
            # pre-write validation passed): the appended row stays as inert history,
            # but the active version is re-pointed to the prior one so the store and
            # live never diverge, and the clients are told once.
            async def _boom(_name):
                raise TaiValidationError("residual reload failure")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _boom)

            with pytest.raises(TaiValidationError):
                await router.save_version(
                    json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "v2"})
                )
            # active_version re-pointed back to 1 (the appended v2 stays as history).
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 1
            assert emit == ["tool"]

    asyncio.run(run())


# -- delete ------------------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_delete_unregisters_base_and_branches_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"], ["extb"]])
            assert {"wv", "wv_exta", "wv_extb"} <= set(await instance.app.tools.get_tools())
            emit.clear()

            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))
            assert resp.status_code == 200
            tools = set(await instance.app.tools.get_tools())
            assert not ({"wv", "wv_exta", "wv_extb"} & tools)
            for name in ("wv", "wv_exta", "wv_extb"):
                with pytest.raises(UnknownToolError):
                    await instance.app.tools.run_tool(name, {"text": "hi"})
            assert emit == ["tool"]

    asyncio.run(run())


def test_delete_whose_cascade_fails_answers_the_cascade_failure_as_a_500(versioning_pg, emit):
    async def _cleanup_boom(_name: str) -> None:
        raise RuntimeError("cleanup store unreadable")

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            instance.app.tools.register_delete_cascade(_cleanup_boom)

            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))

            assert resp.status_code == 500
            assert response_json(resp) == {
                "error": "preset 'wv' cannot be deleted — a delete cascade failed for 'wv': cleanup store unreadable"
            }
            assert instance.app.preset_manager.is_registered("wv")

    asyncio.run(run())


def test_delete_absent_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/nope", name="nope"))
            assert resp.status_code == 404

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_delete_conflicted_store_side_only_no_emit(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            emit.clear()

            resp = await router.delete_preset(json_request("DELETE", "/api/presets/weather", name="weather"))
            assert resp.status_code == 200
            # The stored doc is gone, the quarantine entry dropped, and the FOREIGN
            # base tool that owns the name stays runnable — no teardown, no emit.
            assert non_boot_documents(versioning_pg) == []
            assert not instance.app.preset_manager.is_quarantined("weather")
            assert await instance.app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}
            assert emit == []

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_conflicted_write_locked_then_clean_delete_recreate(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await instance.app.presets.store.create_preset(
                _spec("orphan", base_tool="gone_tool"), extensions=[], ownership=DEPLOYMENT_PRESET
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("orphan")
            emit.clear()

            # Write-locked while conflicted.
            assert (
                await router.save_version(
                    json_request("POST", "/api/presets/orphan/versions", name="orphan", body={"fixed_kwargs": {}})
                )
            ).status_code == 409
            assert (
                await router.rollback_preset(
                    json_request("POST", "/api/presets/orphan/rollback", name="orphan", body={"version": 1})
                )
            ).status_code == 409
            # The 409 short-circuits before any reload — no emit either.
            assert emit == []

            # Clean delete-then-recreate: the name is free after the conflicted
            # delete (missing-base cause), so a fresh create yields a normal preset.
            assert (
                await router.delete_preset(json_request("DELETE", "/api/presets/orphan", name="orphan"))
            ).status_code == 200
            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_create_body("orphan", base_tool="weather", fixed_kwargs={"units": "v"}),
                )
            )
            assert response_data(resp)["conflicted"] is False
            assert await instance.app.tools.run_tool("orphan", {"city": "x"}) == {"city": "x", "units": "v"}

    asyncio.run(run())


# -- the emit matrix ---------------------------------------------------------


def test_emit_baked_key_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={})  # both city + units exposed
            emit.clear()
            # Baking a NEW key hides it from the exposed inputSchema — a wire change.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v"}})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_emit_baked_value_only_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            emit.clear()
            # SAME baked-key set, only the hidden VALUE changes: the listed tool reads the same,
            # and the clients are told all the same.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]
            # The persisted value DID change (proving the save committed).
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v2"}

    asyncio.run(run())


def test_emit_description_only_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"}, description="original")
            emit.clear()
            # ``description`` is the bound tool's docstring, so a description-only save
            # changes the listed tool.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "changed"})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_emit_extensions_only_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]])
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            emit.clear()
            # The BASE tool is listed as before; only the branch set changes.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"extensions": [["extb"]]})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]
            # The save's reload BINDS the new branch tool and TEARS DOWN the old one —
            # an extensions-only edit swaps the branch set.
            tools = set(await instance.app.tools.get_tools())
            assert "wv_extb" in tools
            assert "wv_exta" not in tools
            assert await instance.app.tools.run_tool("wv_extb", {"text": "hi"}) == "hi|b"
            with pytest.raises(UnknownToolError):
                await instance.app.tools.run_tool("wv_exta", {"text": "hi"})

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_omitting_extensions_carries_them_forward(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]])
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            # A save-version that OMITS `extensions` (here a description-only edit) must
            # carry the active version's extensions FORWARD (absent → None sentinel), NOT
            # clear them. The branch tool survives.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "beta"})
            )
            assert resp.status_code == 200
            assert "wv_exta" in set(await instance.app.tools.get_tools())
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            # The new active version persisted the carried-forward combos, not a cleared [].
            v2 = response_data(
                await router.get_version(json_request("GET", "/api/presets/wv/versions/2", name="wv", version="2"))
            )
            assert v2["body"]["extensions"] == [["exta"]]

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_clearing_extensions_tears_branch_and_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]])
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            emit.clear()
            # An EXPLICIT `extensions: []` CLEARS (distinct from the absent carry-forward
            # sentinel): the reader's `[]`→clear branch tears the branch tool down and the
            # new version stores no combos — the explicit-clear write path.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"extensions": []})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]
            assert "wv_exta" not in set(await instance.app.tools.get_tools())
            with pytest.raises(UnknownToolError):
                await instance.app.tools.run_tool("wv_exta", {"text": "hi"})
            v2 = response_data(
                await router.get_version(json_request("GET", "/api/presets/wv/versions/2", name="wv", version="2"))
            )
            assert v2["body"]["extensions"] == []

    asyncio.run(run())


def test_emit_rollback_baked_key_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={})  # v1: nothing baked
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v"})  # v2: units baked
            await instance.app.preset_manager.reload("wv")
            emit.clear()
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]  # baked-key set changes back → wire change

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_emit_rollback_extensions_only_change_emits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]])  # v1
            # v2 clears the extensions (base tool's wire dump held constant), tearing wv_exta down.
            await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"extensions": []})
            )
            assert "wv_exta" not in set(await instance.app.tools.get_tools())
            emit.clear()
            # Rolling back to v1 changes ONLY the extensions; the base tool is listed as before.
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200
            assert emit == ["tool"]
            assert "wv_exta" in set(await instance.app.tools.get_tools())
            assert await instance.app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"

    asyncio.run(run())


def test_emit_rehydrate_fires_no_per_preset_emit(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            await instance.app.preset_manager.remove("wv")
            emit.clear()
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_registered("wv")
            assert emit == []  # the lifecycle path emits once elsewhere, not per-preset

    asyncio.run(run())


# -- description as a version field ------------------------------------------


def test_save_version_omitting_description_carries_it_forward(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"}, description="original")
            # A save that omits ``description`` carries the active one forward onto the
            # new version body.
            await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            v2 = response_data(
                await router.get_version(json_request("GET", "/api/presets/wv/versions/2", name="wv", version="2"))
            )
            assert v2["body"]["description"] == "original"

    asyncio.run(run())


def test_save_version_explicit_description_sets_it(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"}, description="original")
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "updated"})
            )
            assert resp.status_code == 200
            # Visible on the new active record view and the new version body.
            detail = response_data(await router.get_preset(json_request("GET", "/api/presets/wv", name="wv")))
            assert detail["description"] == "updated"
            v2 = response_data(
                await router.get_version(json_request("GET", "/api/presets/wv/versions/2", name="wv", version="2"))
            )
            assert v2["body"]["description"] == "updated"

    asyncio.run(run())


def test_save_version_explicit_empty_description_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"}, description="original")
            # An explicit empty description is rejected by the body rule at the write.
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": ""})
            )
            assert resp.status_code == 400
            # Nothing committed — the store still has only v1.
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/wv/versions", name="wv"))
            )
            assert [v["version"] for v in versions] == [1]

    asyncio.run(run())


def test_rollback_restores_target_version_description(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"}, description="original")  # v1
            await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "updated"})
            )  # v2
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200
            # Rollback restores the target version's description onto the active record.
            detail = response_data(await router.get_preset(json_request("GET", "/api/presets/wv", name="wv")))
            assert detail["description"] == "original"

    asyncio.run(run())


def _spec(name: str, *, base_tool: str, fixed_kwargs: dict[str, Any] | None = None):
    from tai42_contract.presets import PresetSpec

    return PresetSpec(name=name, description="d", base_tool=base_tool, fixed_kwargs=fixed_kwargs or {})


# -- body-validation + error branches ----------------------------------------


def test_create_invalid_json_body_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(raw_json_request("POST", "/api/presets", raw=b"not json"))
            assert resp.status_code == 400
            assert response_error(resp) == "invalid JSON body"
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


def test_create_non_object_body_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=[1, 2, 3]))
            assert resp.status_code == 400
            assert response_error(resp) == "body must be a JSON object"

    asyncio.run(run())


def test_create_missing_name_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body={"base_tool": "echo"}))
            assert resp.status_code == 400
            assert "name" in response_error(resp)

    asyncio.run(run())


def test_create_bad_field_types_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            base = {"name": "x", "base_tool": "echo", "description": "d"}
            resp = await router.create_preset(json_request("POST", "/api/presets", body={**base, "description": 1}))
            assert resp.status_code == 400
            assert "description" in response_error(resp)
            resp = await router.create_preset(json_request("POST", "/api/presets", body={**base, "fixed_kwargs": 1}))
            assert resp.status_code == 400
            assert "fixed_kwargs" in response_error(resp)
            resp = await router.create_preset(json_request("POST", "/api/presets", body={**base, "extensions": "nope"}))
            assert resp.status_code == 400
            assert "extensions" in response_error(resp)
            # every rejected body was refused BEFORE any store write
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


def test_create_missing_description_400_nothing_written(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``description`` is required on create — a body that omits it is a 400 at
            # the HTTP edge, and nothing is written.
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body={"name": "x", "base_tool": "echo"})
            )
            assert resp.status_code == 400
            assert "description" in response_error(resp)
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


def test_create_blank_or_whitespace_description_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # An empty and a whitespace-only description are each refused by the body rule:
            # a 400 carrying its text that writes nothing.
            for bad in ("", "   "):
                resp = await router.create_preset(
                    json_request("POST", "/api/presets", body=_create_body("x", base_tool="echo", description=bad))
                )
                assert resp.status_code == 400, repr(bad)
                assert response_error(resp) == "a preset description must not be empty", repr(bad)
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


def test_create_over_unrehydrated_store_row_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A store row that was seeded but NEVER registered/rehydrated holds its name
            # all the same: the door reads the stored names — a 409, nothing new persisted.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "seeded", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            before = [dict(d) for d in non_boot_documents(versioning_pg)]
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("seeded", base_tool="echo"))
            )
            assert resp.status_code == 409
            assert response_error(resp) == "seeded is taken by preset seeded"
            assert [dict(d) for d in non_boot_documents(versioning_pg)] == before  # no second active row
            assert emit == []

    asyncio.run(run())


def test_list_versions_absent_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.list_versions(json_request("GET", "/api/presets/nope/versions", name="nope"))
            assert resp.status_code == 404

    asyncio.run(run())


def test_get_version_non_integer_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            resp = await router.get_version(
                json_request("GET", "/api/presets/wv/versions/abc", name="wv", version="abc")
            )
            assert resp.status_code == 400
            assert "integer" in response_error(resp)

    asyncio.run(run())


def test_save_version_bad_field_types_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": 1})
            )
            assert resp.status_code == 400
            assert "fixed_kwargs" in response_error(resp)
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"extensions": "nope"})
            )
            assert resp.status_code == 400
            assert "extensions" in response_error(resp)

    asyncio.run(run())


def test_rollback_bad_version_body_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": "x"})
            )
            assert resp.status_code == 400
            assert "integer" in response_error(resp)

    asyncio.run(run())


def test_rollback_absent_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/nope/rollback", name="nope", body={"version": 1})
            )
            assert resp.status_code == 404

    asyncio.run(run())


def test_rollback_residual_reload_failure_repoints_active_and_emits(versioning_pg, emit, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            await instance.app.presets.store.save_version("wv", description="v2")
            await instance.app.preset_manager.reload("wv")  # active = v2, live
            emit.clear()

            # Force a RESIDUAL reload failure (the environment changed after the
            # target validation passed): the re-point to v1 is committed, then reload
            # raises, so the active version is re-pointed back to the prior one (v2)
            # so store + live never diverge, and the clients are told once. Mirrors the
            # save_version residual case on the rollback path.
            async def _boom(_name):
                raise TaiValidationError("residual reload failure")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _boom)

            with pytest.raises(TaiValidationError):
                await router.rollback_preset(
                    json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
                )
            # active_version re-pointed back to 2 (the prior active), never left at 1.
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 2
            assert emit == ["tool"]

    asyncio.run(run())


def test_rollback_to_unbindable_target_400_nothing_committed(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            await instance.app.presets.store.save_version("wv", description="v2")
            await instance.app.preset_manager.reload("wv")  # active = v2, live
            emit.clear()

            # The base tool the stored versions were authored over is gone from the
            # CURRENT live registry (an MCP deregister / a manifest edit removed it),
            # so the v1 target body no longer binds. Rollback reads the target and
            # validates THAT before any write, so this is a 400 that commits nothing
            # rather than a bricking re-point.
            instance.app.tools.remove_tool("echo")

            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 400
            assert response_error(resp) == "base tool 'echo' is not a registered tool"
            # Active version unchanged, nothing committed, no emit.
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 2
            assert emit == []

    asyncio.run(run())


def test_list_reads_active_bodies_in_one_batched_query(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("a", fixed_kwargs={"units": "a"})
            await _create_versioned("b", fixed_kwargs={"units": "b"})
            await _create_versioned("c", fixed_kwargs={"units": "c"})
            versioning_pg.executed.clear()

            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            assert {r["name"] for r in rows} == {"a", "b", "c"}

            # ONE batched JOIN read for all rows (list_active_versioned_bodies), never a
            # per-row get_active_body round-trip — a regression to per-row reads
            # fails this.
            batched = [
                s
                for s in versioning_pg.executed
                if s.startswith("SELECT d.name, d.id, d.active_version, v.body FROM versioned_documents d")
            ]
            per_row = [s for s in versioning_pg.executed if s.startswith("SELECT v.body FROM versioned_documents d")]
            assert len(batched) == 1
            assert per_row == []

    asyncio.run(run())


# -- name validation (tool-name-safe) ----------------------------------------


def test_create_invalid_name_400_nothing_written(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            for bad in ("a/b", "x" * 65, "bad name", "po+preset"):
                resp = await router.create_preset(
                    json_request("POST", "/api/presets", body=_create_body(bad, base_tool="echo"))
                )
                assert resp.status_code == 400, bad
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


# -- concurrency: per-name serialization -------------------------------------


def test_two_concurrent_creates_one_wins_one_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # Both creates pass the pre-checks (their awaits interleave), then race
            # the store write + the manager's per-name lock: the first persists and
            # registers, the second raises the typed conflict mapped to 409 — never a
            # silent clobber.
            reqs = [json_request("POST", "/api/presets", body=_create_body("dup", base_tool="echo")) for _ in range(2)]
            results = await asyncio.gather(*(router.create_preset(r) for r in reqs))
            assert sorted(r.status_code for r in results) == [200, 409]
            assert instance.app.preset_manager.is_registered("dup")
            assert emit == ["tool"]  # exactly one create fired an emit

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_reload_completes_without_deadlock(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            # reload holds the per-name lock across teardown + re-register and calls
            # the INTERNAL unlocked register, so the held non-reentrant lock is never
            # re-acquired; a bounded wait proves the lock structure is deadlock-free.
            await asyncio.wait_for(instance.app.preset_manager.reload("wv"), timeout=WAIT_TIMEOUT_S)
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v2"}

    asyncio.run(run())


# -- delete frees the name ---------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_delete_removes_and_frees_name(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("eph", fixed_kwargs={"units": "e"})
            emit.clear()
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/eph", name="eph"))
            assert resp.status_code == 200
            data = response_data(resp)
            assert data["deleted"] is True
            assert "persisted" not in data
            assert not instance.app.preset_manager.is_registered("eph")
            assert "eph" not in await instance.app.tools.get_tools()
            assert emit == ["tool"]

            # The freed name is immediately recreatable (no lingering registration).
            await _create_versioned("eph", fixed_kwargs={"units": "e2"})
            assert await instance.app.tools.run_tool("eph", {"city": "x"}) == {"city": "x", "units": "e2"}

    asyncio.run(run())


def test_delete_neither_stored_nor_registered_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/ghost", name="ghost"))
            assert resp.status_code == 404

    asyncio.run(run())


@pytest.fixture
def store_less(monkeypatch):
    """A store-less deployment: the skeleton database is unconfigured, and any
    versioned-store open is a hard error — the preset routes must never touch Postgres
    (a store-less deploy can hold no preset)."""
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    forbid_client_ctx = client_ctx_raising(AssertionError, "versioned store opened in a store-less deployment")

    monkeypatch.setattr(pool_module, "client_ctx", forbid_client_ctx)


def test_list_store_less_empty_without_opening_store(store_less, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A store-less deploy has no presets — the list is empty and never opens
            # the versioned store.
            assert response_data(await router.list_presets(json_request("GET", "/api/presets"))) == []

    asyncio.run(run())


def test_create_store_less_refuses_with_501_without_opening_store(store_less, emit):
    """A create on a store-less deploy is refused with 501 + the
    ``versioning-not-configured`` code (the same store-configured gate the
    list/delete/reconcile paths use) BEFORE any Postgres open — a capability the
    deployment lacks, never a transient 503 nor a 500 from a failed connection."""

    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body("vers")))
            assert resp.status_code == 501
            assert "versioned-document store" in response_error(resp)
            assert response_json(resp)["code"] == "versioning-not-configured"
            # Nothing was registered — the refusal is total, not a partial create.
            assert not instance.app.preset_manager.is_registered("vers")

    asyncio.run(run())


def test_delete_store_less_404_without_opening_store(store_less, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # No preset can exist store-less, so any delete is a 404 that never opens
            # the versioned store.
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/ghost", name="ghost"))
            assert resp.status_code == 404

    asyncio.run(run())


# -- rename ------------------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_rename_moves_row_rebinds_and_emits_once(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", base_tool="echo", fixed_kwargs={}, extensions=[["exta"]], description="d")
            await instance.app.presets.store.save_version("old", description="d2")  # v2 → history to preserve
            await instance.app.preset_manager.reload("old")
            assert await instance.app.tools.run_tool("old_exta", {"text": "hi"}) == "hi|a"
            emit.clear()

            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )
            assert resp.status_code == 200, response_error(resp)
            # No worker bus is configured here, so the embedded new-name rebind fan-out
            # collapses to the ``local-only`` report; the identity fields are unchanged.
            body = response_data(resp)
            assert body["fanout"]["mode"] == "local-only"
            assert {k: v for k, v in body.items() if k != "fanout"} == {
                "name": "new",
                "renamed_from": "old",
                "active_version": 2,
            }

            # Store row moved; the full version history is intact under the new name.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["new"]
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/new/versions", name="new"))
            )
            assert [v["version"] for v in versions] == [1, 2]

            # Old base + branch gone; new base + branch bound with the identical baked
            # spec (kwargs, extensions/branches, description, output_schema) — the active
            # description is the v2 one.
            tools = set(await instance.app.tools.get_tools())
            assert not ({"old", "old_exta"} & tools)
            assert {"new", "new_exta"} <= tools
            assert await instance.app.tools.run_tool("new_exta", {"text": "hi"}) == "hi|a"
            spec = instance.app.preset_manager.get_spec("new")
            assert (spec.base_tool, spec.description) == ("echo", "d2")
            assert spec.extensions == [["exta"]]
            assert spec.output_schema is None
            # A rename changes the listing by definition — exactly one emit.
            assert emit == ["tool"]

    asyncio.run(run())


def test_rename_invalid_and_noop_names_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            emit.clear()
            for bad in ("", "a/b", "x" * 65):
                resp = await router.rename_preset(
                    json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": bad})
                )
                assert resp.status_code == 400, bad
            # Missing new_name.
            assert (
                await router.rename_preset(json_request("POST", "/api/presets/old/rename", name="old", body={}))
            ).status_code == 400
            # A no-op rename is a loud 400, never a silent 200.
            noop = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "old"})
            )
            assert noop.status_code == 400
            assert "differ" in response_error(noop)
            # Nothing moved, nothing emitted.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["old"]
            assert emit == []

    asyncio.run(run())


def test_rename_absent_old_404(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/nope/rename", name="nope", body={"new_name": "x"})
            )
            assert resp.status_code == 404

    asyncio.run(run())


def test_rename_store_less_404_without_opening_store(store_less, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # No preset can exist store-less, so a rename is a 404 that never opens the
            # versioned store.
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/ghost/rename", name="ghost", body={"new_name": "x"})
            )
            assert resp.status_code == 404

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_rename_onto_foreign_live_tool_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", base_tool="echo", fixed_kwargs={})
            emit.clear()
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "weather"})
            )
            assert resp.status_code == 409
            assert response_error(resp) == "weather is taken by the manifest entry fx"
            # Untouched: old still bound, store row still "old", no emit.
            assert await instance.app.tools.run_tool("old", {"text": "hi"}) == "hi"
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["old"]
            assert emit == []

    asyncio.run(run())


def test_rename_onto_existing_preset_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "a"})
            await _create_versioned("taken", fixed_kwargs={"units": "b"})
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "taken"})
            )
            assert resp.status_code == 409
            assert response_error(resp) == "taken is taken by preset taken"

    asyncio.run(run())


def test_rename_quarantined_old_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await instance.app.presets.store.create_preset(
                _spec("orphan", base_tool="gone_tool"), extensions=[], ownership=DEPLOYMENT_PRESET
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("orphan")
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/orphan/rename", name="orphan", body={"new_name": "clean"})
            )
            assert resp.status_code == 409
            assert response_error(resp) == "preset 'orphan' is conflicted: tool gone_tool does not exist (deleted)"

    asyncio.run(run())


def test_rename_onto_quarantined_new_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            await instance.app.presets.store.create_preset(
                _spec("orphan", base_tool="gone_tool"), extensions=[], ownership=DEPLOYMENT_PRESET
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("orphan")
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "orphan"})
            )
            assert resp.status_code == 409
            assert response_error(resp) == "orphan is taken by preset orphan"

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_rename_blocked_by_referencing_presets_409_lists_all_sorted(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("target", base_tool="weather", fixed_kwargs={"units": "v"})
            # Two presets whose ACTIVE body composes "target" — one via the plan's refs,
            # one via a plan step. Seeded through the GENERIC
            # store (the referee scan reads active bodies, not the live registry);
            # neutral names pin the SORTED, fully-listed referee message.
            direct = PresetBody(
                base_tool="plan_tool", description="d", fixed_kwargs={"plan": {"refs": ["target"]}}, extensions=[]
            )
            nested = PresetBody(
                base_tool="plan_tool",
                description="d",
                fixed_kwargs={"plan": {"steps": [{"id": "a", "tool": "target"}]}},
                extensions=[],
            )
            await instance.app.versioning.store.create(
                "preset", "z_ref", direct.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.versioning.store.create(
                "preset", "a_ref", nested.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            emit.clear()

            resp = await router.rename_preset(
                json_request("POST", "/api/presets/target/rename", name="target", body={"new_name": "renamed"})
            )
            assert resp.status_code == 409
            assert (
                "held by:\n- preset 'a_ref' composes 'target'\n- preset 'z_ref' composes 'target'\n"
            ) in response_error(resp)  # every referee, sorted
            # Nothing moved, nothing emitted: the preset still runs as it did, probed as the
            # platform itself so the probe needs no caller's grants.
            from tai42_skeleton.authz.execution import bind_internal_identity

            async with bind_internal_identity():
                assert await instance.app.tools.run_tool("target", {"city": "x"}) == {"city": "x", "units": "v"}
            assert emit == []

    asyncio.run(run())


def test_rename_rejected_while_reloading(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            async with reload_gate.driving():
                resp = await router.rename_preset(
                    json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
                )
            assert resp.status_code == 503

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_rename_register_failure_compensates_repoints_store_no_emit(versioning_pg, emit, monkeypatch, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", base_tool="echo", fixed_kwargs={})
            emit.clear()
            backend.ops.clear()

            # Force a RESIDUAL re-register failure (the environment changed after the
            # pre-checks): the store move to "new" must be re-pointed BACK to "old" by
            # the compensating rename so store + live never diverge.
            async def _boom(_name):
                raise TaiValidationError("residual re-register failure")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _boom)

            with pytest.raises(TaiValidationError):
                await router.rename_preset(
                    json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
                )
            # Store row re-pointed back to "old"; the OLD binding was never touched.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["old"]
            assert (await instance.app.presets.store.get_preset("old")).active_version == 1
            assert await instance.app.tools.run_tool("old", {"text": "hi"}) == "hi"
            assert not instance.app.preset_manager.is_registered("new")
            # The failure surfaced before either the emit or the fan-out.
            assert emit == []
            assert backend.ops == []

    asyncio.run(run())


# -- bus fan-out -------------------------------------------------------------


class _RecordingBus:
    """A fake worker bus recording the fleet ops the preset routes publish; a
    ``fail`` flag makes every publish raise the confirmed-broadcast error, and a
    ``non_converged`` flag makes every publish return a reachable-but-non-converged
    report (a silent sibling) so the publisher's loud non-convergence log is
    exercised. Its ``subscribe`` parks (mirroring the no-op local bus) so
    ``app_context`` startup does not hang."""

    def __init__(self) -> None:
        self.reloaded: list[tuple[str, str]] = []
        self.removed: list[tuple[str, str]] = []
        # The mutable census behind ``expected_at_start``: dropping a name from it
        # mid-apply is a sibling's presence fading. Each publish's snapshot lands in
        # ``expected_at_start_calls``, so a door that never took one is visible as a
        # ``None`` rather than as an equally-green empty dict.
        self.live: set[str] = set()
        self.expected_at_start_calls: list[dict[str, int] | None] = []
        self.census_error: Exception | None = None
        # Workers the RELOAD broadcast reaches that no census of ours ever sees —
        # a joiner that became ready after the op-start snapshot and faded again
        # before the next census. The report is the only place they show up.
        self.reload_reaches: set[str] = set()
        # A unified chronological log across BOTH ops so a cross-op ordering (rename's
        # reload-before-remove) is assertable; the per-list logs above stay for the
        # single-op cases.
        self.ops: list[tuple[str, str, str]] = []
        self.fail = False
        self.non_converged = False
        self._identity = WorkerIdentity(name="serve-1", kind=WorkerKind.serve, pid=1, generation=1)
        now = "2026-01-01T00:00:00+00:00"
        self._row = WorkerRow(
            name="serve-1",
            kind=WorkerKind.serve,
            pid=1,
            generation=1,
            joined_at=now,
            beat_at=now,
            state=WorkerState.ready,
            deployment_keys=[],
            env_readers="",
            # Fresh against ``heartbeat_ttl`` below, so this row clears the same
            # ready+fresh gate the publisher's op-start census applies.
            pttl_ms=15_000,
        )

    @property
    def identity(self) -> WorkerIdentity:
        return self._identity

    @property
    def heartbeat_ttl(self) -> float:
        return 15.0

    async def expected_at_start(self) -> dict[str, int]:
        # The snapshot excludes self, so an empty ``live`` means nothing is owed a
        # confirmation — the lone-worker default the fan-out tests run under.
        if self.census_error is not None:
            raise self.census_error
        return dict.fromkeys(sorted(self.live), 1)

    async def begin_life(self) -> None:
        return None

    async def subscribe(self, callback: Any, on_ready: Any = None, failure_payload: Any = None) -> None:
        await asyncio.Event().wait()

    def stop_began(self, reason: str) -> bool:
        return True

    async def leaving_announced(self) -> None:
        return None

    async def leave_census(self) -> None:
        return None

    async def census(self) -> list[WorkerRow]:
        return [self._row.model_copy(update={"env_readers": published_env_readers().digest})]

    async def env_readers(self, digests: Sequence[str]) -> dict[str, tuple[EnvReader, ...]]:
        own = published_env_readers()
        return {own.digest: own.readers} if own.digest in digests else {}

    async def validate_targets(self, targets: Any) -> dict[str, int]:
        return {}

    async def publish(
        self,
        op: FleetOp,
        targets: Any,
        local: Any,
        *,
        expected_at_start: dict[str, int] | None = None,
        sent: asyncio.Future[None] | None = None,
    ) -> FleetResult:
        self.expected_at_start_calls.append(expected_at_start)
        if sent is not None:
            sent.set_result(None)
        if self.fail:
            raise RuntimeError("worker gh-2 did not confirm within timeout")
        wire = fleet_op_wire(op)
        name, kind, tool = wire["op"], wire["kind"], wire["name"]
        if name == "reload_tool":
            self.reloaded.append((kind, tool))
            self.ops.append(("reload", kind, tool))
        elif name == "remove_tool":
            self.removed.append((kind, tool))
            self.ops.append(("remove", kind, tool))
        reached = (
            [WorkerResult(name=n, outcome=OpOutcome.applied) for n in sorted(self.reload_reaches)]
            if (name == "reload_tool")
            else []
        )
        if self.non_converged:
            # Reachable, but a sibling never confirmed applied — reachable=True and
            # ok=False, so the publisher's non-convergence check must fire loudly.
            return FleetResult(
                op=name,
                results=[
                    WorkerResult(name=self._identity.name, outcome=OpOutcome.applied),
                    WorkerResult(name="gh-2", outcome=OpOutcome.missing),
                ],
            )
        # Mirror the real bus: a converged report (self entry applied), so the
        # publisher's non-convergence check is a no-op.
        return FleetResult(
            op=name,
            results=[WorkerResult(name=self._identity.name, outcome=OpOutcome.applied), *reached],
        )


@pytest.fixture
def backend(monkeypatch) -> _RecordingBus:
    """Install a recording fake worker bus on the app so the routes' fan-out is
    observable; monkeypatch restores the real bus builder after the test."""
    fake = _RecordingBus()
    monkeypatch.setattr(instance.app, "_build_bus", lambda kind: fake)
    return fake


def test_create_fans_out_reload_tool(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            assert backend.reloaded == [("preset", "wv")]
            assert backend.removed == []

    asyncio.run(run())


def test_save_version_fans_out_reload_tool(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            backend.reloaded.clear()
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            assert resp.status_code == 200
            assert backend.reloaded == [("preset", "wv")]

    asyncio.run(run())


def test_rollback_fans_out_reload_tool(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            await instance.app.preset_manager.reload("wv")
            backend.reloaded.clear()
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200
            assert backend.reloaded == [("preset", "wv")]

    asyncio.run(run())


def test_delete_fans_out_remove_tool(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            backend.reloaded.clear()
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))
            assert resp.status_code == 200
            assert backend.removed == [("preset", "wv")]

    asyncio.run(run())


def test_delete_conflicted_fans_out_remove_tool(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/weather", name="weather"))
            assert resp.status_code == 200
            assert backend.removed == [("preset", "weather")]

    asyncio.run(run())


def test_create_no_fanout_without_backend(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # No backend registered — the local apply IS the whole fleet, so nothing
            # is published and the create still succeeds (the None guard is correct).
            assert instance.app.backends.backend is None
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            assert instance.app.preset_manager.is_registered("wv")

    asyncio.run(run())


def test_create_fanout_failure_surfaces_after_store_write(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.fail = True
            with pytest.raises(RuntimeError, match="did not confirm"):
                await router.create_preset(
                    json_request("POST", "/api/presets", body=_create_body("wv", fixed_kwargs={"units": "v"}))
                )
            # The store write + local apply already landed before the fan-out raised —
            # re-running the mutation is the recovery, never a swallowed failure.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["wv"]
            assert instance.app.preset_manager.is_registered("wv")

    asyncio.run(run())


def test_rename_fans_out_reload_new_before_remove_old(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.reloaded.clear()
            backend.ops.clear()
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )
            assert resp.status_code == 200, response_error(resp)
            # Reload of the NEW name strictly BEFORE remove of the OLD name — both
            # briefly alive beats neither alive.
            assert backend.ops == [("reload", "preset", "new"), ("remove", "preset", "old")]

    asyncio.run(run())


def test_rename_no_fanout_without_backend(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            assert instance.app.backends.backend is None
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )
            assert resp.status_code == 200, response_error(resp)
            assert instance.app.preset_manager.is_registered("new")
            assert not instance.app.preset_manager.is_registered("old")

    asyncio.run(run())


def test_rename_reload_fanout_failure_does_not_publish_remove(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.fail = True
            with pytest.raises(RuntimeError, match="did not confirm"):
                await router.rename_preset(
                    json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
                )
            # The reload broadcast raised, so the remove fan-out is never published.
            assert backend.removed == []
            # The store move + local rebind already landed before the fan-out raised.
            assert [d["name"] for d in non_boot_documents(versioning_pg)] == ["new"]
            assert instance.app.preset_manager.is_registered("new")

    asyncio.run(run())


def test_create_non_converged_fanout_logs_loud_error(versioning_pg, emit, backend, caplog):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.non_converged = True
            # The create succeeds and embeds the report, but the reachable-but-silent
            # sibling is a loud ERROR, never a swallowed non-convergence.
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            assert instance.app.preset_manager.is_registered("wv")

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.operations._broadcast"):
        asyncio.run(run())

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("did not fully converge — unconfirmed workers" in r.getMessage() for r in errors)
    assert any("gh-2" in r.getMessage() for r in errors)


def test_delete_non_converged_fanout_logs_loud_error(versioning_pg, emit, backend, caplog):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            backend.non_converged = True
            # The remove fan-out returns a reachable-but-non-converged report — the
            # loud non-convergence log must fire for the remove op too.
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))
            assert resp.status_code == 200

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.operations._broadcast"):
        asyncio.run(run())

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("did not fully converge — unconfirmed workers" in r.getMessage() for r in errors)


# -- fan-out report embedded in the mutation response ------------------------

# The preset write doors run a CONFIRMED fleet fan-out; its per-worker report is now
# surfaced in the response ``fanout`` field (shaped by ``fleet_fanout`` exactly as the
# template writers return it) so a deployer reading the response has the read-your-writes
# barrier — proof the rebind/removal reached every serving worker, not merely a log line.
# A ``reload_reaches`` sibling makes the report a multi-worker ``"fleet"`` mode carrying
# that sibling's ``applied`` confirmation; dropping the field (or reporting only the write
# store) leaves the propagation proof unasserted — the exact deploy blind spot this closes.


def test_create_response_embeds_reload_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.reload_reaches = {"serve-w2"}
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("wv", fixed_kwargs={"units": "v"}))
            )
            assert resp.status_code == 200, response_error(resp)
            fanout = response_data(resp)["fanout"]
            assert fanout["mode"] == "fleet"
            assert {r["name"]: r["outcome"] for r in fanout["results"]} == {
                "serve-1": "applied",
                "serve-w2": "applied",
            }

    asyncio.run(run())


def test_save_version_response_embeds_reload_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            backend.reload_reaches = {"serve-w2"}
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            assert resp.status_code == 200, response_error(resp)
            fanout = response_data(resp)["fanout"]
            assert fanout["mode"] == "fleet"
            assert {r["name"]: r["outcome"] for r in fanout["results"]} == {
                "serve-1": "applied",
                "serve-w2": "applied",
            }

    asyncio.run(run())


def test_rollback_response_embeds_reload_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            await instance.app.preset_manager.reload("wv")
            backend.reload_reaches = {"serve-w2"}
            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200, response_error(resp)
            fanout = response_data(resp)["fanout"]
            assert fanout["mode"] == "fleet"
            assert {r["name"]: r["outcome"] for r in fanout["results"]} == {
                "serve-1": "applied",
                "serve-w2": "applied",
            }

    asyncio.run(run())


def test_rename_response_embeds_reload_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.reload_reaches = {"serve-w2"}
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )
            assert resp.status_code == 200, response_error(resp)
            # ``reload_reaches`` populates ONLY the reload op, so a ``"fleet"`` report
            # carrying serve-w2 proves the embedded field is the NEW-name rebind fan-out
            # (the primary propagation), not the old-name removal teardown.
            fanout = response_data(resp)["fanout"]
            assert fanout["mode"] == "fleet"
            assert {r["name"]: r["outcome"] for r in fanout["results"]} == {
                "serve-1": "applied",
                "serve-w2": "applied",
            }

    asyncio.run(run())


def test_delete_response_embeds_remove_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))
            assert resp.status_code == 200, response_error(resp)
            # The remove fan-out reaches no recorded sibling here, so the report collapses
            # to ``local-only`` — but the field IS present and ``fleet_fanout``-shaped, the
            # same read-your-writes signal the reload doors carry.
            assert response_data(resp)["fanout"]["mode"] == "local-only"

    asyncio.run(run())


def test_delete_conflicted_response_embeds_remove_fanout_report(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/weather", name="weather"))
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["fanout"]["mode"] == "local-only"

    asyncio.run(run())


# -- preset tool-reloader (backend-bus dispatch target) ----------------------


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_reload_rebinds_from_active_body(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            # The reloader re-reads the ACTIVE store body and rebinds (the fan-out
            # op carries only kind + name).
            await instance.app.admin.run_tool_reload("preset", "reload", "wv")
            assert await instance.app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v2"}

    asyncio.run(run())


def test_preset_tool_reloader_remove_tears_down(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            await instance.app.admin.run_tool_reload("preset", "remove", "wv")
            assert not instance.app.preset_manager.is_registered("wv")
            assert "wv" not in await instance.app.tools.get_tools()

    asyncio.run(run())


def test_preset_tool_reloader_remove_drops_quarantine(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            await instance.app.admin.run_tool_reload("preset", "remove", "weather")
            assert not instance.app.preset_manager.is_quarantined("weather")

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_remove_conflicted_spares_foreign_tool(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``weather`` is a REAL manifest-bound foreign tool. A store row colliding
            # with its name rehydrates into quarantine (never bound as a preset,
            # because the name is occupied). A conflicted-delete fan-out for that name
            # must ONLY drop the quarantine entry — tearing the name down would
            # destroy the foreign tool that owns it.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")

            # Drive the reloader's remove path exactly as the fan-out delivers it.
            await _apply_preset_tool_reload("remove", "weather")

            # The foreign tool STILL runs and the quarantine entry is dropped.
            assert await instance.app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}
            assert not instance.app.preset_manager.is_quarantined("weather")

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_remove_spares_a_tool_no_preset_is_registered_under(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await instance.app.admin.run_tool_reload("preset", "remove", "weather")
            assert await instance.app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_removes_a_preset_that_was_conflicted_and_then_bound(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            mgr = instance.app.preset_manager
            await store_preset_body("late", "absent_tool")
            await mgr.rehydrate()
            assert mgr.is_quarantined("late")

            async def absent_tool(text: str) -> str:
                """Answer the text."""
                return text

            instance.app.tools.tool(absent_tool, force=True)
            await instance.app.admin.run_tool_reload("preset", "reload", "late")
            assert not mgr.is_quarantined("late")

            await instance.app.admin.run_tool_reload("preset", "remove", "late")
            assert not mgr.is_registered("late")
            assert "late" not in await instance.app.tools.get_tools()

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_tells_the_clients_of_this_worker_of_each_change(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await store_preset_body("wv", "weather", {"units": "v1"})
            for action in ("reload", "remove"):
                await instance.app.admin.run_tool_reload("preset", action, "wv")
                assert emit == ["tool"]
                emit.clear()

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_preset_tool_reloader_holds_a_preset_whose_name_this_worker_binds_to_another_tool(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await store_preset_body("weather", "echo")
            with pytest.raises(PresetNameConflictError):
                await instance.app.admin.run_tool_reload("preset", "reload", "weather")
            assert await instance.app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}
            mgr = instance.app.preset_manager
            assert mgr.quarantine_reason("weather") == "its name 'weather' is taken"
            assert mgr.displaced_from("weather") == "weather"
            assert emit == ["tool"]

    asyncio.run(run())


def test_preset_tool_reloader_reload_missing_row_raises(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A bogus fan-out must fail loudly — reload of a name with no store row
            # raises rather than quarantining.
            with pytest.raises(PresetNotFoundError):
                await instance.app.admin.run_tool_reload("preset", "reload", "ghost")

    asyncio.run(run())


def test_preset_tool_reloader_unknown_action_raises(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            with pytest.raises(ValueError, match="Unknown tool-reload action"):
                await instance.app.admin.run_tool_reload("preset", "bogus", "wv")

    asyncio.run(run())


# -- conflicted_reason -------------------------------------------------------


def test_conflicted_reason_present_in_list_and_detail(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A stored preset whose name is a live base tool quarantines on rehydrate.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()

            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            row = next(r for r in rows if r["name"] == "weather")
            assert row["conflicted"] is True
            assert row["conflicted_reason"] == "its name 'weather' is taken"

    asyncio.run(run())


def test_conflicted_reason_null_when_healthy(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            assert rows[0]["conflicted"] is False
            assert rows[0]["conflicted_reason"] is None
            detail = response_data(await router.get_preset(json_request("GET", "/api/presets/ver", name="ver")))
            assert detail["conflicted_reason"] is None

    asyncio.run(run())


# -- referees door -----------------------------------------------------------


def _composer_holder(composed: str) -> dict[str, object]:
    return {
        "kind": "preset",
        "tag": "presets",
        "name": "composer",
        "locator": {},
        "summary": f"preset 'composer' composes {composed!r}",
        "owned_kind": "presets",
    }


def _referees_request(name: str, action: str) -> Request:
    return json_request("GET", f"/api/presets/{name}/referees", query=f"action={action}", name=name)


def test_referees_empty(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            for action in ("rename", "delete"):
                data = response_data(await router.preset_referees(_referees_request("ver", action)))
                assert data == {"action": action, "holders": []}

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_referees_lists_referencing_presets(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("leaf", base_tool="weather", fixed_kwargs={"units": "v"})
            # A preset whose ACTIVE body composes ``leaf`` as a tool references it.
            # Seeded through the GENERIC store (the referee scan reads active bodies,
            # not the live registry).
            composer = PresetBody(
                base_tool="plan_tool", description="d", fixed_kwargs={"plan": {"refs": ["leaf"]}}, extensions=[]
            )
            await instance.app.versioning.store.create(
                "preset", "composer", composer.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            data = response_data(await router.preset_referees(_referees_request("leaf", "rename")))
            assert data == {"action": "rename", "holders": [_composer_holder("leaf")]}

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_referees_lists_presets_composing_a_branch_of_the_preset(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("leaf", base_tool="weather", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            # A rename of ``leaf`` also renames its ``leaf_exta`` branch, so a preset composing
            # that branch as a tool is stranded by the rename exactly like one composing ``leaf``.
            composer = PresetBody(
                base_tool="plan_tool", description="d", fixed_kwargs={"plan": {"refs": ["leaf_exta"]}}, extensions=[]
            )
            await instance.app.versioning.store.create(
                "preset", "composer", composer.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            data = response_data(await router.preset_referees(_referees_request("leaf", "rename")))
            assert data == {"action": "rename", "holders": [_composer_holder("leaf_exta")]}

            rows = {r["name"]: r for r in response_data(await router.list_presets(json_request("GET", "/api/presets")))}
            assert rows["leaf"]["used_by"] == ["composer"]
            assert rows["composer"]["uses"] == ["leaf"]

            emit.clear()
            resp = await router.rename_preset(
                json_request("POST", "/api/presets/leaf/rename", name="leaf", body={"new_name": "renamed"})
            )
            assert resp.status_code == 409
            assert "- preset 'composer' composes 'leaf_exta'\n" in response_error(resp)
            assert "leaf_exta" in await instance.app.tools.get_tools()
            assert emit == []

    asyncio.run(run())


def test_referees_404_unknown(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.preset_referees(_referees_request("nope", "rename"))
            assert resp.status_code == 404

    asyncio.run(run())


def test_referees_refuses_a_missing_or_unknown_action(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            missing = await router.preset_referees(json_request("GET", "/api/presets/ver/referees", name="ver"))
            assert missing.status_code == 422
            unknown = await router.preset_referees(_referees_request("ver", "detach"))
            assert unknown.status_code == 422

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_referees_delete_lists_the_delete_vetoes_the_gate_refuses_on(versioning_pg, emit):
    holder = ReferenceHolder(kind="fixture holder", tag="tools", name="n1", summary="item 'n1' binding references it")

    async def _veto(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        return {name: [holder] for name in names if name == "ver"}

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            instance.app.tools.register_delete_referee(_veto)
            try:
                data = response_data(await router.preset_referees(_referees_request("ver", "delete")))
                assert data == {"action": "delete", "holders": [holder.model_dump()]}
                # The rename gather does not ask the delete vetoes.
                assert response_data(await router.preset_referees(_referees_request("ver", "rename")))["holders"] == []
                resp = await router.delete_preset(json_request("DELETE", "/api/presets/ver", name="ver"))
                assert resp.status_code == 409
                assert response_json(resp)["holders"] == data["holders"]
            finally:
                instance.app._delete_referee_registry.reset()

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
@pytest.mark.parametrize("composed", ["leaf", "leaf_exta"], ids=["the-preset", "a-branch"])
def test_delete_is_refused_while_a_stored_preset_composes_a_name_it_removes(versioning_pg, emit, composed):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("leaf", base_tool="weather", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            composer = PresetBody(
                base_tool="plan_tool", description="d", fixed_kwargs={"plan": {"refs": [composed]}}, extensions=[]
            )
            await instance.app.versioning.store.create(
                "preset", "composer", composer.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            data = response_data(await router.preset_referees(_referees_request("leaf", "delete")))
            assert data == {"action": "delete", "holders": [_composer_holder(composed)]}

            emit.clear()
            resp = await router.delete_preset(json_request("DELETE", "/api/presets/leaf", name="leaf"))
            assert resp.status_code == 409
            assert response_json(resp)["holders"] == data["holders"]
            assert f"- preset 'composer' composes {composed!r}\n" in response_error(resp)
            assert "leaf_exta" in await instance.app.tools.get_tools()
            assert emit == []

    asyncio.run(run())


# -- the create's dry run ----------------------------------------------


def _validate(body: dict[str, Any]):
    return router.validate_preset(json_request("POST", "/api/presets/validate", body=body))


def _validate_version(name: str, body: dict[str, Any]):
    path = f"/api/presets/{name}/versions/validate"
    return router.validate_version(json_request("POST", path, body=body, name=name))


def test_validate_create_valid(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "fixed_kwargs": {"units": "x"}})
            )
            assert data == {"valid": True, "error": None}
            # A dry-run writes nothing.
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


def test_validate_create_unknown_base_tool(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(await _validate({"name": "newp", "base_tool": "ghost"}))
            assert data["valid"] is False
            assert "not a registered tool" in data["error"]

    asyncio.run(run())


def test_validate_create_over_a_preset_branch_verdict(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("src", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            data = response_data(await _validate({"name": "onbranch", "base_tool": "src_exta"}))
            assert data == {"valid": False, "error": "base tool 'src_exta' is derived from preset 'src'"}

    asyncio.run(run())


def test_validate_create_bad_kwarg(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "fixed_kwargs": {"bogus": 1}})
            )
            assert data["valid"] is False
            assert "cannot bind" in data["error"]

    asyncio.run(run())


def test_validate_create_invalid_combo(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "extensions": [["ghost_ext"]]})
            )
            assert data["valid"] is False
            assert "unknown extension" in data["error"]

    asyncio.run(run())


def test_validate_create_schema_mismatch(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "output_schema": {"type": "string"}})
            )
            assert data["valid"] is False
            assert "object schema" in data["error"]

    asyncio.run(run())


def test_validate_create_name_collision(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``weather`` is a live base tool — a create under that name collides.
            data = response_data(await _validate({"name": "weather", "base_tool": "echo"}))
            assert data["valid"] is False
            assert data["error"] == "weather is taken by the manifest entry fx"

    asyncio.run(run())


def test_validate_create_missing_base_tool_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _validate({"name": "newp"})
            assert resp.status_code == 400
            assert "base_tool" in response_error(resp)

    asyncio.run(run())


def test_validate_create_good_state_binding_is_clean(versioning_pg, emit, monkeypatch):
    # The validate door must not IGNORE ``state_binding``: a well-formed binding validates
    # clean, and the dry run writes nothing (no attach).
    admit_every_state(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate(
                    {
                        "name": "newp",
                        "base_tool": "weather",
                        "fixed_kwargs": {"units": "x"},
                        "state_binding": {"states": [{"state": "status", "subject_expr": {"content": ".x"}}]},
                    }
                )
            )
            assert data == {"valid": True, "error": None}
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


def test_validate_create_bad_state_binding_is_an_invalid_verdict(versioning_pg, emit, monkeypatch):
    # A binding the create/save door would refuse (here an un-compilable subject jq) is an
    # invalid verdict at the validate door too — not a silently-passed check.
    admit_every_state(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate(
                    {
                        "name": "newp",
                        "base_tool": "weather",
                        "state_binding": {
                            "states": [{"state": "status", "subject_expr": {"content": "this is not ) jq"}}]
                        },
                    }
                )
            )
            assert data["valid"] is False
            assert "state_binding" in data["error"]
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


def test_validate_version_bad_state_binding_is_an_invalid_verdict(versioning_pg, emit, monkeypatch):
    admit_every_state(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            data = response_data(
                await _validate_version(
                    "ver",
                    {
                        "state_binding": {"states": [{"state": "status", "subject_expr": {"content": "broken ( jq"}}]},
                    },
                )
            )
            assert data["valid"] is False
            assert data["error"].startswith("invalid state_binding: jq: error: syntax error")

    asyncio.run(run())


# -- the new version's dry run ---------------------------------------------


def test_validate_version_valid(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            data = response_data(await _validate_version("ver", {"fixed_kwargs": {"units": "y"}}))
            assert data == {"valid": True, "error": None}

    asyncio.run(run())


def test_validate_version_invalid_combo(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", base_tool="echo")
            data = response_data(await _validate_version("ver", {"extensions": [["ghost_ext"]]}))
            assert data["valid"] is False
            assert "unknown extension" in data["error"]

    asyncio.run(run())


def test_validate_version_absent_fields_carry_forward(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            # No fields at all — everything carries forward from the active body, so
            # the draft is valid.
            data = response_data(await _validate_version("ver", {}))
            assert data == {"valid": True, "error": None}

    asyncio.run(run())


def test_validate_version_refuses_a_field_the_save_does_not_know_as_the_save_does(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", base_tool="weather", fixed_kwargs={"units": "v"})
            draft = {"base_tool": "echo"}
            saved = await router.save_version(json_request("POST", "/api/presets/ver/versions", body=draft, name="ver"))
            checked = await _validate_version("ver", draft)
            assert (saved.status_code, checked.status_code) == (400, 400)
            assert response_error(checked) == response_error(saved)
            assert response_error(checked).startswith("invalid preset version: ")

    asyncio.run(run())


def test_validate_create_refuses_a_field_the_create_does_not_know_as_the_create_does(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            draft = {"name": "newp", "base_tool": "weather", "description": "d", "colour": "red"}
            created = await router.create_preset(json_request("POST", "/api/presets", body=draft))
            checked = await _validate(draft)
            assert (created.status_code, checked.status_code) == (400, 400)
            refusal = response_error(created)
            assert "Extra inputs are not permitted" in refusal
            assert response_error(checked) == refusal.replace("preset create", "preset validate")

    asyncio.run(run())


def test_validate_version_differing_description_ok(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"}, description="original")
            # ``description`` IS a settable version field now — a differing non-empty
            # value is a valid version draft, not a refusal.
            data = response_data(await _validate_version("ver", {"description": "changed"}))
            assert data == {"valid": True, "error": None}

    asyncio.run(run())


def test_validate_version_empty_description_invalid(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"}, description="original")
            # An explicit empty description is an invalid version draft (the body rule's verdict).
            data = response_data(await _validate_version("ver", {"description": ""}))
            assert data["valid"] is False
            assert "description must not be empty" in data["error"]

    asyncio.run(run())


def test_validate_version_quarantined_is_invalid(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A stored preset whose NAME is a live tool rehydrates into quarantine —
            # a transient cause (the name is occupied) that leaves the base tool
            # ``echo`` fully bindable, so the bind chain alone would say valid. The
            # dry run must mirror save_version's first gate and reject it.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")

            data = response_data(await _validate_version("weather", {"fixed_kwargs": {}}))
            assert data["valid"] is False
            assert data["error"] == "preset 'weather' is conflicted: its name 'weather' is taken"

    asyncio.run(run())


def test_validate_store_less_501(monkeypatch, emit):
    # No VERSIONING_STORE_* env: mode resolution needs the store, so refuse cleanly
    # with 501 + the versioning-not-configured code (a capability the deployment lacks).
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _validate({"name": "newp", "base_tool": "weather"})
            assert resp.status_code == 501
            assert response_json(resp)["code"] == "versioning-not-configured"

    asyncio.run(run())


# -- version-tags door -------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_set_version_tags_reflected_in_list_no_rebind(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            assert emit == ["tool"]  # only the create emitted

            resp = await router.set_preset_version_tags(
                json_request(
                    "PUT",
                    "/api/presets/ver/versions/1/tags",
                    body={"tags": ["stable", "reviewed"]},
                    name="ver",
                    version="1",
                )
            )
            assert resp.status_code == 200
            assert response_data(resp) == {"name": "ver", "version": 1, "tags": ["stable", "reviewed"]}

            # ``list_versions`` reflects the new tags; the body is unchanged and the
            # tool never rebound (no new emit, same baked value).
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/ver/versions", name="ver"))
            )
            assert versions[0]["tags"] == ["stable", "reviewed"]
            assert emit == ["tool"]
            assert await instance.app.tools.run_tool("ver", {"city": "x"}) == {"city": "x", "units": "v"}

    asyncio.run(run())


def test_set_version_tags_clear(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            resp = await router.set_preset_version_tags(
                json_request("PUT", "/api/presets/ver/versions/1/tags", body={"tags": []}, name="ver", version="1")
            )
            assert response_data(resp) == {"name": "ver", "version": 1, "tags": []}
            versions = response_data(
                await router.list_versions(json_request("GET", "/api/presets/ver/versions", name="ver"))
            )
            assert versions[0]["tags"] == []

    asyncio.run(run())


def test_set_version_tags_404_unknown_preset(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.set_preset_version_tags(
                json_request("PUT", "/api/presets/nope/versions/1/tags", body={"tags": []}, name="nope", version="1")
            )
            assert resp.status_code == 404

    asyncio.run(run())


def test_set_version_tags_404_unknown_version(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            resp = await router.set_preset_version_tags(
                json_request("PUT", "/api/presets/ver/versions/99/tags", body={"tags": []}, name="ver", version="99")
            )
            assert resp.status_code == 404

    asyncio.run(run())


def test_set_version_tags_bad_body_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("ver", fixed_kwargs={"units": "v"})
            resp = await router.set_preset_version_tags(
                json_request("PUT", "/api/presets/ver/versions/1/tags", body={"tags": "nope"}, name="ver", version="1")
            )
            assert resp.status_code == 400

    asyncio.run(run())


# -- op-start census ---------------------------------------------------------
#
# These fan-outs apply locally and publish afterwards, so ``publish``'s own census
# is taken on the far side of the store write. Every door therefore has to pin the
# membership at its own pre-apply point and hand it in; a door that forgets reports
# the post-apply fleet, and a sibling that departed mid-write converges silently.


def test_every_reload_door_pins_the_membership_before_it_applies(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.live = {"serve-2"}

            await _create_versioned("wv", fixed_kwargs={"units": "v1"})
            await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"fixed_kwargs": {"units": "v2"}})
            )
            await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )

            # create / save_version / rollback — none of them may publish with no
            # snapshot at all, which is what ``None`` would mean.
            assert backend.expected_at_start_calls == [{"serve-2": 1}] * 3

    asyncio.run(run())


def test_every_remove_door_pins_the_membership_before_it_applies(versioning_pg, emit, backend):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            backend.expected_at_start_calls.clear()
            backend.live = {"serve-2"}

            await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))
            await router.delete_preset(json_request("DELETE", "/api/presets/weather", name="weather"))

            # The soft-delete door and the conflicted hard-delete door alike.
            assert backend.expected_at_start_calls == [{"serve-2": 1}] * 2

    asyncio.run(run())


def _with_the_sibling_departing(backend, call):
    """``call`` with every live sibling departed the moment it starts."""

    async def _departing(*args, **kwargs):
        backend.live.clear()
        return await call(*args, **kwargs)

    return _departing


def test_a_sibling_that_departs_during_a_create_is_still_owed_a_confirmation(versioning_pg, emit, backend, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.live = {"serve-2"}
            mgr = instance.app.preset_manager
            # The sibling's presence fades WHILE this worker registers — the exact
            # window between the pre-apply snapshot and the publish-time census.
            monkeypatch.setattr(mgr, "register", _with_the_sibling_departing(backend, mgr.register))

            await _create_versioned("wv", fixed_kwargs={"units": "v"})

            # Read BEFORE the register, so the departed sibling is still owed a
            # confirmation; a snapshot taken after it would be empty and the op would
            # report converged without it.
            assert backend.live == set()
            assert backend.expected_at_start_calls == [{"serve-2": 1}]

    asyncio.run(run())


def test_a_sibling_that_departs_during_a_delete_is_still_owed_a_confirmation(versioning_pg, emit, backend, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", fixed_kwargs={"units": "v"})
            backend.expected_at_start_calls.clear()
            backend.live = {"serve-2"}
            mgr = instance.app.preset_manager
            monkeypatch.setattr(mgr, "remove", _with_the_sibling_departing(backend, mgr.remove))

            resp = await router.delete_preset(json_request("DELETE", "/api/presets/wv", name="wv"))

            assert resp.status_code == 200
            assert backend.live == set()
            assert backend.expected_at_start_calls == [{"serve-2": 1}]

    asyncio.run(run())


def test_rename_judges_both_halves_against_one_pre_rename_snapshot(versioning_pg, emit, backend, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.expected_at_start_calls.clear()
            backend.live = {"serve-2"}
            mgr = instance.app.preset_manager
            monkeypatch.setattr(mgr, "remove", _with_the_sibling_departing(backend, mgr.remove))

            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )

            assert resp.status_code == 200, response_error(resp)
            # The reload and the remove are two halves of ONE rename, so both are judged
            # against the fleet as it stood before the rename began. Re-censusing between
            # them would judge the remove against a membership the reload already aged —
            # hiding exactly the sibling that departed mid-rename.
            assert backend.expected_at_start_calls == [{"serve-2": 1}, {"serve-2": 1}]

    asyncio.run(run())


def test_a_failed_op_start_census_is_loud_but_never_aborts_the_fan_out(versioning_pg, emit, backend, caplog):
    async def run():
        async with instance.app.app_context(_manifest()):
            backend.census_error = RuntimeError("census read timed out")

            with caplog.at_level(logging.WARNING, logger="tai42_skeleton.operations._broadcast"):
                await _create_versioned("wv", fixed_kwargs={"units": "v"})

            # Degraded, not aborted: the publish still happens, on the publish-time
            # census the snapshot exists to correct, and the fallback is reported.
            assert "op-start census for 'reload_tool' failed" in caplog.text
            assert backend.expected_at_start_calls == [None]
            assert backend.reloaded == [("preset", "wv")]

    asyncio.run(run())


def test_rename_expects_the_remove_from_every_worker_its_reload_reached(versioning_pg, emit, backend, monkeypatch):
    """The joiner shape: S rehydrates the OLD name before the rename commits,
    announces itself ready after it, and its presence fades again while the reload
    broadcast runs.

    S is therefore in NEITHER census — not the pre-rename snapshot (it was not ready
    yet) and not one taken after the reload (it has faded) — yet the reload reached
    it and told it to bind the new name. If the remove does not expect S too, S keeps
    serving the old name and the rename reports converged with a stale sibling."""

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.expected_at_start_calls.clear()
            # Never ready at a census, but reached by the reload broadcast.
            backend.live = set()
            backend.reload_reaches = {"serve-9"}

            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )

            assert resp.status_code == 200, response_error(resp)
            reload_expected, remove_expected = backend.expected_at_start_calls
            assert reload_expected == {}
            # Carried at generation 0 — below every minted life — so a reply from a
            # successor is discarded and S gets a computed verdict rather than a
            # silent pass.
            assert remove_expected == {"serve-9": 0}

    asyncio.run(run())


def test_rename_keeps_the_pre_rename_generation_for_a_worker_owed_it_from_the_start(versioning_pg, emit, backend):
    # A worker present at the snapshot is re-admitted at its SNAPSHOT life, exactly
    # as the bus's own carry-forward does; the union must not overwrite that with a
    # later reading.
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("old", fixed_kwargs={"units": "v"})
            backend.expected_at_start_calls.clear()
            backend.live = {"serve-2"}
            backend.reload_reaches = {"serve-2"}

            resp = await router.rename_preset(
                json_request("POST", "/api/presets/old/rename", name="old", body={"new_name": "new"})
            )

            assert resp.status_code == 200, response_error(resp)
            assert backend.expected_at_start_calls == [{"serve-2": 1}, {"serve-2": 1}]

    asyncio.run(run())


_ROUTE_BINDING = {"states": [{"state": "status", "subject_expr": {"content": ".x"}}]}
_ROUTE_BINDING2 = {"states": [{"state": "alerts", "subject_expr": {"content": ".y"}}]}


def test_create_and_save_version_thread_the_state_binding_over_http(versioning_pg, emit, monkeypatch):
    # The HTTP extractors must not drop ``state_binding``: create stores it, save-version
    # replaces it, an omitted key carries forward, and an explicit ``null`` clears it.
    from tai42_contract.states import StateBinding

    admit_every_state(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("wv", state_binding=_ROUTE_BINDING))
            )
            assert resp.status_code == 200, response_error(resp)
            # The active spec (what the preset read + every dispatch serve) carries it — the
            # extractor threaded the body binding through the op, store write and register.
            spec = instance.app.preset_manager.get_spec("wv")
            assert spec.state_binding == StateBinding.model_validate(_ROUTE_BINDING)

            r2 = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": _ROUTE_BINDING2})
            )
            assert r2.status_code == 200, response_error(r2)
            assert instance.app.preset_manager.get_spec("wv").state_binding == StateBinding.model_validate(
                _ROUTE_BINDING2
            )

            # No ``state_binding`` key → carry-forward (still the second binding).
            r3 = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "d2"})
            )
            assert r3.status_code == 200, response_error(r3)
            assert instance.app.preset_manager.get_spec("wv").state_binding == StateBinding.model_validate(
                _ROUTE_BINDING2
            )

            # Explicit ``null`` with the key present → clears the binding.
            r4 = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": None})
            )
            assert r4.status_code == 200, response_error(r4)
            assert instance.app.preset_manager.get_spec("wv").state_binding is None

    asyncio.run(run())


def test_create_refuses_a_state_binding_naming_an_id_the_store_lacks(versioning_pg, emit, monkeypatch):
    binding = {"states": [{"state": "status", "subject_expr": {"id": "jq/subject"}}]}

    async def run():
        async with instance.app.app_context(_manifest()):
            monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryBytesStorage())
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("wv", state_binding=binding))
            )
            assert resp.status_code == 400
            assert response_error(resp) == (
                "invalid state_binding: stored id 'jq/subject' at states[0].subject_expr is not a stored template"
            )
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


# -- rollback re-attaches the target version's state binding ----------------------


_TEMPLATED_BINDING = {"states": [{"state": "status", "subject_expr": {"content": ".x"}, "templates": ["t1"]}]}


def _patch_fake_states(monkeypatch, *, existing: set[str], attached: set[tuple[str, str]]) -> list[tuple[str, str]]:
    """Patch the live states facet with a minimal fake the binding attach seam drives: it
    tracks attached ``(state, template)`` pairs and which template DEFINITIONS ``existing``,
    so a rollback's re-attach either re-attaches a detached template or refuses loudly when the
    definition is gone. Returns the list of attach calls the test asserts against."""
    from tai42_contract.states.errors import StateNotFoundError

    calls: list[tuple[str, str]] = []

    async def list_attachments(state=None, *, template=None):
        return [
            {"state": s, "template": t}
            for (s, t) in attached
            if (state is None or s == state) and (template is None or t == template)
        ]

    async def check_attach(state, template, body):
        if template not in existing:
            raise StateNotFoundError(f"template {template!r} does not exist")

    async def attach(state, template, body):
        await check_attach(state, template, body)
        attached.add((state, template))
        calls.append((state, template))

    async def take_back_attachment(state, template):
        attached.discard((state, template))

    facet = instance.app._states_facet
    monkeypatch.setattr(facet, "list_attachments", list_attachments)
    monkeypatch.setattr(facet, "check_attach", check_attach)
    monkeypatch.setattr(facet, "attach", attach)
    monkeypatch.setattr(facet, "take_back_attachment", take_back_attachment)
    monkeypatch.setattr(facet, "attachments_lock", contextlib.nullcontext)
    admit_every_state(monkeypatch)
    return calls


def test_rollback_reattaches_the_target_version_binding(versioning_pg, emit, monkeypatch) -> None:
    # A rollback ACTIVATES the target version's binding, so it re-attaches the
    # binding's templates exactly as create/save do — a template detached since the version
    # was authored is restored, so the rolled-back binding is live again rather than faulting
    # at every run.
    async def run():
        async with instance.app.app_context(_manifest()):
            attached: set[tuple[str, str]] = set()
            calls = _patch_fake_states(monkeypatch, existing={"t1"}, attached=attached)

            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, state_binding=_TEMPLATED_BINDING)
            assert ("status", "t1") in attached  # create attached it
            r2 = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": None})
            )
            assert r2.status_code == 200, response_error(r2)  # v2 clears the binding, becomes active

            # The template is detached out from under the historical version.
            attached.discard(("status", "t1"))
            calls.clear()
            emit.clear()

            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 200, response_error(resp)
            # The rollback re-attached the detached template.
            assert ("status", "t1") in attached
            assert ("status", "t1") in calls
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 1

    asyncio.run(run())


def test_rollback_refuses_when_target_binding_template_is_gone(versioning_pg, emit, monkeypatch) -> None:
    # A rollback to a version whose binding names a template whose DEFINITION is gone cannot
    # re-attach it — a loud 404 naming the absent template that re-points nothing, never a
    # bricked preset that faults at every run.
    async def run():
        async with instance.app.app_context(_manifest()):
            attached: set[tuple[str, str]] = set()
            existing = {"t1"}
            _patch_fake_states(monkeypatch, existing=existing, attached=attached)

            await _create_versioned("wv", base_tool="echo", fixed_kwargs={}, state_binding=_TEMPLATED_BINDING)
            r2 = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": None})
            )
            assert r2.status_code == 200, response_error(r2)

            # The template definition is deleted (and its attachment gone) after v2.
            attached.discard(("status", "t1"))
            existing.discard("t1")
            emit.clear()

            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
            )
            assert resp.status_code == 404, response_error(resp)
            assert response_error(resp) == "invalid state_binding: template 't1' does not exist"
            # Nothing committed: the active version is unchanged and no emit fired.
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 2
            assert emit == []

    asyncio.run(run())


# -- the preset document check at every preset door ------------------------------------------------


_GHOST_BINDING = {"states": [{"state": "ghost", "subject_expr": {"content": ".x"}, "templates": ["t1"]}]}


def _patch_binding_seams(monkeypatch, *, attach_error=None, validate_error=None) -> dict[str, list]:
    """Patch the binding seams the preset doors reach; record every call per seam.

    ``attach`` records the door saves and ``exits`` how each door save's body ended; ``restore``
    the restore region's admissions (both raise ``attach_error``); ``validate`` the dry runs
    (which raise ``validate_error``).
    """
    from tai42_skeleton.tools import binding_save

    exits: list = []
    calls: dict[str, list] = {
        "exits": exits,
        "attach": patch_saved_binding(monkeypatch, attach_error, exits=exits),
        "restore": patch_binding_save(monkeypatch, binding_save, attach_error).calls,
        "validate": [],
    }

    async def _validate_only(app, binding, *, holder, owner) -> None:
        calls["validate"].append(binding)
        if validate_error is not None:
            raise validate_error

    monkeypatch.setattr(binding_save, "validate_binding", _validate_only)
    return calls


def test_create_with_a_binding_naming_an_undeclared_state_is_not_found(versioning_pg, emit, monkeypatch) -> None:
    from tai42_contract.states.errors import StateNotFoundError

    _patch_binding_seams(monkeypatch, attach_error=StateNotFoundError("state 'ghost' is not declared"))

    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("wv", state_binding=_GHOST_BINDING))
            )
            assert resp.status_code == 404, response_error(resp)
            assert response_error(resp) == "invalid state_binding: state 'ghost' is not declared"
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
def test_a_store_fault_at_each_preset_write_door_is_never_a_client_error(
    versioning_pg, emit, monkeypatch, fault_class
) -> None:
    from tai42_contract.states import errors as states_errors

    fault = getattr(states_errors, fault_class)("store down")

    async def run():
        async with instance.app.app_context(_manifest()):
            calls = _patch_binding_seams(monkeypatch)
            await _create_versioned("wv", state_binding=_ROUTE_BINDING)
            assert len(calls["attach"]) == 1
            _patch_binding_seams(monkeypatch, attach_error=fault)

            with pytest.raises(type(fault), match="store down"):
                await router.create_preset(
                    json_request("POST", "/api/presets", body=_create_body("other", state_binding=_ROUTE_BINDING))
                )
            with pytest.raises(type(fault), match="store down"):
                await router.save_version(
                    json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": _GHOST_BINDING})
                )
            with pytest.raises(type(fault), match="store down"):
                await router.rollback_preset(
                    json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
                )
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 1

    asyncio.run(run())


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
def test_a_store_fault_at_the_dry_run_is_never_an_invalid_verdict(
    versioning_pg, emit, monkeypatch, fault_class
) -> None:
    from tai42_contract.states import errors as states_errors

    fault = getattr(states_errors, fault_class)("store down")
    _patch_binding_seams(monkeypatch, validate_error=fault)

    async def run():
        async with instance.app.app_context(_manifest()):
            with pytest.raises(type(fault), match="store down"):
                await _validate({"name": "newp", "base_tool": "weather", "state_binding": _GHOST_BINDING})

    asyncio.run(run())


def test_the_dry_run_validates_the_binding_and_never_attaches(versioning_pg, emit, monkeypatch) -> None:
    calls = _patch_binding_seams(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "state_binding": _GHOST_BINDING})
            )
            assert data == {"valid": True, "error": None}
            assert calls["attach"] == []
            assert len(calls["validate"]) == 1

    asyncio.run(run())


def test_a_dry_run_binding_refusal_is_an_invalid_state_binding_verdict(versioning_pg, emit, monkeypatch) -> None:
    from tai42_contract.states.errors import StateNotFoundError

    _patch_binding_seams(monkeypatch, validate_error=StateNotFoundError("state 'ghost' is not declared"))

    async def run():
        async with instance.app.app_context(_manifest()):
            data = response_data(
                await _validate({"name": "newp", "base_tool": "weather", "state_binding": _GHOST_BINDING})
            )
            assert data == {"valid": False, "error": "invalid state_binding: state 'ghost' is not declared"}

    asyncio.run(run())


def test_a_document_rule_refusal_answers_its_own_text_never_the_binding_prefix(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.presets import definition
    from tai42_skeleton.presets.definition import PresetDefinitionError

    async def _refuse(body, *, name, rendered, description_given) -> None:
        raise PresetDefinitionError("probe body refusal")

    monkeypatch.setattr(definition, "_check_document", _refuse)

    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_create_body("wv")))
            assert resp.status_code == 400
            assert response_error(resp) == "probe body refusal"
            data = response_data(await _validate({"name": "newp", "base_tool": "weather"}))
            assert data == {"valid": False, "error": "probe body refusal"}

    asyncio.run(run())


def test_a_save_version_carrying_the_binding_forward_attaches_nothing(versioning_pg, emit, monkeypatch) -> None:
    calls = _patch_binding_seams(monkeypatch)

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", state_binding=_ROUTE_BINDING)
            assert len(calls["attach"]) == 1
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"description": "d2"})
            )
            assert resp.status_code == 200, response_error(resp)
            assert len(calls["attach"]) == 1
            resp = await router.save_version(
                json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": _GHOST_BINDING})
            )
            assert resp.status_code == 200, response_error(resp)
            assert len(calls["attach"]) == 2

    asyncio.run(run())


# -- the preset restore judges the document, never the live registries --------------------------


def _preset_document(doc_id: int, name: str, body: dict[str, Any]) -> tuple[dict, dict]:
    created_at = "2024-01-01T00:00:00+00:00"
    document = {
        "id": doc_id,
        "kind": "preset",
        "name": name,
        "active_version": 1,
        "is_active": True,
        "created_at": created_at,
        "ownership": DEPLOYMENT_PRESET_FIELDS,
    }
    version = {"id": doc_id, "document_id": doc_id, "version": 1, "body": body, "tags": [], "created_at": created_at}
    return document, version


def _restore_payload(*entries: tuple[int, str, dict[str, Any]]) -> dict[str, list]:
    pairs = [_preset_document(doc_id, name, body) for doc_id, name, body in entries]
    return {"documents": [d for d, _ in pairs], "versions": [v for _, v in pairs]}


def test_a_preset_restore_never_runs_a_live_registry_rule(versioning_pg, emit, monkeypatch) -> None:
    from tai42_skeleton.operations.presets.authoring import _dry_run_bind_error
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    payload = _restore_payload(
        (9001, "probe-base", {"base_tool": "weather", "description": "d"}),
        (9002, "probe-chained", {"base_tool": "probe-base", "description": "d"}),
        (9003, "probe-later", {"base_tool": "later-tool", "description": "d"}),
    )

    async def run():
        async with instance.app.app_context(_manifest()):
            first = await import_versioned_documents(payload)
            assert (first.created, first.updated, first.skipped, first.errors) == (3, 0, 0, [])

            # The rehydrate applies the live verdict to every restored row, loudly.
            mgr = instance.app.preset_manager
            await mgr.rehydrate()
            assert mgr.is_registered("probe-base")
            assert mgr.quarantined_names() == {"probe-chained", "probe-later"}
            assert mgr.quarantine_reason("probe-chained") == "its base tool 'probe-base' is itself a preset"
            assert mgr.quarantine_reason("probe-later") == "tool later-tool does not exist (deleted)"

            # The same document again, with ``probe-base`` now live: the same checks, the same verdicts.
            again = await import_versioned_documents(payload, "overwrite")
            assert (again.created, again.updated, again.skipped, again.errors) == (0, 3, 0, [])

            # The doors keep refusing the body the restore stored.
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("probe-later-copy", base_tool="later-tool"))
            )
            assert resp.status_code == 400
            assert response_error(resp) == "base tool 'later-tool' is not a registered tool"
            bind_error = await _dry_run_bind_error("later-tool", {}, name="probe-later", description="d", extensions=[])
            assert bind_error is not None
            assert bind_error.startswith("preset 'probe-later' cannot bind: ")

    asyncio.run(run())


def test_a_preset_restore_refuses_a_body_failing_a_document_rule_with_the_door_text(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    bad_schema = {"base_tool": "weather", "description": "d", "output_schema": {"type": "string"}}
    payload = _restore_payload(
        (9011, "probe-schema", bad_schema),
        (9012, "probe-good", {"base_tool": "weather", "description": "d"}),
    )

    async def run():
        async with instance.app.app_context(_manifest()):
            report = await import_versioned_documents(payload)
            door_text = 'output_schema must be an object schema ("type": "object")'
            assert report.errors == [f"preset 'probe-schema': {door_text}"]
            assert (report.created, report.skipped) == (1, 1)
            resp = await router.create_preset(
                json_request(
                    "POST", "/api/presets", body=_create_body("probe-schema", output_schema={"type": "string"})
                )
            )
            assert resp.status_code == 400
            assert response_error(resp) == door_text

    asyncio.run(run())


def test_a_preset_restore_refuses_a_row_with_no_or_an_invalid_ownership_record_per_row(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    body = {"base_tool": "weather", "description": "d"}
    payload = _restore_payload((9031, "probe-none", body), (9032, "probe-shared", body), (9033, "probe-good", body))
    payload["documents"][0]["ownership"] = None
    payload["documents"][1]["ownership"] = {"owner": "alice", "visibility": "shared"}

    async def run():
        async with instance.app.app_context(_manifest()):
            report = await import_versioned_documents(payload)
            assert (report.created, report.skipped) == (1, 2)
            assert report.errors[0] == "preset 'probe-none': stored preset 'probe-none' carries no ownership record"
            assert report.errors[1].startswith("preset 'probe-shared': ")
            assert "shared_with" in report.errors[1]
            assert {d["name"] for d in non_boot_documents(versioning_pg)} == {"probe-good"}
            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            assert [row["name"] for row in rows] == ["probe-good"]

    asyncio.run(run())


def test_a_preset_restore_attaches_its_binding_and_refuses_a_bad_one_per_document(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_contract.states.errors import StateNotFoundError

    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    calls = _patch_binding_seams(
        monkeypatch,
        attach_error=lambda b: (
            StateNotFoundError("state 'ghost' is not declared") if b.states[0].state == "ghost" else None
        ),
    )
    payload = _restore_payload(
        (9021, "probe-bad", {"base_tool": "weather", "description": "d", "state_binding": _GHOST_BINDING}),
        (9022, "probe-good", {"base_tool": "weather", "description": "d", "state_binding": _ROUTE_BINDING}),
    )

    async def run():
        async with instance.app.app_context(_manifest()):
            report = await import_versioned_documents(payload)
            assert report.errors == ["preset 'probe-bad': state 'ghost' is not declared"]
            assert (report.created, report.skipped) == (1, 1)
            assert [b.states[0].state for b, _holder in calls["restore"]] == ["ghost", "status"]
            assert {d["name"] for d in non_boot_documents(versioning_pg)} == {"probe-good"}

    asyncio.run(run())


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
def test_a_store_fault_during_a_preset_restore_fails_the_section_and_skips_nothing(
    versioning_pg, emit, monkeypatch, fault_class
) -> None:
    from tai42_contract.states import errors as states_errors

    from tai42_skeleton.routers.backup import import_backup

    fault = getattr(states_errors, fault_class)("store down")
    serve_backup_over(versioning_pg, monkeypatch)
    calls = _patch_binding_seams(monkeypatch, attach_error=fault)
    payload = _restore_payload(
        (9031, "probe-bound", {"base_tool": "weather", "description": "d", "state_binding": _ROUTE_BINDING}),
        (9032, "probe-plain", {"base_tool": "weather", "description": "d"}),
    )
    document = {"version": 1, "sections": {"versioned_documents": payload}}

    async def run():
        # The handler is called below the HTTP edge a request runs under.
        async with instance.app.app_context(_manifest()), stand_in_edge():
            resp = await import_backup(
                json_request(
                    "POST", "/api/backup/import", body={"document": document, "sections": ["versioned_documents"]}
                )
            )
            assert resp.status_code == 200, response_error(resp)
            data = response_data(resp)
            assert data["ok"] is False
            section = data["sections"]["versioned_documents"]
            assert section["errors"] == ["store down"]
            assert (section["created"], section["updated"], section["skipped"]) == (0, 0, 0)
            assert len(calls["restore"]) == 1
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


# -- each preset door writes inside its binding save region --------------------------------------
#
# The region detaches what it attached when its body raises (tests/tools/test_binding_save.py);
# these pin that each door's write and its failure run inside the region.


def test_a_create_whose_name_claim_fails_raises_inside_its_binding_save_region(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.operations.errors import ConflictError
    from tai42_skeleton.operations.presets import create

    async def _claim_conflicts(name, body, tags, ownership_scope):
        raise ConflictError(f"preset {name!r} already exists")

    monkeypatch.setattr(create, "_claim_preset_name", _claim_conflicts)

    async def run():
        async with instance.app.app_context(_manifest()):
            calls = _patch_binding_seams(monkeypatch)
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_create_body("wv", state_binding=_ROUTE_BINDING))
            )
            assert resp.status_code == 409, response_error(resp)
            assert len(calls["attach"]) == 1
            assert [exc is not None for exc in calls["exits"]] == [True]

    asyncio.run(run())


def test_a_save_version_whose_reload_fails_re_points_and_raises_inside_its_binding_save_region(
    versioning_pg, emit, monkeypatch
) -> None:
    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("wv", base_tool="echo", fixed_kwargs={})
            calls = _patch_binding_seams(monkeypatch)

            async def _boom(_name):
                raise TaiValidationError("residual reload failure")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _boom)
            with pytest.raises(TaiValidationError):
                await router.save_version(
                    json_request("POST", "/api/presets/wv/versions", name="wv", body={"state_binding": _ROUTE_BINDING})
                )
            assert [type(exc) for exc in calls["exits"]] == [TaiValidationError]
            record = await instance.app.presets.store.get_preset("wv")
            assert record.active_version == 1

    asyncio.run(run())


def test_a_rollback_whose_reload_fails_raises_inside_its_binding_save_region(versioning_pg, emit, monkeypatch) -> None:
    async def run():
        async with instance.app.app_context(_manifest()):
            calls = _patch_binding_seams(monkeypatch)
            await _create_versioned("wv", state_binding=_ROUTE_BINDING)
            await instance.app.presets.store.save_version("wv", fixed_kwargs={"units": "v2"})
            await instance.app.preset_manager.reload("wv")

            async def _boom(_name):
                raise TaiValidationError("residual reload failure")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _boom)
            with pytest.raises(TaiValidationError):
                await router.rollback_preset(
                    json_request("POST", "/api/presets/wv/rollback", name="wv", body={"version": 1})
                )
            assert [type(exc) for exc in calls["exits"]] == [type(None), TaiValidationError]

    asyncio.run(run())


# -- a stored body the reference walk cannot read --------------------------------


_UNREADABLE = {
    "error": "stored preset 'bad': plan must be an object; got str",
    "code": "stored-preset-unreadable",
    "preset": "bad",
}


def test_a_malformed_stored_body_is_a_500_naming_the_row_until_it_is_deleted(versioning_pg, emit, monkeypatch) -> None:
    async def run():
        async with instance.app.app_context(_manifest()):
            attached: set[tuple[str, str]] = set()
            calls = _patch_fake_states(monkeypatch, existing={"t1"}, attached=attached)
            await _create_versioned("ok")
            body = PresetBody(base_tool="plan_tool", description="d", fixed_kwargs={"plan": "x"}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "bad", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )

            for resp in (
                await router.list_presets(json_request("GET", "/api/presets")),
                await router.get_preset(json_request("GET", "/api/presets/bad", name="bad")),
                await router.preset_referees(_referees_request("ok", "rename")),
            ):
                assert resp.status_code == 500
                assert response_json(resp) == _UNREADABLE
            assert (await router.preset_referees(_referees_request("bad", "delete"))).status_code == 200

            create_q = _create_body("q", base_tool="echo", state_binding=_TEMPLATED_BINDING)
            for _ in range(2):
                resp = await router.create_preset(json_request("POST", "/api/presets", body=create_q))
                assert resp.status_code == 500
                assert response_json(resp) == _UNREADABLE
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("q")
            assert calls == []
            assert attached == set()

            assert (
                await router.delete_preset(json_request("DELETE", "/api/presets/bad", name="bad"))
            ).status_code == 200
            assert (await router.list_presets(json_request("GET", "/api/presets"))).status_code == 200
            resp = await router.create_preset(json_request("POST", "/api/presets", body=create_q))
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["name"] == "q"
            assert calls == [("status", "t1")]

    asyncio.run(run())


# -- input and output maps at the write doors --------------------------------------


_MAPS_MANIFEST = {
    **_MANIFEST,
    "tools": [{**_MANIFEST["tools"][0], "include": ["weather", "echo", "payload_echo"]}],
}

# The caller sends ``place``; the input map routes it into ``payload_echo``'s ``payload``.
_PLACE_SCHEMA = {
    "type": "object",
    "properties": {"place": {"type": "string"}},
    "required": ["place"],
    "additionalProperties": False,
}
_INPUT_MAP = "{payload: {where: .place}}"
_PAIRING = "an input map needs an input schema that describes what the caller sends"


# A field ``_mapped_body`` leaves out of the request body.
_OMIT = object()


def _maps_manifest() -> Manifest:
    return Manifest.model_validate(_MAPS_MANIFEST)


def _mapped_body(name: str, **over: Any) -> dict[str, Any]:
    body = _create_body(
        name,
        "payload_echo",
        fixed_kwargs={"tag": "t1"},
        input_schema=_PLACE_SCHEMA,
        input_map=_INPUT_MAP,
        output_map="ascii_upcase",
    )
    body.update(over)
    return {key: value for key, value in body.items() if value is not _OMIT}


async def _create_mapped(name: str, **over: Any) -> None:
    resp = await router.create_preset(json_request("POST", "/api/presets", body=_mapped_body(name, **over)))
    assert resp.status_code == 200, response_error(resp)


async def _save(name: str, body: dict[str, Any]):
    return await router.save_version(json_request("POST", f"/api/presets/{name}/versions", name=name, body=body))


@pytest.mark.usefixtures("as_the_platform")
def test_create_with_maps_binds_the_mapped_tool_and_answers_them(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_mapped_body("m")))
            assert resp.status_code == 200, response_error(resp)
            data = response_data(resp)
            assert (data["input_map"], data["output_map"]) == (_INPUT_MAP, "ascii_upcase")

            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "XY:NONE:T1"
            active = await instance.app.presets.store.get_active_body("m")
            assert (active.input_map, active.output_map) == (_INPUT_MAP, "ascii_upcase")
            detail = response_data(await router.get_preset(json_request("GET", "/api/presets/m", name="m")))
            assert (detail["input_map"], detail["output_map"]) == (_INPUT_MAP, "ascii_upcase")
            rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
            assert [(r["input_map"], r["output_map"]) for r in rows] == [(_INPUT_MAP, "ascii_upcase")]

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_a_mapped_preset_needs_no_input_schema_support_from_its_base(versioning_pg, emit):
    # ``echo`` registers no input-schema support: the input map builds its whole argument object.
    text_schema = {
        "type": "object",
        "properties": {"words": {"type": "string"}},
        "required": ["words"],
        "additionalProperties": False,
    }
    body = _create_body("m", "echo", input_schema=text_schema, input_map="{text: .words}")

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            draft = {key: value for key, value in body.items() if key != "description"}
            assert response_data(await _validate(draft)) == {"valid": True, "error": None}
            resp = await router.create_preset(json_request("POST", "/api/presets", body=body))
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("m", {"words": "hi"}) == "hi"
            resp = await _save("m", {"input_schema": text_schema, "input_map": "{text: (.words + .words)}"})
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("m", {"words": "hi"}) == "hihi"
            resp = await _save("m", {"input_map": None})
            assert resp.status_code == 400
            assert response_error(resp) == (
                "preset 'm' cannot bind: base tool 'echo' does not accept a preset input_schema "
                "(no PresetInputSchemaSupport is registered for it)"
            )

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_create_takes_a_map_as_a_templated_text_object(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_mapped_body("m", output_map={"content": "ascii_downcase"}))
            )
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["output_map"]["content"] == "ascii_downcase"
            assert await instance.app.tools.run_tool("m", {"place": "XY"}) == "xy:none:t1"

    asyncio.run(run())


def test_create_answers_with_a_templated_text_schema_as_its_object(versioning_pg, emit):
    content = json.dumps({"type": "object", "properties": {"v": {"type": "string"}}})

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body=_mapped_body("m", output_map="{v: .}", output_schema={"content": content}),
                )
            )
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["output_schema"]["content"] == content
            detail = response_data(await router.get_preset(json_request("GET", "/api/presets/m", name="m")))
            assert detail["output_schema"]["content"] == content

    asyncio.run(run())


@pytest.mark.parametrize("field", ["input_map", "output_map"])
def test_a_map_that_is_neither_text_nor_a_templated_text_is_a_400_naming_the_field(versioning_pg, emit, field):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_mapped_body("m", **{field: 5}))
            )
            assert resp.status_code == 400
            assert response_error(resp) == f"'{field}' must be a jq program string or a stored-body reference"
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


def test_create_refuses_an_input_map_without_an_input_schema(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_mapped_body("m", input_schema=_OMIT))
            )
            assert resp.status_code == 400
            assert response_error(resp) == _PAIRING
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

    asyncio.run(run())


@pytest.mark.parametrize("field", ["input_map", "output_map"])
def test_create_refuses_a_map_that_does_not_compile(versioning_pg, emit, field):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(
                json_request("POST", "/api/presets", body=_mapped_body("m", **{field: "{"}))
            )
            assert resp.status_code == 400
            assert response_error(resp).startswith(f"{field} is refused: ")
            assert non_boot_documents(versioning_pg) == []

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_carries_clears_and_sets_the_maps(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            store = instance.app.presets.store
            await _create_mapped("m")

            resp = await _save("m", {"description": "d2"})
            assert resp.status_code == 200, response_error(resp)
            active = await store.get_active_body("m")
            assert (active.input_map, active.output_map) == (_INPUT_MAP, "ascii_upcase")
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "XY:NONE:T1"

            resp = await _save("m", {"output_map": None})
            assert resp.status_code == 200, response_error(resp)
            active = await store.get_active_body("m")
            assert (active.input_map, active.output_map) == (_INPUT_MAP, None)
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "xy:None:t1"

            resp = await _save(
                "m", {"input_map": "{payload: {where: (.place + .place)}}", "output_map": "ascii_upcase"}
            )
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "XYXY:NONE:T1"
            assert (await store.get_preset("m")).active_version == 4

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_judges_a_map_against_the_carried_input_schema(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            await _create_mapped("m", input_map=_OMIT, output_map=_OMIT)

            # The input schema carries forward, so the new input map pairs with it.
            resp = await _save("m", {"input_map": _INPUT_MAP})
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "xy:None:t1"

            # Clearing the schema under the carried input map is the pairing refusal; nothing is saved.
            resp = await _save("m", {"input_schema": None})
            assert resp.status_code == 400
            assert response_error(resp) == _PAIRING
            assert (await instance.app.presets.store.get_preset("m")).active_version == 2

    asyncio.run(run())


def test_save_version_refuses_a_map_that_does_not_compile(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            await _create_mapped("m")
            resp = await _save("m", {"output_map": "{"})
            assert resp.status_code == 400
            assert response_error(resp).startswith("output_map is refused: ")
            assert (await instance.app.presets.store.get_preset("m")).active_version == 1

    asyncio.run(run())


def test_save_version_refuses_a_map_over_the_compiled_cache_bound_as_bad_input(versioning_pg, emit, monkeypatch):
    # A pool whose worker starts with a 64 KiB compiled cache stands in for the process's own.
    monkeypatch.setenv("JQ_COMPILED_CACHE_BYTES", "65536")
    reset_all_settings()
    pool = ComputePool(1)
    pool.start()
    monkeypatch.setattr(jq_util, "compute_pool", lambda: pool)

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            await _create_mapped("m")
            resp = await _save("m", {"output_map": '"' + "x" * 4096 + '"'})
            assert resp.status_code == 400
            assert response_error(resp).startswith("output_map is refused: jq program takes about ")
            assert "over JQ_COMPILED_CACHE_BYTES=65536" in response_error(resp)
            assert (await instance.app.presets.store.get_preset("m")).active_version == 1

    try:
        asyncio.run(run())
    finally:
        pool.stop()


def test_the_save_version_emptiness_refusal_names_the_maps(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            await _create_mapped("m")
            resp = await _save("m", {})
            assert resp.status_code == 400
            assert response_error(resp) == (
                "body must provide at least one of 'fixed_kwargs', 'extensions', 'output_schema', "
                "'input_schema', 'input_map', 'output_map', 'description', 'state_binding', "
                "'conversions'"
            )

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_rollback_restores_the_target_versions_maps(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            await _create_mapped("m")
            assert (await _save("m", {"output_map": None})).status_code == 200
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "xy:None:t1"

            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/m/rollback", name="m", body={"version": 1})
            )
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("m", {"place": "xy"}) == "XY:NONE:T1"

    asyncio.run(run())


def test_each_dry_run_judges_the_maps(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            draft = {key: value for key, value in _mapped_body("newm").items() if key != "description"}
            assert response_data(await _validate(draft)) == {"valid": True, "error": None}
            unpaired = {key: value for key, value in draft.items() if key != "input_schema"}
            assert response_data(await _validate(unpaired)) == {"valid": False, "error": _PAIRING}

            await _create_mapped("m")
            assert response_data(await _validate_version("m", {"output_map": "ascii_downcase"})) == {
                "valid": True,
                "error": None,
            }
            # The input map carries forward, so clearing the schema is the pairing verdict.
            assert response_data(await _validate_version("m", {"input_schema": None})) == {
                "valid": False,
                "error": _PAIRING,
            }
            verdict = response_data(await _validate_version("m", {"output_map": "{"}))
            assert verdict["valid"] is False
            assert verdict["error"].startswith("output_map is refused: ")
            assert non_boot_documents(versioning_pg)[0]["name"] == "m"
            assert len(non_boot_documents(versioning_pg)) == 1

    asyncio.run(run())


def test_a_preset_restore_refuses_an_input_map_without_an_input_schema(versioning_pg, emit, monkeypatch) -> None:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    unpaired = {
        "base_tool": "payload_echo",
        "description": "d",
        "fixed_kwargs": {"tag": "t1"},
        "input_map": _INPUT_MAP,
    }
    payload = _restore_payload((9041, "probe-unpaired", unpaired))

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            report = await import_versioned_documents(payload)
            assert report.errors == [f"preset 'probe-unpaired': {_PAIRING}"]
            assert report.skipped == 1

    asyncio.run(run())


# -- an input schema the preset's extensions cannot present ------------------------


_PRESENTABLE_SCHEMA = {
    "type": "object",
    "properties": {"where": {"type": "string", "minLength": 2}, "n": {"type": "integer", "default": 3}},
    "required": ["where"],
    "additionalProperties": False,
}
_OPEN_SCHEMA = {key: value for key, value in _PRESENTABLE_SCHEMA.items() if key != "additionalProperties"}
_UNPRESENTABLE = [
    (_OPEN_SCHEMA, 'the schema must set "additionalProperties": false'),
    (
        {"type": "object", "properties": {"first-name": {"type": "string"}}, "additionalProperties": False},
        "property name 'first-name' is not a valid parameter name",
    ),
    (
        {"type": "object", "properties": {"where": {"$ref": "#/$defs/place"}}, "additionalProperties": False},
        "property 'where' holds a $ref",
    ),
    (
        {
            "type": "object",
            "properties": {"where": {"type": "string"}},
            "anyOf": [{"required": ["where"]}],
            "additionalProperties": False,
        },
        "the schema root keyword 'anyOf' cannot be presented as named arguments",
    ),
]
_UNPRESENTABLE_PREFIX = "input_schema cannot be presented to the preset's extensions: "


def _branched_body(name: str, input_schema: dict[str, Any], **over: Any) -> dict[str, Any]:
    body = _create_body(
        name, "payload_echo", fixed_kwargs={"tag": "t1"}, input_schema=input_schema, extensions=[["exta"]]
    )
    body.update(over)
    return body


@pytest.mark.parametrize(("schema", "reason"), _UNPRESENTABLE)
def test_create_refuses_an_input_schema_its_extensions_cannot_present(versioning_pg, emit, schema, reason):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            resp = await router.create_preset(json_request("POST", "/api/presets", body=_branched_body("b", schema)))
            assert resp.status_code == 400
            assert response_error(resp) == _UNPRESENTABLE_PREFIX + reason
            assert non_boot_documents(versioning_pg) == []
            assert emit == []

            verdict = response_data(await _validate(_branched_body("b", schema)))
            assert verdict == {"valid": False, "error": _UNPRESENTABLE_PREFIX + reason}

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_an_open_input_schema_without_extensions_still_creates(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            body = _branched_body("open", _OPEN_SCHEMA)
            del body["extensions"]
            resp = await router.create_preset(json_request("POST", "/api/presets", body=body))
            assert resp.status_code == 200, response_error(resp)
            assert await instance.app.tools.run_tool("open", {"where": "xy"}) == "xy:3:t1"

    asyncio.run(run())


def test_save_version_refuses_extensions_over_an_input_schema_they_cannot_present(versioning_pg, emit):
    reason = _UNPRESENTABLE_PREFIX + _UNPRESENTABLE[0][1]

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            closed = _branched_body("b", _PRESENTABLE_SCHEMA)
            del closed["extensions"]
            assert (await router.create_preset(json_request("POST", "/api/presets", body=closed))).status_code == 200

            resp = await _save("b", {"extensions": [["exta"]], "input_schema": _OPEN_SCHEMA})
            assert resp.status_code == 400
            assert response_error(resp) == reason
            assert response_data(
                await _validate_version("b", {"extensions": [["exta"]], "input_schema": _OPEN_SCHEMA})
            ) == {
                "valid": False,
                "error": reason,
            }

            # The same refusal when the open schema is the one carried forward.
            assert (await _save("b", {"input_schema": _OPEN_SCHEMA})).status_code == 200
            resp = await _save("b", {"extensions": [["exta"]]})
            assert resp.status_code == 400
            assert response_error(resp) == reason
            assert response_data(await _validate_version("b", {"extensions": [["exta"]]})) == {
                "valid": False,
                "error": reason,
            }
            assert (await instance.app.presets.store.get_preset("b")).active_version == 2

    asyncio.run(run())


def test_rollback_refuses_a_version_whose_input_schema_its_extensions_cannot_present(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_maps_manifest()):
            store = instance.app.presets.store
            body = _branched_body("b", _OPEN_SCHEMA)
            del body["extensions"]
            assert (await router.create_preset(json_request("POST", "/api/presets", body=body))).status_code == 200
            # A version written past the doors (as a restored history holds one), then the active one re-pointed.
            await store.save_version("b", extensions=[["exta"]])
            await store.rollback("b", 1)

            resp = await router.rollback_preset(
                json_request("POST", "/api/presets/b/rollback", name="b", body={"version": 2})
            )
            assert resp.status_code == 400
            assert response_error(resp) == _UNPRESENTABLE_PREFIX + _UNPRESENTABLE[0][1]
            assert (await store.get_preset("b")).active_version == 1

    asyncio.run(run())


def test_a_preset_restore_refuses_extensions_over_an_input_schema_they_cannot_present(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    body = {
        "base_tool": "payload_echo",
        "description": "d",
        "fixed_kwargs": {"tag": "t1"},
        "input_schema": _OPEN_SCHEMA,
        "extensions": [["exta"]],
    }
    payload = _restore_payload((9051, "probe-open", body))

    async def run():
        async with instance.app.app_context(_maps_manifest()):
            report = await import_versioned_documents(payload)
            assert report.errors == [f"preset 'probe-open': {_UNPRESENTABLE_PREFIX}{_UNPRESENTABLE[0][1]}"]
            assert report.skipped == 1

    asyncio.run(run())


# -- the conversions of the caller's files -----------------------------------------


_PDF_TO_TEXT = {"from_format": "application/pdf", "to_format": "text/plain"}
_PDF_TO_CSV = {"from_format": "application/pdf", "to_format": "text/csv"}
_TWO_LINES_REFUSED = "application/pdf is converted by two lines: a place has one line per from-format"


@pytest.mark.usefixtures("as_the_platform")
def test_the_conversions_of_a_body_are_stored_carried_and_cleared(versioning_pg, emit):
    async def active() -> list[Any]:
        detail = await router.get_preset(json_request("GET", "/api/presets/p", name="p"))
        return response_data(detail)["conversions"]

    async def run():
        async with instance.app.app_context(_manifest()):
            body = _create_body("p", "weather", conversions=[_PDF_TO_TEXT])
            resp = await router.create_preset(json_request("POST", "/api/presets", body=body))
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["conversions"] == [_PDF_TO_TEXT]
            for carried in ({"description": "new"}, {"description": "newer", "conversions": None}):
                assert (await _save("p", carried)).status_code == 200
                assert await active() == [_PDF_TO_TEXT]
            assert (await _save("p", {"conversions": []})).status_code == 200
            assert await active() == []

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
@pytest.mark.parametrize(
    ("conversions", "refusal"),
    [
        ([_PDF_TO_TEXT, _PDF_TO_CSV], _TWO_LINES_REFUSED),
        (
            [{"from_format": "text/plain", "to_format": "text/plain"}],
            "invalid preset body: conversions.0.to_format: Value error, the two formats are the same",
        ),
        ({}, "invalid preset body: conversions: Input should be a valid list"),
    ],
)
def test_a_wrong_line_is_refused_at_every_write_and_dry_run(versioning_pg, emit, conversions, refusal):
    async def run():
        async with instance.app.app_context(_manifest()):
            await router.create_preset(json_request("POST", "/api/presets", body=_create_body("p", "weather")))
            draft = _create_body("q", "weather", conversions=conversions)
            for resp in (
                await router.create_preset(json_request("POST", "/api/presets", body=draft)),
                await _save("p", {"conversions": conversions}),
            ):
                assert (resp.status_code, response_error(resp)) == (400, refusal)
            for resp in (await _validate(draft), await _validate_version("p", {"conversions": conversions})):
                assert response_data(resp) == {"valid": False, "error": refusal}

    asyncio.run(run())


def test_a_restore_refuses_a_preset_with_two_lines_of_one_from_format_and_restores_the_next(
    versioning_pg, emit, monkeypatch
) -> None:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    body = {"base_tool": "weather", "description": "d"}
    payload = _restore_payload(
        (9061, "twice", {**body, "conversions": [_PDF_TO_TEXT, _PDF_TO_CSV]}),
        (9062, "once", {**body, "conversions": [_PDF_TO_TEXT]}),
    )

    async def run():
        async with instance.app.app_context(_manifest()):
            report = await import_versioned_documents(payload)
            assert report.errors == [f"preset 'twice': {_TWO_LINES_REFUSED}"]
            assert report.skipped == 1
            restored = await instance.app.presets.store.get_active_body("once")
            assert restored.model_dump()["conversions"] == [_PDF_TO_TEXT]
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("twice")

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_an_export_and_a_restore_on_an_empty_server_keep_every_version_s_lines(versioning_pg, emit, monkeypatch):
    from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents

    serve_backup_over(versioning_pg, monkeypatch)
    # No conversion is declared for the pair.
    undeclared = {"from_format": "application/x-acme", "to_format": "image/x-acme"}
    lines = [[_PDF_TO_TEXT], [undeclared, _PDF_TO_TEXT]]

    async def run():
        async with instance.app.app_context(_manifest()):
            await _create_versioned("p", conversions=lines[0])
            saved = await _save("p", {"conversions": lines[1]})
            assert saved.status_code == 200, response_error(saved)
            store = instance.app.presets.store
            second = await store.get_active_body("p")

            archive = await export_versioned_documents()
            versioning_pg.documents.clear()
            versioning_pg.versions.clear()
            report = await import_versioned_documents(archive)

            assert report.errors == []
            assert (await store.get_preset("p")).active_version == 2
            assert await store.get_active_body("p") == second
            assert [version.body["conversions"] for version in await store.list_versions("p")] == lines

    asyncio.run(run())
