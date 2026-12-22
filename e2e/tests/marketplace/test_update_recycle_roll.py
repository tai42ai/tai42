"""A marketplace install and update that move a recycle-class key roll every supervised worker to ready.

The lambda fixture registers the recycle-class key ``LAMBDA_POOL_URL_ENV``; the pi fixture's
mcp-server item reads it through a required ``!ENV`` marker, so pi's install and its update
each write that key's value as install-time env. The operation changes the plugins directory
and the install store under the exclusive fleet key, then rolls the fleet with the key held
shared: every worker the roll restarts verifies its plugin environments at boot and comes back
ready, the writer recycles itself after replying, and the respawned workers read the new value.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.catalog_seed import forge_pi_wheel, seed_pi_listing
from tai42_e2e.fixture_catalog import (
    LAMBDA_PACKAGE,
    LAMBDA_POOL_URL_ENV,
    LAMBDA_REF,
    PI_PACKAGE,
    PI_REF,
    PI_V1_VERSION,
    PI_V2_VERSION,
)
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.pkgsource import FixturePackageIndex
from tai42_e2e.stack import TaiStack
from tai42_e2e.worker_lives import census_lives

from ._market_support import FIXTURE_INDEX_LEG, MarketInstaller, probe_pool_url, wait_every_worker_respawned

# The stack's drain budget: an epoch retire waits this long on a lease of the retired
# generation before it force-closes it.
_DRAIN_BUDGET_S = 90

pytestmark = [
    FIXTURE_INDEX_LEG,
    pytest.mark.needs(
        "kind:marketplace_store",
        "kind:backend",
        "helper:registry",
        "helper:package-index",
        "setting:MARKETPLACE_URL",
        "mutable",
        "store:redis",
        "process",
        "topology:supervised",
        f"setting:TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS={_DRAIN_BUDGET_S}",
        "setting:TAI_BUS_APPLY_TIMEOUT=330",
    ),
]


def _assert_rolled_every_target(receipt: dict[str, Any]) -> None:
    """The operation's roll ran to its end: every backend recycled for the moved key, the writer self-deferred."""
    reload = receipt["reload"]
    roll = reload["recycle"]
    assert roll is not None, reload
    assert roll["recycle_stopped"] is None, roll
    backend_rows = [row for row in roll["recycle"] if row["kind"] == "backend"]
    assert backend_rows, roll
    assert all(row["status"] == "recycled" for row in backend_rows), roll
    assert all(row["keys"] == [LAMBDA_POOL_URL_ENV] for row in backend_rows), roll
    assert [row["kind"] for row in roll["recycle"] if row["status"] == "self-deferred"] == ["serve"], roll
    assert reload["awaiting_respawn"] == [], reload


@pytest.mark.timeout(900)
@pytest.mark.needs("setting:TAI_PLUGINS_DIR")
async def test_an_update_moving_a_recycle_class_key_rolls_every_supervised_worker_to_ready(
    marketplace_supervised_stack: TaiStack,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    market_installer: MarketInstaller,
    uniq: Callable[[str], str],
    tmp_path: Path,
) -> None:
    stack = marketplace_supervised_stack
    api = stack.api()
    await seed_pi_listing(
        marketplace_service,
        package_index,
        (forge_pi_wheel(PI_V1_VERSION, tmp_path), forge_pi_wheel(PI_V2_VERSION, tmp_path)),
    )

    # Lambda registers the key in every worker; its value is unset, so nothing is rolled.
    await market_installer.install(stack, LAMBDA_REF, LAMBDA_PACKAGE, timeout=300)

    # Pi's install writes the recycle-class value: the install rolls the fleet after its changes.
    first = f"redis://{uniq('pool').lower()}"
    before = census_lives(stack)
    installed = await market_installer.install(
        stack, PI_REF, PI_PACKAGE, version=PI_V1_VERSION, env={LAMBDA_POOL_URL_ENV: first}, timeout=330
    )
    _assert_rolled_every_target(installed)
    await wait_every_worker_respawned(stack, before)
    assert await probe_pool_url(stack) == first

    # The update moves the value again: its roll also brings every worker back ready.
    new = f"redis://{uniq('pool').lower()}"
    before = census_lives(stack)
    updated = await api.post(
        "/api/marketplace/update",
        json={"ref": PI_REF, "version": PI_V2_VERSION, "env": {LAMBDA_POOL_URL_ENV: new}},
        timeout=330.0,
    )
    _assert_rolled_every_target(updated)
    await wait_every_worker_respawned(stack, before)
    assert (await installed_refs(stack.api()))[PI_REF]["version"] == PI_V2_VERSION

    # The respawned workers bound the new value at boot: nothing awaits on the next reload, and
    # it answers in its own time — no worker's retire waits a drain budget on a publish.
    started = time.monotonic()
    report = await api.post("/api/fleet/reload-config", json={"targets": None})
    elapsed = time.monotonic() - started
    assert elapsed < _DRAIN_BUDGET_S / 3, f"the fleet reload took {elapsed:.1f} s: {report}"
    assert report["ok"] is True, report
    assert all(row["payload"]["awaiting_respawn"] == [] for row in report["results"]), report
    assert await probe_pool_url(stack) == new

    for ref in (PI_REF, LAMBDA_REF):
        await api.post("/api/marketplace/uninstall", json={"ref": ref})
    assert not {PI_REF, LAMBDA_REF} & set(await installed_refs(stack.api()))
