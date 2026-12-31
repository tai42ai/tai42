"""Test helper: drive a reload for a GIVEN manifest through the real build-aside +
swap path.

Drives the ``build_and_swap_epoch`` primitive handed that manifest and an env —
so the build-aside-on-failure and swap-on-success contracts are exercised —
but with a sentinel serving app in place of a real ``http_app`` (the unit reload tests
assert the registry surface, not the ASGI dispatch).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.manifest import Manifest


class _SentinelServingApp:
    async def __call__(self, scope, receive, send) -> None:  # pragma: no cover
        raise AssertionError("the unit reload helper's sentinel serving app is never dispatched")


async def reload_with(app: Any, manifest: Manifest, env: Mapping[str, str] | None = None) -> Epoch:
    """Rebuild a fresh epoch under ``manifest`` and the proposed ``env`` and swap it in, or
    discard it and re-raise on a failed build (the live epoch keeps serving untouched)."""

    async def _rebuild(epoch: Epoch, manifest: Manifest) -> None:
        epoch.core = app._build_serving_core()
        await app.lifecycle.reload_registries(manifest)

    async def _build_serving_app(epoch: Epoch):
        return _SentinelServingApp()

    return await epoch_mod.build_and_swap_epoch(
        env or {},
        rebuild=_rebuild,
        build_serving_app=_build_serving_app,
        ownership=DeploymentOwnership(),
        read_manifest=lambda: manifest,
    )
