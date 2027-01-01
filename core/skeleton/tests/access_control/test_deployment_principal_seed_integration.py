"""A REAL Postgres exercise of the boot seed of the deployment's own principal: concurrent boots create one row.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio

import pytest

from tai42_skeleton.access_control import principal_lifecycle, role_surface, roles
from tai42_skeleton.access_control.deployment import DEPLOYMENT_CREATED_BY, DEPLOYMENT_PRINCIPAL

from ..ownership._acts_world import ActsWorld, acts_world, column

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


async def test_concurrent_boot_seeds_create_one_deployment_principal(acts_world: ActsWorld) -> None:
    await role_surface.seed_default_roles()

    created = await asyncio.gather(
        *(principal_lifecycle.seed_deployment_principal(roles.EDITOR_ROLE) for _ in range(4))
    )

    assert sorted(created) == [False, False, False, True]
    assert (
        await column(
            "SELECT count(*) || '/' || min(kind) || '/' || min(created_by) FROM access_control_principals "
            "WHERE user_id = %s",
            DEPLOYMENT_PRINCIPAL,
        )
        == f"1/deployment/{DEPLOYMENT_CREATED_BY}"
    )
    assert await roles.principal_roles([DEPLOYMENT_PRINCIPAL]) == {DEPLOYMENT_PRINCIPAL: roles.EDITOR_ROLE}
