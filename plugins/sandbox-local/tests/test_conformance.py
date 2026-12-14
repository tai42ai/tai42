"""The kit sandbox conformance suite, run against a REAL ``LocalSandbox``.

Unlike a container provider (whose conformance needs a live engine and is an
e2e-only leg), the direct/host provider needs no external dependency — a host
subprocess is always available — so this runs as a normal local gate. Every spec
the suite builds pins ``network="egress"`` (the only tier this provider accepts),
and the provider-appropriate reject case is an unenforceable cap.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import SecretStr
from tai42_contract.sandbox import ProviderCapabilities, SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance
from tai42_kit.sandbox.ledger import SessionRow

import tai42_sandbox_local

# The verbs this provider answers with the refusal of a verb it lacks.
_REFUSED_VERBS = frozenset({"list_dir", "directory_transfer"})

# What this provider's capabilities offer: the one tier and isolation of a bare host process, and a session's env.
_SUPPORTS = ProviderCapabilities(tiers=frozenset({"egress"}), isolation=frozenset({"none"}), create_env=True)

# The ledger is the in-process Redis every sandbox of a test is given; nothing dials this address.
_LEDGER_URL = "redis://ledger.test:6379/0"


def _session_objects_reader(root: Path) -> Callable[[SessionRow], Awaitable[str]]:
    """The host's account of a session's objects: its key's compute directories and records, its disk and sidecar.

    A session's processes are host processes, whose records the suite's process-list reader
    already covers.
    """

    async def describe(row: SessionRow) -> str:
        key = row.workspace_key
        control = root / ".tai-sandbox"
        computes = sorted(path for path in control.glob(f"{key}.*") if path.is_dir())
        places = [*computes, *([root / key] if (root / key).is_dir() else [])]
        if not places:
            raise AssertionError(f"the host shows no object for workspace {key}")
        listing = [str(path) for place in places for path in [place, *sorted(place.rglob("*"))]]
        files = [*(compute / "compute.json" for compute in computes), control / f"{key}.json"]
        return "\n".join([*listing, *(path.read_text(encoding="utf-8") for path in files if path.is_file())])

    return describe


def _cap_reject_spec() -> SandboxSessionSpec:
    """A spec this provider must reject: a resource cap it cannot enforce. Pinned to
    ``network="egress"`` so only the cap — never the network tier — is the cause."""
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
    sandbox: tai42_sandbox_local.LocalSandbox, local_root: Path
) -> None:
    config = SandboxConformanceConfig(
        image="host",
        make_peer=tai42_sandbox_local.LocalSandbox,
        describe=_session_objects_reader(local_root),
        redis_url=_LEDGER_URL,
        supports=_SUPPORTS,
        reject_specs=(_cap_reject_spec(),),
        refused_verbs=_REFUSED_VERBS,
        # This provider supports persistent workspaces via its writable root, so the
        # persistent-survives-reap case runs (it is NOT listed as a reject).
        check_persistent_survives=True,
    )
    await run_sandbox_conformance(sandbox, config)
