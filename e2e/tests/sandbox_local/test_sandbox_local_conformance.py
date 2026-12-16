"""The kit sandbox conformance suite against the local provider on this host, its network items among it.

Each item of the suite is its own test and drives a :class:`~tai42_sandbox_local.provider.LocalSandbox`
whose sessions are real namespaces: each tier's reach probed by real dials from inside a session, the
allow-list and its reload reaching a running namespace through its holder's door, a session's own way
hosts kept through a reload, the prepared environment's package on ``PATH``, and the refusals of a cap
and of an isolation the provider does not give.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages
from tai42_kit.sandbox import (
    SANDBOX_CONFORMANCE_ITEMS,
    EnvironmentTemplate,
    SandboxConformanceConfig,
    SandboxConformanceItem,
)
from tai42_sandbox_local.testing import session_objects_reader

from ._support import SESSION_HOME, Coordinates, LocalSandbox, session_spec

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

# One package the directory form installs with ``pip``, found by its command.
_ENVIRONMENT_TEMPLATE = EnvironmentTemplate(
    definition=PreparedEnvironment(
        base_image="host", packages=PreparedEnvironmentPackages(pip=["wheel"]), home_path=SESSION_HOME
    ),
    probes=(("wheel", "version"),),
)


@pytest.mark.parametrize("item", SANDBOX_CONFORMANCE_ITEMS, ids=lambda item: item.name)
async def test_local_sandbox_conformance_item(
    item: SandboxConformanceItem, sandbox: LocalSandbox, local_root: Path, coordinates: Coordinates
) -> None:
    ledger_url = sandbox.sandbox_settings().redis_url
    assert ledger_url is not None, "the provider's ledger names no Redis"
    config = SandboxConformanceConfig(
        image="host",
        make_peer=LocalSandbox,
        describe=session_objects_reader(local_root),
        redis_url=ledger_url,
        supports=await sandbox.capabilities(),
        reject_specs=(
            session_spec("conf-reject-cap", network="egress", cpu=1.0, memory_mb=256),
            session_spec("conf-reject-container", network="egress", isolation="container"),
        ),
        network_probe=coordinates.network_probe(),
        environment_template=_ENVIRONMENT_TEMPLATE,
    )
    assert await item.run(sandbox, config) is None
