"""The provider seam: the runtime I/O a provider implements, and the objects its listing names.

The kit decides every case around these primitives; a primitive decides none. A
``provider_ref`` is the provider's own JSON, written at the create and kept in the session's row:
it alone names a compute to the primitives that act on one, on any worker.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import JsonValue
from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxDisk,
    SandboxDurability,
    SandboxError,
    SandboxIsolation,
    SandboxResourceReading,
    SandboxSessionSpec,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox.claims import ClaimRenewal

if TYPE_CHECKING:
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.network import ReachPolicy
    from tai42_kit.sandbox.session import ManagedSandboxSession

type ProviderRef = dict[str, JsonValue]


@dataclass(frozen=True)
class ListedCompute:
    """A compute that still stands, coming up or running, as its provider lists it.

    ``row_id`` is the row id the object carries, ``None`` where it carries none. One with a
    ``removal_failure`` no longer stands: the listing met it fallen and could not remove it.
    """

    workspace_key: str
    durability: SandboxDurability
    row_id: str | None
    provider_ref: ProviderRef
    removal_failure: SandboxError | None = None


@dataclass(frozen=True)
class ListedEnvironment:
    """A prepared environment's object, or one still being prepared, as its provider lists it.

    One with a ``removal_failure`` is the compute of a preparation that no longer stands: the
    listing met it fallen and could not remove it.
    """

    cache_key: str
    removal_failure: SandboxError | None = None


type ProviderObject = ListedCompute | ListedEnvironment


@dataclass(frozen=True)
class ReadyEnvironment:
    """What a provider's prepare made, as its environment's row keeps it for each create on it.

    ``mount`` is the absolute path a session finds the environment at, ``None`` where nothing is mounted;
    ``provider_ref`` is the provider's own JSON, read by that provider alone.
    """

    mount: str | None
    provider_ref: ProviderRef


class SandboxDiskGoneError(SandboxError):
    """A durable disk a compute was to come up over does not stand, or its removal is under way; nothing was made."""

    def __init__(self, disk: SandboxDisk, *, removing: bool = False) -> None:
        """Build the failure for ``disk``; ``removing`` where its removal is under way."""
        super().__init__(f"the {disk} disk is being removed" if removing else f"the {disk} disk does not stand")
        self.disk: SandboxDisk = disk


class ProviderPrimitives(ABC):
    """What a provider implements of :class:`~tai42_kit.sandbox.base.ManagedSandbox`.

    The acts every provider has are abstract. Each other one defaults to the refusal naming the
    verb and the provider, so a provider implements what its :meth:`capabilities` declare.

    A primitive that raises has removed what it half-made, the durable disks kept. The primitives
    that end or remove an object are idempotent: one another worker ended or removed is the act done.
    """

    async def capabilities(self) -> ProviderCapabilities:
        """The facets this provider offers; none unless the provider declares them."""
        return ProviderCapabilities()

    def _effective_caps(self, spec: SandboxSessionSpec) -> tuple[float | None, int | None]:
        """The cpu and memory caps a session of ``spec`` runs under: the spec's, unless the provider has defaults."""
        return spec.cpu, spec.memory_mb

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:  # noqa: ARG002 - an overrider reads what disks the spec asks for; the default readies none
        """Ready what the disks of the persistent ``spec`` need before any is made, refusing what it cannot honour.

        Nothing unless the provider has some.
        """
        return

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:  # noqa: ARG002 - which disk an overrider looks for; the default refuses for every one
        """Whether the durable ``disk`` of ``workspace_key`` stands; reads none of its content.

        A disk whose removal is under way raises :class:`SandboxDiskGoneError`: it can be neither
        come up over nor made again until it is gone.
        """
        raise SandboxVerbNotSupportedError("the disks of a persistent session", type(self).__name__)

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:  # noqa: ARG002 - the disk an overrider makes and its create's spec; the default makes none
        """Make the durable ``disk`` of ``workspace_key``; ``False`` where it found another create made it first.

        ``spec`` is the persistent spec of the create the disk is made for.
        """
        raise SandboxVerbNotSupportedError("the disks of a persistent session", type(self).__name__)

    @abstractmethod
    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        """Bring up the compute of ``row``'s session from ``spec``, with nothing run in it, and return its ref.

        ``environment`` is the prepared environment ``spec`` names, as its prepare made it.

        The object carries the kit's markers (:class:`~tai42_kit.sandbox.markers.ComputeMarkers`),
        ``way_host_addresses`` among them. It makes no durable disk: a persistent ``spec`` comes up
        over the key's disks, and one that does not stand raises :class:`SandboxDiskGoneError`
        before anything is made. A facet it cannot honour raises ``SandboxSpecRejectedError``, never
        a silent downgrade.

        ``renew`` renews the caller's claim and raises once the claim is no longer the caller's; it
        is called as the primitive waits, and first where a compute stands under the key's name,
        before that compute is removed or taken over. Such a compute is removed where it holds no
        durable disk, and taken over where it is the holder of the key's disks.
        """

    async def _materialise_environment(
        self,
        provider_ref: ProviderRef,  # noqa: ARG002 - the compute an overrider works in; the default has no work in it
        spec: SandboxSessionSpec,  # noqa: ARG002 - the session's spec, for an overrider's work; the default has none
        environment: ReadyEnvironment | None,  # noqa: ARG002 - what an overrider puts in place; the default puts nothing
        renew: ClaimRenewal,  # noqa: ARG002 - an overrider calls it as its work waits; the default waits for nothing
    ) -> None:
        """Do the provider's own work in the compute before it serves the session; none unless it has some.

        ``environment`` is the prepared environment ``spec`` names, as its prepare made it.

        ``renew`` renews the caller's claim and raises once the claim is no longer the caller's; it is
        called as the work waits.
        """
        return

    async def _describe_compute(
        self,
        provider_ref: ProviderRef,  # noqa: ARG002 - the compute an overrider reads; the default reports no reading of any
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        """The cpu and the memory the compute runs with, each its value or the reason it is not reported."""
        unreported = SandboxResourceReading(reason=f"{type(self).__name__} does not report it")
        return unreported, unreported

    @abstractmethod
    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        """End the compute and every exec in it, its durable disks kept; return whether this call ended it."""

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:  # noqa: ARG002 - which disk an overrider removes; the default refuses for every one
        """Remove the durable ``disk`` of ``workspace_key``; one already gone is removed."""
        raise SandboxVerbNotSupportedError("remove_workspace", type(self).__name__)

    @abstractmethod
    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        """The runtime session of the compute ``provider_ref`` names, ``row`` holding its session's spec less its env.

        It is built on any worker, at every act, from these alone.
        """

    @abstractmethod
    async def _list_objects(self) -> list[ProviderObject]:
        """Every compute that still stands and every environment object carrying the kit's markers, and nothing else.

        Never a kept disk. A compute that no longer stands is the provider's own leftover: removed
        as the listing reads it, logged at warning where this call removed it, and not listed. One
        whose removal fails is listed with its ``removal_failure``, the listing going on over the others.
        """

    @abstractmethod
    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        """Write ``reach`` to every running session's compute, each with its own way-host addresses kept.

        Returns the row id each compute that did not take it carries; raises only where it wrote
        nothing, having found an object it would write to unreadable.
        """

    async def _prepare_environment(
        self,
        definition: PreparedEnvironment,  # noqa: ARG002 - what an overrider prepares; the default prepares nothing
        cache_key: str,  # noqa: ARG002 - the name an overrider prepares under; the default makes no object to name
        renew: ClaimRenewal,  # noqa: ARG002 - an overrider calls it as it waits; the default refuses at once
        *,
        isolation: SandboxIsolation,  # noqa: ARG002 - the floor an overrider prepares at; the default runs nothing
    ) -> ReadyEnvironment:
        """Prepare ``definition`` under the name of ``cache_key`` and return what a create on it needs.

        ``renew`` renews the caller's claim on the key and raises once the claim is no longer the
        caller's; it is called as the preparation waits.

        ``isolation`` is the operator policy's isolation floor, the level of a preparation, which has
        no session's spec to name one.
        """
        raise SandboxVerbNotSupportedError("prepare_environment", type(self).__name__)

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:  # noqa: ARG002 - the object an overrider looks for; the default refuses, having made none
        """Whether the object a create on ``environment`` needs, as the prepare of ``cache_key`` made it, still stands.

        Reads the object's presence and none of its content.
        """
        raise SandboxVerbNotSupportedError("the check of a prepared environment", type(self).__name__)

    async def _remove_environment(self, cache_key: str) -> None:  # noqa: ARG002 - the object an overrider removes; the default refuses, having made none
        """Remove the environment object this provider's prepare made for ``cache_key``, never one it did not make."""
        raise SandboxVerbNotSupportedError("the removal of a prepared environment", type(self).__name__)
