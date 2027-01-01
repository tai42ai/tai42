"""A manifest that names nothing and a generation rebuild that registers nothing, for epoch builds."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.manifest import Manifest

if TYPE_CHECKING:
    from tai42_skeleton.app.epoch import Epoch


def empty_manifest() -> Manifest:
    """The manifest of a build whose test needs no component: it names none."""
    return Manifest.model_validate({})


async def no_rebuild(epoch: Epoch, _manifest: Manifest) -> None:
    """Install a fresh serving core on the new generation and register nothing into it."""
    from tai42_skeleton.app import instance

    epoch.core = instance.app._build_serving_core()
