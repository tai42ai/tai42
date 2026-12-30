"""A stack given the accounts provider signs people in through it first, and keeps its own providers and routers."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e import StackResources
from tai42_e2e.manifests import (
    build_access_controlled_doors_stack,
    build_accounts_stack,
    build_bridge_stack,
    build_stripe_stack,
)
from tai42_e2e.manifests.neutral_accounts import with_accounts_sign_in
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.topology import StackConfig, Topology
from tai42_e2e.variants import Variants, resolve_variants

from ._resources_support import never_booted_resources, with_unserved_medium_stubs

pytestmark = pytest.mark.needs("no-stack")

_VARIANTS = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))


@pytest.mark.parametrize(
    "build", [build_access_controlled_doors_stack, build_accounts_stack, build_bridge_stack, build_stripe_stack]
)
def test_a_stack_a_member_shares_on_resolves_their_session_before_its_keys(
    tmp_path: Path, build: Callable[[StackResources, Variants], StackConfig]
) -> None:
    config = build(with_unserved_medium_stubs(never_booted_resources(storage_root=str(tmp_path))), _VARIANTS)
    assert json.loads(config.env["ACCESS_CONTROL_AUTH_PROVIDERS"]) == ["accounts-postgres", "redis"]
    assert {"tai42_identity_redis", "tai42_accounts_postgres"} <= {*config.manifest["lifecycle_modules"]}
    assert "tai42_accounts_postgres.routes_login" in config.manifest["routers_modules"]


def test_a_router_the_stack_already_mounts_is_listed_once_and_the_given_stack_is_left_as_it_is() -> None:
    base = StackConfig(
        name="base",
        topology=Topology.REPLICAS,
        manifest={
            "lifecycle_modules": ["tai42_identity_redis"],
            "routers_modules": ["tai42_skeleton.routers.principals", "tai42_skeleton.routers.storage"],
        },
        env={"ACCESS_CONTROL_AUTH_PROVIDERS": '["redis"]'},
        auth=True,
    )
    signed_in = with_accounts_sign_in(base)
    routers = signed_in.manifest["routers_modules"]
    assert routers[:2] == ["tai42_skeleton.routers.principals", "tai42_skeleton.routers.storage"]
    assert len(routers) == len({*routers})
    assert base.manifest["lifecycle_modules"] == ["tai42_identity_redis"]
    assert base.env == {"ACCESS_CONTROL_AUTH_PROVIDERS": '["redis"]'}
