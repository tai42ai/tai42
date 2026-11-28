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
from tai42_contract.sandbox import SandboxSession, SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, permissive_policy, run_sandbox_conformance

import tai42_sandbox_local

# The verbs this provider answers with the refusal of a verb it lacks.
_REFUSED_VERBS = frozenset(
    {"sleep_session", "remove_workspace", "list_dir", "directory_transfer", "prepare_environment"}
)


def _session_objects_reader(root: Path) -> Callable[[SandboxSession], Awaitable[str]]:
    """The host's account of a session's objects: its key's compute directories and records, its disk and sidecar.

    A session's processes are host processes, whose records the suite's process-list reader
    already covers.
    """

    async def describe(session: SandboxSession) -> str:
        key = (await session.info()).workspace_key
        control = root / ".tai-sandbox"
        computes = sorted(path for path in control.glob(f"{key}.*") if path.is_dir())
        places = [*computes, *([root / key] if (root / key).is_dir() else [])]
        if not places:
            raise AssertionError(f"the host shows no object for workspace {key}")
        listing = [str(path) for place in places for path in [place, *sorted(place.rglob("*"))]]
        files = [*(compute / "compute.json" for compute in computes), control / f"{key}.json"]
        return "\n".join([*listing, *(path.read_text(encoding="utf-8") for path in files if path.is_file())])

    return describe


def _peer() -> tai42_sandbox_local.LocalSandbox:
    peer = tai42_sandbox_local.LocalSandbox()
    peer.bind_policy(permissive_policy())
    return peer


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
        ttl_seconds=300,
        env={"IGNORED": SecretStr("x")},
    )


async def test_local_sandbox_passes_kit_conformance(
    sandbox: tai42_sandbox_local.LocalSandbox, local_root: Path
) -> None:
    config = SandboxConformanceConfig(
        image="host",
        make_peer=_peer,
        describe_session_objects=_session_objects_reader(local_root),
        reject_specs=(_cap_reject_spec(),),
        refused_verbs=_REFUSED_VERBS,
        # This provider supports persistent workspaces via its writable root, so the
        # persistent-survives-reap case runs (it is NOT listed as a reject).
        check_persistent_survives=True,
    )
    await run_sandbox_conformance(sandbox, config)
