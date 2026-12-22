"""A provider on the kit's seam that holds its computes in memory, for the tests of the seam itself."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.sandbox import PreparedEnvironmentRef, ProviderCapabilities, SandboxDisk, SandboxSessionSpec

from tai42_kit.sandbox import (
    ClaimRenewal,
    ListedCompute,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDispatchSettings,
)
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import ReachPolicy


class BareSandbox(ManagedSandbox):
    """A provider of the acts every provider has, and no other: each default of the seam stands."""

    def __init__(self, objects: Sequence[ProviderObject] = ()) -> None:
        super().__init__()
        self.objects: list[ProviderObject] = list(objects)
        self.acts: list[tuple[str, object]] = []

    def dispatch_settings(self) -> SandboxDispatchSettings:
        return SandboxDispatchSettings()

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        raise NotImplementedError

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        raise NotImplementedError

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        self.acts.append(("destroy", provider_ref["id"]))
        standing = [
            obj for obj in self.objects if not (isinstance(obj, ListedCompute) and obj.provider_ref == provider_ref)
        ]
        ended = len(standing) < len(self.objects)
        self.objects = standing
        return ended

    async def _list_objects(self) -> list[ProviderObject]:
        return list(self.objects)

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        self.acts.append(("apply reach", reach))
        return []


class DeclaringSandbox(BareSandbox):
    """A provider that declares ``declared`` and removes a disk."""

    declared = ProviderCapabilities()

    async def capabilities(self) -> ProviderCapabilities:
        return self.declared

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        self.acts.append(("remove disk", (workspace_key, disk)))


def seam_spec(**overrides: object) -> SandboxSessionSpec:
    """A spec of a persistent session on an image."""
    return SandboxSessionSpec.model_validate(
        {
            "image": "img:1",
            "workspace_key": "ws-1",
            "durability": "persistent",
            "ttl_seconds": 300,
            "home_path": "/home/user",
            **overrides,
        }
    )


def prepared_spec() -> SandboxSessionSpec:
    """A spec naming a prepared environment."""
    ref = PreparedEnvironmentRef(cache_key="sha256:abc")
    return seam_spec(image=None, prepared_environment=ref)


def listed(compute_id: str, *, key: str = "ws-1", row_id: str | None = None) -> ListedCompute:
    """A persistent compute as a listing names it."""
    return ListedCompute(workspace_key=key, durability="persistent", row_id=row_id, provider_ref={"id": compute_id})
