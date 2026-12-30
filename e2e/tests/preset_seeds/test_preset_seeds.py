"""Declared preset seeds over the REAL versioned store on a running stack: a boot makes
a seed a LIVE callable preset in the SAME epoch, a re-boot is idempotent, the seed's own
preset is left untouched even when the declared body changes, another preset under the
seed's name gives it up and is freed by a rename, and a store-OFF profile skips visibly
while booting healthy.

The seed-lifecycle legs each boot their OWN store-backed / store-off stack through
``fresh_stack`` so a leg owns its seed's global version history. Reloads are driven
through the env-write door (``POST /api/config/env``); an empty body re-applies the
current seed, a variant flip re-declares a changed body."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.manifests import build_seams_seed_off_stack, build_seams_seed_stack
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("process", "setting:fixture-seams")

_SEED = "e2e_seed_probe"


async def _active_body(stack: TaiStack) -> dict:
    return await stack.api().get(f"/api/presets/{_SEED}")


async def _versions(stack: TaiStack) -> list[dict]:
    return await stack.api().get(f"/api/presets/{_SEED}/versions")


async def _reload_env(stack: TaiStack, env: dict[str, str]) -> None:
    """Drive a reload through the env-write door — an empty ``env`` re-applies the seed,
    a variant flip ships a drifted body — then wait past the reload gate on a probe."""
    await stack.api().post("/api/config/env", json={"env": env})
    async with stack.mcp() as mcp:
        await mcp.call_tool("e2e_worker_info")


@pytest.mark.needs("kind:versioning", "probe-tools")
async def test_seed_is_live_callable_in_first_boot_epoch(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    stack = fresh_stack(build_seams_seed_stack)
    # FIRST-BOOT PIN: call the seed BEFORE any reload — a boot alone must make it a live
    # callable preset resolvable in the same epoch, returning its baked payload.
    async with stack.mcp() as mcp:
        assert _SEED in await mcp.tool_names()
        result = await mcp.call_tool(_SEED)
    value = result.data if result.data is not None else result.structured_content
    assert value == "seeded-base", value

    body = await _active_body(stack)
    assert body["base_tool"] == "e2e_echo"
    assert body["active_version"] == 1
    versions = await _versions(stack)
    assert len(versions) == 1

    # A re-boot re-runs the applier over the present seed — a pure no-op, no new version.
    await _reload_env(stack, {})
    assert len(await _versions(stack)) == 1


@pytest.mark.needs("kind:versioning", "probe-tools")
async def test_content_change_leaves_present_preset_untouched(fresh_stack: Callable[..., TaiStack]) -> None:
    stack = fresh_stack(build_seams_seed_stack)
    assert (await _active_body(stack))["fixed_kwargs"]["payload"] == "seeded-base"

    # Flip the seed variant and reload: the re-imported module re-declares a CHANGED body.
    # The preset this seed wrote stands under its name, so the applier leaves it untouched.
    await _reload_env(stack, {"E2E_SEED_VARIANT": "upgraded"})

    versions = await _versions(stack)
    assert len(versions) == 1
    assert (await _active_body(stack))["fixed_kwargs"]["payload"] == "seeded-base"


@pytest.mark.needs("kind:versioning", "probe-tools")
async def test_operator_edit_survives_reboot(fresh_stack: Callable[..., TaiStack]) -> None:
    stack = fresh_stack(build_seams_seed_stack)
    # An operator saves a new version.
    await stack.api().post(f"/api/presets/{_SEED}/versions", json={"fixed_kwargs": {"payload": "operator"}})
    assert len(await _versions(stack)) == 2

    # A re-boot leaves the present preset untouched — no new version, the active body still
    # the operator's.
    await _reload_env(stack, {})
    versions_after = await _versions(stack)
    assert len(versions_after) == 2
    assert (await _active_body(stack))["fixed_kwargs"]["payload"] == "operator"


@pytest.mark.needs("kind:versioning", "probe-tools")
async def test_another_preset_gives_the_seed_its_name_and_is_freed_by_a_rename(
    fresh_stack: Callable[..., TaiStack], uniq: Callable[[str], str]
) -> None:
    stack = fresh_stack(build_seams_seed_stack)
    api = stack.api()
    # The seed's preset is deleted and a person makes their own under the freed name.
    await api.delete(f"/api/presets/{_SEED}")
    await api.post(
        "/api/presets",
        json={
            "name": _SEED,
            "base_tool": "e2e_echo",
            "description": "a preset under the seed's name",
            "fixed_kwargs": {"payload": "own"},
        },
    )

    await _reload_env(stack, {})

    # The seed's preset is live under its name; the other stands under its displaced key, unbound.
    assert (await _active_body(stack))["fixed_kwargs"]["payload"] == "seeded-base"
    displaced_key = f"{_SEED}~1"
    displaced = await api.get(f"/api/presets/{displaced_key}")
    assert displaced["conflicted"] is True
    assert displaced["conflicted_reason"] == f"its name {_SEED!r} is taken"
    assert displaced["displaced_from"] == _SEED
    async with stack.mcp() as mcp:
        assert displaced_key not in await mcp.tool_names()

    new_name = uniq("freed")
    await api.post(f"/api/presets/{displaced_key}/rename", json={"new_name": new_name})

    freed = await api.get(f"/api/presets/{new_name}")
    assert freed["conflicted"] is False
    assert freed["displaced_from"] is None
    await api.get(f"/api/presets/{displaced_key}", expect=404)
    async with stack.mcp() as mcp:
        for name, payload in ((new_name, "own"), (_SEED, "seeded-base")):
            result = await mcp.call_tool(name)
            assert (result.data if result.data is not None else result.structured_content) == payload


async def test_store_off_visible_skip_boots_healthy(fresh_stack: Callable[..., TaiStack]) -> None:
    # The versioned store OFF: the applier must skip the seed VISIBLY and create nothing,
    # and the stack still boots healthy (the fixture returning is that health).
    stack = fresh_stack(build_seams_seed_off_stack)
    async with stack.mcp() as mcp:
        assert _SEED not in await mcp.tool_names()
    # A store-off presets list is 200-empty — the seed was never created.
    listing: list[Any] = await stack.api().get("/api/presets")
    assert all(row.get("name") != _SEED for row in listing), listing
    # The skip is VISIBLE in the serve log, naming the seed and the OFF store.
    log = stack.process("serve").log_tail(lines=4000)
    assert _SEED in log, log
    assert "not configured" in log, "the seed skip line must name the unconfigured store"
