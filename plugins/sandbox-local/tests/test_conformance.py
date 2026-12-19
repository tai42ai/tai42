"""The kit sandbox conformance suite, run against a ``LocalSandbox`` on the stand-in tools of :mod:`fake_host`.

Each item of the suite is its own test, on a sandbox of its own. The network items probe a session's reach
by real dials from inside its namespaces, so they run where the host makes those namespaces; here the
config gives no network probe and the suite leaves them out. A session's ``PATH`` starts with the stand-in
tools, so a command reading its directory, its temporary directory or its processes' ``/proc`` reads the session's.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import SANDBOX_CONFORMANCE_ITEMS, SandboxConformanceConfig, SandboxConformanceItem
from tai42_kit.sandbox.conformance_harness import EnvironmentTemplate

from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.testing import session_objects_reader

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

# A host process's command line is built of arguments of this size, each under the kernel's bound on one argument.
_HOST_ARGUMENT_BYTES = 100_000
_HOST_ARGUMENTS_PER_PROCESS = 4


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


def _conformance_config(local_root: Path) -> SandboxConformanceConfig:
    return SandboxConformanceConfig(
        image="host",
        make_peer=LocalSandbox,
        describe=session_objects_reader(local_root),
        redis_url=_LEDGER_URL,
        supports=_SUPPORTS,
        reject_specs=(_cap_reject_spec(),),
        check_persistent_survives=True,
        environment_template=_ENVIRONMENT_TEMPLATE,
    )


@pytest.mark.parametrize("item", SANDBOX_CONFORMANCE_ITEMS, ids=lambda item: item.name)
async def test_local_sandbox_passes_kit_conformance_item(
    item: SandboxConformanceItem, sandbox: LocalSandbox, local_root: Path, stand_in_path: str
) -> None:
    line = await item.run(sandbox, _conformance_config(local_root))
    assert line in (None, f"{item.name} left out: the config gives no network probe")


@pytest.fixture
def host_command_lines_past_the_output_bound(sandbox: LocalSandbox) -> Iterator[None]:
    """Processes outside every session whose command lines together pass the sandbox's exec output bound."""
    bound = sandbox.sandbox_settings().exec_output_max_bytes
    argument = "x" * _HOST_ARGUMENT_BYTES
    per_process = [argument] * _HOST_ARGUMENTS_PER_PROCESS
    count = bound // (_HOST_ARGUMENT_BYTES * _HOST_ARGUMENTS_PER_PROCESS) + 1
    with contextlib.ExitStack() as running:
        for _ in range(count):
            # Each ends at the end of its stdin, which its exit closes.
            running.enter_context(
                subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdin.read()", *per_process], stdin=subprocess.PIPE
                )
            )
        yield


async def test_the_credential_channels_item_reads_the_session_processes_alone(
    host_command_lines_past_the_output_bound: None, sandbox: LocalSandbox, local_root: Path, stand_in_path: str
) -> None:
    [item] = [item for item in SANDBOX_CONFORMANCE_ITEMS if item.name == "check_credential_channels_are_invisible"]
    assert await item.run(sandbox, _conformance_config(local_root)) is None
