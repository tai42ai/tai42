"""``ManagedSandbox`` — the kit chokepoint every provider call takes, written once.

A provider implements only its runtime I/O primitives (:mod:`~tai42_kit.sandbox.provider_seam`);
everything around them — the durable ledger and its claims (:mod:`~tai42_kit.sandbox.ledger`,
:mod:`~tai42_kit.sandbox.claims`), the verbs at the chokepoint and the session-create policy, the
kit session every consumer receives (:mod:`~tai42_kit.sandbox.kit_session`), the create's refusals
(:mod:`~tai42_kit.sandbox.create_checks`) against the reach in force
(:mod:`~tai42_kit.sandbox.reach_in_force`) and the create
(:mod:`~tai42_kit.sandbox.session_create`), the verbs on a created row
(:mod:`~tai42_kit.sandbox.session_lifecycle`), a persistent key's durable disks
(:mod:`~tai42_kit.sandbox.durable_disks`), the prepared environments
(:mod:`~tai42_kit.sandbox.prepared`) and the recovery (:mod:`~tai42_kit.sandbox.recovery`) — lives
in the kit, so every provider holds them identically and no provider carries a copy.

It lives in kit and not the skeleton because a provider may not import the skeleton, and not
the contract because the contract carries no logic.
"""

from __future__ import annotations

import contextlib
import logging
from abc import abstractmethod
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, final

from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    Sandbox,
    SandboxDisk,
    SandboxError,
    SandboxPolicy,
    SandboxResourceReading,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import durable_disks, recovery, session_create, session_lifecycle
from tai42_kit.sandbox.create_checks import (
    check_environment_offered,
    check_isolation_offered,
    check_offered,
    check_reach,
    resolve_spec,
    resolve_way_host_addresses,
)
from tai42_kit.sandbox.environment_ledger import EnvironmentLedger
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import LedgerClientFactory, LedgerStore, SessionLedger, SessionRow
from tai42_kit.sandbox.prepared import PreparedEnvironments
from tai42_kit.sandbox.provider_seam import ProviderPrimitives
from tai42_kit.sandbox.reach_in_force import reach_in_force
from tai42_kit.sandbox.settings import SandboxDispatchSettings, SandboxSettings, sandbox_settings
from tai42_kit.sandbox.verb_failures import failing_as_sandbox_error

if TYPE_CHECKING:
    from tai42_kit.sandbox.session import ManagedSandboxSession

logger = logging.getLogger(__name__)


def workspace_key_of(spec: SandboxSessionSpec) -> str:
    """The key of a policy-resolved spec, which the kit always sets."""
    if spec.workspace_key is None:
        raise SandboxError("a policy-resolved sandbox spec reached the provider with no workspace_key")
    return spec.workspace_key


def image_of(spec: SandboxSessionSpec) -> str:
    """The image of a spec reaching a provider that prepares no environment: the kit refuses it a spec naming one."""
    if spec.image is None:
        raise SandboxError("a sandbox spec reached the provider with no image")
    return spec.image


@contextlib.contextmanager
def _reaching_the_compute_of(row: SessionRow) -> Iterator[None]:
    """Raise a provider's failure to read the compute ``row`` records as one naming the row."""
    try:
        yield
    except Exception as error:
        raise SandboxError(f"the compute the row {row.id} records could not be reached: {error}") from error


class ManagedSandbox(ProviderPrimitives, Sandbox):
    """Sandbox provider base implementing the whole session lifecycle once.

    A provider implements the :class:`~tai42_kit.sandbox.provider_seam.ProviderPrimitives` and
    :meth:`dispatch_settings`, and ships a :class:`ManagedSandboxSession` subclass carrying its
    runtime I/O.

    Every verb raises a failure of its own as a :class:`SandboxError`, whatever a primitive or the
    ledger raised.

    The held :class:`SandboxPolicy` is installed by the skeleton at registration via
    :meth:`bind_policy` (the kit cannot read ``CoreSettings``); ``create_session`` enforces it on
    EVERY create, before the provider primitive runs, for every consumer, and
    ``prepare_environment`` refuses an isolation floor the provider does not reach, and an allow-list
    it cannot enforce, and hands the provider the floor otherwise.
    """

    def __init__(
        self, *, ledger_client: LedgerClientFactory | None = None, settings: SandboxSettings | None = None
    ) -> None:
        """Bind the ledger; ``ledger_client`` and ``settings`` replace the kit's pooled client and settings."""
        self._sandbox_settings_override = settings
        self._store = LedgerStore(settings=self.sandbox_settings, client=ledger_client)
        self.session_ledger = SessionLedger(self._store, now=lambda: self._now())
        self.environment_ledger = EnvironmentLedger(self._store, now=lambda: self._now())
        self.prepared_environments = PreparedEnvironments(
            self.environment_ledger, self.session_ledger, now=lambda: self._now()
        )
        self._policy: SandboxPolicy | None = None

    def sandbox_settings(self) -> SandboxSettings:
        """The ``TAI_SANDBOX_`` settings in force."""
        return self._sandbox_settings_override if self._sandbox_settings_override is not None else sandbox_settings()

    # -- policy binding ------------------------------------------------------

    def bind_policy(self, policy: SandboxPolicy) -> None:
        """Install the resolved policy the create chokepoint enforces and a prepare takes its isolation from.

        Called by the skeleton at provider registration with the ONE policy it resolved from its
        settings. The kit consumes it and never resolves a policy of its own.
        """
        self._policy = policy

    def _require_policy(self) -> SandboxPolicy:
        if self._policy is None:
            # A programming error, not a spec rejection: the skeleton always binds a policy at
            # registration, so an unbound one is a wiring fault.
            raise RuntimeError(
                "no sandbox policy is bound: the operator policy cannot be enforced "
                "(the skeleton binds one at provider registration via bind_policy)"
            )
        return self._policy

    # -- create --------------------------------------------------------------

    @failing_as_sandbox_error
    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        """Create a session the held policy and the provider's capabilities allow: the session-create chokepoint.

        The create itself, the wake among it, is :func:`~tai42_kit.sandbox.session_create.create_session`.
        """
        policy = self._require_policy()
        resolved = resolve_spec(spec, policy)
        reach = reach_in_force()
        cpu, memory_mb = self._effective_caps(resolved)
        await self.refuse_unheld_caps(cpu=cpu, memory_mb=memory_mb)
        check_offered(
            resolved,
            await self.capabilities(),
            egress_allow_list=reach.public_reach.is_list,
            internal_cidrs=bool(self.sandbox_settings().internal_cidrs),
        )
        check_reach(resolved, reach)
        way_host_addresses = await resolve_way_host_addresses(resolved)
        row = await session_create.create_session(self, resolved, way_host_addresses)
        return KitSandboxSession(sandbox=self, row=row, policy=policy)

    @failing_as_sandbox_error
    async def refuse_unheld_caps(self, *, cpu: float | None, memory_mb: int | None) -> None:
        """Refuse every cap given where the provider's capabilities offer none."""
        caps = [name for name, cap in (("cpu", cpu), ("memory_mb", memory_mb)) if cap is not None]
        if caps and not (await self.capabilities()).caps:
            raise SandboxSpecRejectedError(f"this provider does not enforce the resource caps {', '.join(caps)}")

    # -- reads ---------------------------------------------------------------

    async def read_session(self, session_id: str) -> SessionRow:
        """The row ``session_id``, or :class:`SandboxSessionNotFoundError`."""
        row = await self.session_ledger.read_row(session_id)
        if row is None:
            raise SandboxSessionNotFoundError(session_id)
        return row

    async def runtime_session(self, row: SessionRow) -> ManagedSandboxSession:
        """The runtime session of the compute the ``running`` ``row`` records."""
        if row.provider_ref is None:
            raise SandboxError(f"the running row {row.id} records no compute")
        with _reaching_the_compute_of(row):
            return await self._session(row.provider_ref, row)

    @failing_as_sandbox_error
    async def get_session(self, session_id: str) -> KitSandboxSession:
        """The handle of the row ``session_id``, read from the ledger alone, the same on any worker."""
        return KitSandboxSession(sandbox=self, row=await self.read_session(session_id), policy=self._require_policy())

    @failing_as_sandbox_error
    async def list_sessions(self) -> list[SandboxSessionInfo]:
        """An info snapshot of every row of the ledger."""
        return [await self._build_info(row) for row in await self.session_ledger.list_rows()]

    @failing_as_sandbox_error
    async def session_info(self, session_id: str) -> SandboxSessionInfo:
        """The observable state of the row ``session_id``, and the provider's report of its compute where it reads."""
        return await self._build_info(await self.read_session(session_id))

    async def _build_info(self, row: SessionRow) -> SandboxSessionInfo:
        cpu, memory = await self._read_compute_resources(row)
        return SandboxSessionInfo(
            id=row.id,
            image=row.image,
            cache_key=row.cache_key,
            workspace_key=row.workspace_key,
            workspace_path=row.workspace_path,
            durability=row.durability,
            state=row.state,
            state_cause=row.state_cause,
            state_detail=row.state_detail,
            created_at=datetime.fromisoformat(row.created_at),
            ttl_seconds=row.ttl_seconds,
            expires_at=row.expires_at_datetime(),
            cpu=cpu,
            memory=memory,
            labels=dict(row.labels),
        )

    async def _read_compute_resources(self, row: SessionRow) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        """The cpu and the memory of the compute ``row`` records, each ``null`` with the reason where none is read."""
        if row.state != "running":
            unread = SandboxResourceReading(reason="no compute of the session stands")
            return unread, unread
        if row.provider_ref is None:
            unread = SandboxResourceReading(reason=f"the running row {row.id} records no compute")
            return unread, unread
        try:
            return await self._describe_compute(row.provider_ref)
        except Exception as error:
            reason = f"the compute the row {row.id} records could not be read: {type(error).__name__}: {error}"
            logger.warning("%s", reason)
            unread = SandboxResourceReading(reason=reason)
            return unread, unread

    # -- the verbs on a row --------------------------------------------------

    @failing_as_sandbox_error
    async def touch_session(self, session_id: str) -> None:
        """Refresh the row's ``expires_at`` by its TTL."""
        await session_lifecycle.touch_session(self, session_id)

    @failing_as_sandbox_error
    async def sleep_session(self, session_id: str) -> None:
        """Stop the session's compute and keep its disks; the row becomes ``asleep``."""
        await session_lifecycle.sleep_session(self, session_id)

    @failing_as_sandbox_error
    async def destroy_session(self, session_id: str, remove_workspace: bool = True) -> None:
        """End the session's compute and every exec in it; with ``remove_workspace`` its disks go too."""
        await session_lifecycle.destroy_session(self, session_id, remove_workspace)

    @failing_as_sandbox_error
    async def remove_workspace(self, workspace_key: str) -> None:
        """Remove the kept disks of a key no row holds."""
        await session_lifecycle.remove_workspace(self, workspace_key)

    @failing_as_sandbox_error
    async def reap(self) -> list[str]:
        """Sleep or destroy, by its durability, every ``running`` session past its ``expires_at``; return their ids."""
        return await session_lifecycle.reap(self)

    @failing_as_sandbox_error
    async def recover_orphans(self) -> list[str]:
        """Reconcile the rows with the objects the provider lists (:mod:`~tai42_kit.sandbox.recovery`)."""
        return await recovery.recover_orphans(self)

    # -- durable disks ---------------------------------------------------------

    @final
    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        """Make the durable disks of ``workspace_key`` that do not stand (:mod:`~tai42_kit.sandbox.durable_disks`)."""
        await durable_disks.ensure_disks(self, workspace_key, spec)

    @final
    async def _remove_disks(self, workspace_key: str, disks: Iterable[SandboxDisk] = SANDBOX_DISKS) -> None:
        """Remove each of ``disks`` of ``workspace_key`` (:mod:`~tai42_kit.sandbox.durable_disks`)."""
        await durable_disks.remove_disks(self, workspace_key, disks)

    # -- prepared environments -------------------------------------------------

    @failing_as_sandbox_error
    async def prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Prepare ``environment`` once under its ``preparing`` claim and return its ref.

        A floor the provider does not reach, a definition its environment form does not honour, or one that fetches
        packages under an allow-list the provider cannot enforce, is refused before anything is written.
        """
        isolation = self._require_policy().isolation
        capabilities = await self.capabilities()
        if capabilities.environment is not None:
            check_isolation_offered(isolation, capabilities)
            check_environment_offered(environment, capabilities.environment)
        return await self.prepared_environments.prepare(
            self, environment, capabilities=capabilities, isolation=isolation
        )

    @failing_as_sandbox_error
    async def list_prepared_environments(self) -> list[PreparedEnvironmentRef]:
        """The prepared environments cached and ready."""
        return await self.prepared_environments.list_ready()

    @failing_as_sandbox_error
    async def remove_expired_prepared_environments(self) -> list[str]:
        """The retention: remove each environment past it that no row names."""
        return await self.prepared_environments.remove_expired(self)

    # -- clock ---------------------------------------------------------------

    def _now(self) -> datetime:
        """The current instant TTL bookkeeping is computed against; a seam a test drives."""
        return datetime.now(UTC)

    # -- dispatch settings ---------------------------------------------------

    @abstractmethod
    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The provider's own settings group carrying the dispatch knob."""

    @property
    def reap_interval_seconds(self) -> float:
        """The provider's configured reap sweep cadence."""
        return self.dispatch_settings().reap_interval_seconds
