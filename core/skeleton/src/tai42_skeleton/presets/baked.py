"""What a preset chain bakes for its base: the value of one argument as the run of the base gets it."""

from __future__ import annotations

from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.secrets import unwrap_secrets
from tai42_kit.db import component_store_configured

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.presets.secret_refs import resolve_secret_refs


async def baked_closest_to_base(candidate_body: PresetBody | None, argument: str, base: str) -> object | None:
    """The value of ``argument`` baked closest to ``base`` along a preset chain from ``candidate_body``, or ``None``.

    A preset bakes an argument as a hidden constant an outer preset cannot override, so the bake closest to the base
    is the one the run gets. A preset built over an extension branch is followed to the tool the branch was produced
    from: a branch bakes nothing. A reference to an environment variable is given as the variable's value; one the run
    could not resolve raises ``ValueError``.
    """
    from tai42_skeleton.app import instance

    baked: object | None = None
    body = candidate_body
    while body is not None:
        if argument in body.fixed_kwargs:
            baked = body.fixed_kwargs[argument]
        parent = instance.app.tools.base_of(body.base_tool)
        if parent == base or not component_store_configured(SKELETON_COMPONENT):
            break
        try:
            body = await instance.app.presets.store.get_active_body(parent)
        except PresetNotFoundError:
            break
    return unwrap_secrets(resolve_secret_refs({argument: baked})[argument])


__all__ = ["baked_closest_to_base"]
