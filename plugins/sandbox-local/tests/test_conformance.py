"""The kit sandbox conformance suite, run against a ``LocalSandbox`` on the stand-in tools of :mod:`fake_host`.

The network items probe a session's reach by real dials from inside its namespaces, so they run where
the host makes those namespaces; here the suite's other items run. A session's ``PATH`` starts with the
stand-in tools, so a command reading its directory or its temporary directory reads the session's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance
from tai42_kit.sandbox.conformance_harness import EnvironmentTemplate
from tai42_kit.sandbox.ledger import SessionRow

from tai42_sandbox_local.provider import LocalSandbox

# What this provider's capabilities offer: the three tiers and their reach, isolation none, a session's env and
# a directory environment.
_SUPPORTS = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    egress_allow_list=True,
    internal_cidrs=True,
    isolation=frozenset({"none"}),
    create_env=True,
    environment=SandboxEnvironmentCapability(form="directory"),
)

# A package per list, each installed by the stand-in ``pip`` or ``npm`` as a command of its name.
_ENVIRONMENT_TEMPLATE = EnvironmentTemplate(
    definition=PreparedEnvironment(
        base_image="host",
        packages=PreparedEnvironmentPackages(pip=["conf-pip-tool"], npm=["conf-npm-tool"]),
        home_path="/home/user",
    ),
    probes=(("conf-pip-tool",), ("conf-npm-tool",)),
)

# The ledger is the in-process Redis every sandbox of a test is given; nothing dials this address.
_LEDGER_URL = "redis://ledger.test:6379/0"


def _session_objects_reader(root: Path) -> Callable[[SessionRow], Awaitable[str]]:
    """The host's account of a session's objects: its key's compute directories with their records, and its disks.

    A session's processes are host processes, whose records the suite's process-list reader
    already covers.
    """

    async def describe(row: SessionRow) -> str:
        key = row.workspace_key
        computes = sorted(path for path in (root / ".tai-sandbox").glob(f"{key}.*") if path.is_dir())
        disks = sorted(path for path in root.glob(f"tai-sbx.{key}.*") if path.is_dir())
        if not computes:
            raise AssertionError(f"the host shows no compute for workspace {key}")
        listing = [str(path) for place in [*computes, *disks] for path in [place, *sorted(place.rglob("*"))]]
        records = [compute / "compute.json" for compute in computes]
        return "\n".join([*listing, *(path.read_text(encoding="utf-8") for path in records if path.is_file())])

    return describe


def _cap_reject_spec() -> SandboxSessionSpec:
    """A spec this provider must reject: a resource cap it cannot enforce, on a tier it offers."""
    return SandboxSessionSpec(
        image="host",
        workspace_key="conf-cap",
        durability="ephemeral",
        network="egress",
        cpu=1.0,
        memory_mb=256,
        home_path="/home/user",
        ttl_seconds=300,
        env={"IGNORED": SecretStr("x")},
    )


async def test_local_sandbox_passes_kit_conformance(
    sandbox: LocalSandbox, local_root: Path, stand_in_path: str
) -> None:
    config = SandboxConformanceConfig(
        image="host",
        make_peer=LocalSandbox,
        describe=_session_objects_reader(local_root),
        redis_url=_LEDGER_URL,
        supports=_SUPPORTS,
        reject_specs=(_cap_reject_spec(),),
        check_persistent_survives=True,
        environment_template=_ENVIRONMENT_TEMPLATE,
    )
    await run_sandbox_conformance(sandbox, config)
