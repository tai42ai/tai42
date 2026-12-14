"""``ManagedSandbox`` — the kit chokepoint every provider call takes, written once.

A provider implements only its runtime I/O primitives (:mod:`~tai42_kit.sandbox.provider_seam`);
everything around them — the durable ledger and its claims (:mod:`~tai42_kit.sandbox.ledger`,
:mod:`~tai42_kit.sandbox.claims`), the verbs at the chokepoint and the session-create policy, the
kit session every consumer receives (:mod:`~tai42_kit.sandbox.kit_session`), the runtime sessions
this worker holds (:mod:`~tai42_kit.sandbox.held_sessions`), the create
(:mod:`~tai42_kit.sandbox.session_create`), the prepared environments
(:mod:`~tai42_kit.sandbox.prepared`) and the recovery (:mod:`~tai42_kit.sandbox.recovery`) — lives
in the kit, so every provider holds them identically and no provider carries a copy.

It lives in kit and not the skeleton because a provider may not import the skeleton, and not
the contract because the contract carries no logic.
"""

from __future__ import annotations

import asyncio
import uuid
from abc import abstractmethod
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import overload

from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    ProviderCapabilities,
    Sandbox,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxPolicy,
    SandboxRefusedError,
    SandboxResourceReading,
    SandboxSessionHasNoTtlError,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
    isolation_strength,
    network_openness,
)

from tai42_kit.sandbox import recovery, session_create
from tai42_kit.sandbox.claims import HOLD_WAIT_SECONDS, Hold, HoldKind, new_token, timeout_ms
from tai42_kit.sandbox.held_sessions import HeldSessions
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.key_acts import act_under_take
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import (
    LedgerClientFactory,
    LedgerStore,
    SessionLedger,
    SessionRow,
    TakeOutcome,
    TakeResult,
)
from tai42_kit.sandbox.markers import MARKER_SANDBOX
from tai42_kit.sandbox.prepared import PreparedEnvironments
from tai42_kit.sandbox.provider_seam import ListedCompute, ProviderPrimitives
from tai42_kit.sandbox.settings import SandboxDispatchSettings, SandboxSettings, sandbox_settings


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


class ManagedSandbox(ProviderPrimitives, Sandbox):
    """Sandbox provider base implementing the whole session lifecycle once.

    A provider implements the :class:`~tai42_kit.sandbox.provider_seam.ProviderPrimitives` and
    :meth:`dispatch_settings`, and ships a :class:`ManagedSandboxSession` subclass carrying its
    runtime I/O.

    On the worker that created it, this worker's held map keeps the kit session
    :meth:`create_session` returns, and :meth:`get_session` there returns that same object, until
    the session ends — the object-lifetime promise of :class:`Sandbox`.

    The held :class:`SandboxPolicy` is installed by the skeleton at registration via
    :meth:`bind_policy` (the kit cannot read ``CoreSettings``); ``create_session`` enforces it on
    EVERY create, before the provider primitive runs, for every consumer.
    """

    def __init__(
        self, *, ledger_client: LedgerClientFactory | None = None, settings: SandboxSettings | None = None
    ) -> None:
        """Bind the ledger; ``ledger_client`` and ``settings`` replace the kit's pooled client and settings."""
        self._sandbox_settings_override = settings
        self._store = LedgerStore(settings=self.sandbox_settings, client=ledger_client)
        self.session_ledger = SessionLedger(self._store)
        self.prepared_environments = PreparedEnvironments(self._store, self.session_ledger, now=lambda: self._now())
        self.held_sessions = HeldSessions()
        self._policy: SandboxPolicy | None = None

    def sandbox_settings(self) -> SandboxSettings:
        """The ``TAI_SANDBOX_`` settings in force."""
        return self._sandbox_settings_override if self._sandbox_settings_override is not None else sandbox_settings()

    # -- policy binding ------------------------------------------------------

    def bind_policy(self, policy: SandboxPolicy) -> None:
        """Install the resolved policy the create chokepoint enforces.

        Called by the skeleton at provider registration with the ONE policy it resolved from its
        settings. The kit consumes it and never resolves a policy of its own.
        """
        self._policy = policy

    def _require_policy(self) -> SandboxPolicy:
        if self._policy is None:
            # A programming error, not a spec rejection: the skeleton always binds a policy at
            # registration, so an unbound one is a wiring fault.
            raise RuntimeError(
                "no sandbox policy is bound: create_session cannot enforce the operator policy "
                "(the skeleton binds one at provider registration via bind_policy)"
            )
        return self._policy

    def _enforce_policy(
        self, spec: SandboxSessionSpec, policy: SandboxPolicy, capabilities: ProviderCapabilities
    ) -> SandboxSessionSpec:
        """Return the spec resolved against ``policy`` and the provider's ``capabilities``, or REJECT it loudly.

        The effective isolation is baked in and a fresh key given to an ephemeral spec that names
        none; the labels are the consumer's as given.
        """
        if network_openness(spec.network) > network_openness(policy.egress):
            raise SandboxSpecRejectedError(
                f"policy refused: network {spec.network!r} is looser than the egress ceiling {policy.egress!r}"
            )
        if spec.isolation is None:
            effective_isolation = policy.isolation
        else:
            if isolation_strength(spec.isolation) < isolation_strength(policy.isolation):
                raise SandboxSpecRejectedError(
                    f"policy refused: isolation {spec.isolation!r} is below the floor {policy.isolation!r}"
                )
            effective_isolation = spec.isolation
        if spec.durability == "persistent" and not policy.durable:
            raise SandboxSpecRejectedError(
                "policy refused: a persistent session was requested while durable workspaces are disabled"
            )
        reserved = sorted(key for key in spec.labels if key.startswith(MARKER_SANDBOX))
        if reserved:
            raise SandboxSpecRejectedError(
                f"policy refused: label keys {reserved} are in the reserved {MARKER_SANDBOX!r} namespace, "
                "which is kit-owned for the recovery and must not be supplied by a consumer"
            )
        if spec.network == "egress" and self.sandbox_settings().egress_allow and not capabilities.egress_allow_list:
            raise SandboxSpecRejectedError("this provider cannot enforce an egress allow-list")
        if spec.prepared_environment is not None and capabilities.environment is None:
            raise SandboxSpecRejectedError("provider cannot honor prepared_environment: it prepares no environment")
        workspace_key = spec.workspace_key if spec.workspace_key is not None else f"eph-{uuid.uuid4().hex}"
        return spec.model_copy(update={"workspace_key": workspace_key, "isolation": effective_isolation})

    # -- create --------------------------------------------------------------

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        """Create a session after enforcing the held policy — the kit session-create chokepoint.

        The create itself, the wake among it, is :func:`~tai42_kit.sandbox.session_create.create_session`.
        """
        effective = self._enforce_policy(spec, self._require_policy(), await self.capabilities())
        if effective.prepared_environment is not None:
            await self.prepared_environments.use_for_create(effective.prepared_environment)
        return await session_create.create_session(self, effective, spec)

    # -- reads ---------------------------------------------------------------

    async def get_session(self, session_id: str) -> KitSandboxSession:
        """The held session on the owning worker while its row is the running row it created; else a reader's handle.

        The row is read first: a held session whose row another worker ended is ended here.
        """
        row = await self.session_ledger.read_row(session_id)
        if row is None:
            await self.held_sessions.end(session_id)
            raise SandboxSessionNotFoundError(session_id)
        mine = await self.held_sessions.serving(row)
        if mine is not None:
            return mine
        return KitSandboxSession(sandbox=self, row=row, policy=self._require_policy())

    async def list_sessions(self) -> list[SandboxSessionInfo]:
        """An info snapshot of every row of the ledger."""
        rows = await self.session_ledger.list_rows()
        computes = await self._computes_by_row() if rows else {}
        return [await self._build_info(row, computes.get(row.id)) for row in rows]

    async def _computes_by_row(self) -> dict[str, ListedCompute]:
        """The computes that stand, by the row id each carries."""
        listed = await self._list_objects()
        return {obj.row_id: obj for obj in listed if isinstance(obj, ListedCompute) and obj.row_id is not None}

    async def session_info(self, session_id: str) -> SandboxSessionInfo:
        """The observable state of the row ``session_id``, and the provider's report of its compute where it stands."""
        row = await self.session_ledger.read_row(session_id)
        if row is None:
            raise SandboxSessionNotFoundError(session_id)
        return await self._build_info(row, (await self._computes_by_row()).get(row.id))

    async def _build_info(self, row: SessionRow, compute: ListedCompute | None) -> SandboxSessionInfo:
        if compute is None:
            cpu = memory = SandboxResourceReading(reason="no compute of the session stands")
        else:
            cpu, memory = await self._describe_compute(compute.provider_ref)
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
            expires_at=row.expires_at_datetime(),
            cpu=cpu,
            memory=memory,
            labels=dict(row.labels),
        )

    # -- the verbs on a row --------------------------------------------------

    async def touch_session(self, session: KitSandboxSession) -> None:
        """Refresh the row's ``expires_at`` by a write conditional on the row being the ``running`` row read.

        A row that is not ``running`` is the gone-session refusal; a reader's handle is refused, and
        a handle this worker holds whose row is no longer the running row it was built on is ended
        here and refused; a hold on the key is waited on, then the row read again.
        """
        while True:
            row = await self.session_ledger.read_row(session.id)
            if row is None or row.state != "running":
                raise SandboxSessionNotFoundError(session.id)
            if await self.held_sessions.serving(row) is not session:
                raise SandboxRefusedError(f"sandbox session {session.id} is not held by this worker")
            if row.ttl_seconds is None:
                raise SandboxSessionHasNoTtlError(session.id)
            expires_at = (self._now() + timedelta(seconds=row.ttl_seconds)).isoformat()
            answer = await self.session_ledger.refresh(row, state="running", name="expires_at", value=expires_at)
            if answer == "ok":
                return
            if answer == "wait":
                await asyncio.sleep(HOLD_WAIT_SECONDS)
                continue
            raise SandboxSessionNotFoundError(session.id)

    @overload
    async def _take_row(
        self, session_id: str, *, over: tuple[HoldKind, ...]
    ) -> tuple[SessionRow, TakeResult] | None: ...

    @overload
    async def _take_row(
        self, session_id: str, *, over: tuple[HoldKind, ...], when: Callable[[SessionRow], bool]
    ) -> tuple[SessionRow, TakeResult | None] | None: ...

    async def _take_row(
        self,
        session_id: str,
        *,
        over: tuple[HoldKind, ...],
        when: Callable[[SessionRow], bool] | None = None,
    ) -> tuple[SessionRow, TakeResult | None] | None:
        """Take row ``session_id``'s key over the holds ``over`` names, waiting on any other; ``None`` if gone.

        A row ``when`` refuses is returned untaken.
        """
        timeout = self.sandbox_settings().create_timeout_seconds
        while True:
            row = await self.session_ledger.read_row(session_id)
            if row is None:
                return None
            if when is not None and not when(row):
                return row, None
            hold = Hold(kind=HoldKind.ACT, token=new_token())
            taken = await self.session_ledger.take(
                row.workspace_key, hold, timeout_ms=timeout_ms(timeout), row=row, over=over
            )
            if taken.outcome is TakeOutcome.TAKEN:
                return row, taken
            if taken.outcome is TakeOutcome.HELD:
                await asyncio.sleep(HOLD_WAIT_SECONDS)

    async def _take_to_sleep(self, session_id: str) -> tuple[SessionRow, TakeResult] | None:
        """Take a ``running`` persistent row's key to sleep it; ``None`` on an ``asleep`` row, any other refused."""
        while True:
            found = await self._take_row(
                session_id, over=(), when=lambda row: row.state == "running" and row.durability == "persistent"
            )
            if found is None:
                raise SandboxSessionNotFoundError(session_id)
            row, taken = found
            if taken is not None:
                return row, taken
            if row.durability == "ephemeral":
                raise SandboxEphemeralSleepError(session_id)
            if row.state == "asleep":
                return None
            await asyncio.sleep(HOLD_WAIT_SECONDS)

    async def sleep_session(self, session_id: str) -> None:
        """Stop the session's compute under the key's hold and keep its disks; the row becomes ``asleep``.

        Idempotent on an ``asleep`` row; a ``creating`` row is waited on; a gone row and an
        ephemeral session are refused. A kill of the execs that raises after the compute stopped is
        raised once the row is ``asleep``.
        """
        found = await self._take_to_sleep(session_id)
        if found is None:
            return
        row, taken = found
        kill_failed: Exception | None = None

        async def _sleep() -> None:
            nonlocal kill_failed
            # The read of the held runtime ends a stale handle: it is the act's work, so a kill that raises aborts.
            await self.held_sessions.serving(row)
            await self._destroy_computes(row.workspace_key)
            # The compute stopped: the row is asleep whatever the kill of the execs found; its failure is raised after.
            try:
                await self.held_sessions.end(session_id)
            except Exception as failed:
                kill_failed = failed

        try:
            await act_under_take(
                self.session_ledger,
                row.workspace_key,
                taken,
                _sleep,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the sleep of {session_id}",
                row_id=row.id,
                mode="write",
                fields=lambda _: {"state": "asleep", "holder": None, "state_cause": "sleep", "state_detail": None},
            )
        except BaseException as exit_failed:
            if kill_failed is not None:
                exit_failed.add_note(f"the kill of the execs failed too: {kill_failed!r}")
            raise
        if kill_failed is not None:
            raise kill_failed

    async def destroy_session(self, session_id: str, remove_workspace: bool = True) -> None:
        """End the session's compute and every exec in it; with ``remove_workspace`` its disks go too.

        Idempotent on an already-gone session. The execs this worker's handle started are killed
        first and stay ended where the provider's destroy raises; the session then stays live
        and the error is the caller's.
        """
        found = await self._take_row(session_id, over=(HoldKind.CREATE,))
        if found is None:
            await self.held_sessions.end(session_id)
            return
        row, taken = found
        await self._destroy_under_take(
            row, taken, remove_workspace=remove_workspace, what=f"the destroy of {session_id}"
        )

    async def _destroy_under_take(
        self, row: SessionRow, taken: TakeResult, *, remove_workspace: bool, what: str
    ) -> None:
        """End ``row``'s session under ``taken`` — its execs, then its compute — and remove the row by the release.

        The kill of the execs is the act's work, so a kill that raises ends in the take's abort.
        """
        await act_under_take(
            self.session_ledger,
            row.workspace_key,
            taken,
            lambda: self.held_sessions.end_around(
                row, lambda _runtime: self._end_compute(row, remove_workspace=remove_workspace)
            ),
            timeout_seconds=self.sandbox_settings().create_timeout_seconds,
            what=what,
            row_id=row.id,
            mode="remove",
        )

    async def _end_compute(self, row: SessionRow, *, remove_workspace: bool) -> None:
        """End a row's compute; with ``remove_workspace`` a persistent row's disks go too.

        A provider that removes no disks refuses such a destroy before anything is ended.
        """
        removes_disks = remove_workspace and row.durability == "persistent"
        if removes_disks and type(self)._remove_disks is ProviderPrimitives._remove_disks:
            raise SandboxVerbNotSupportedError("remove_workspace", type(self).__name__)
        await self._destroy_computes(row.workspace_key)
        if removes_disks:
            await self._remove_disks(row.workspace_key)

    async def _destroy_computes(self, workspace_key: str) -> None:
        """Destroy every compute the listing names for ``workspace_key``, its disks kept."""
        for obj in await self._list_objects():
            if isinstance(obj, ListedCompute) and obj.workspace_key == workspace_key:
                await self._destroy_compute(obj.provider_ref)

    async def remove_workspace(self, workspace_key: str) -> None:
        """Remove the kept disks of a key no row holds, under the hold taken on the bare key."""
        timeout = self.sandbox_settings().create_timeout_seconds
        while True:
            hold = Hold(kind=HoldKind.ACT, token=new_token())
            taken = await self.session_ledger.take(
                workspace_key, hold, timeout_ms=timeout_ms(timeout), row=None, over=()
            )
            if taken.outcome is TakeOutcome.TAKEN:
                break
            if taken.outcome is TakeOutcome.ROW:
                row = await self.session_ledger.read_row(taken.replaced)
                if row is not None:
                    raise SandboxWorkspaceHeldBySessionError(workspace_key, row.id)
                continue
            await asyncio.sleep(HOLD_WAIT_SECONDS)
        await act_under_take(
            self.session_ledger,
            workspace_key,
            taken,
            lambda: self._remove_disks(workspace_key),
            timeout_seconds=timeout,
            what=f"the removal of workspace {workspace_key}",
            row_id="",
            mode="keep",
        )

    async def reap(self) -> list[str]:
        """End every session whose ``ttl_seconds`` is a number and whose ``expires_at`` passed, the disks kept.

        Each row is ended under the key's hold, taken whatever its owner on the condition the row
        still holds the state, holder and ``expires_at`` the reap read — a ``touch`` between keeps
        the row — so two workers' reaps never act twice. A session's own disk goes with its
        compute where the session is ephemeral; a persistent session's disks are kept.
        """
        now = self._now()
        expired = [
            row
            for row in await self.session_ledger.list_rows()
            if row.state != "creating"
            and row.ttl_seconds is not None
            and (expires_at := row.expires_at_datetime()) is not None
            and expires_at <= now
        ]
        return await act_on_each(
            expired,
            self._reap_row,
            label=lambda row: f"the reap of {row.id} on workspace {row.workspace_key}",
            what="sandbox reap",
        )

    async def _reap_row(self, row: SessionRow, reaped: list[str]) -> None:
        """End one expired ``row`` under a take on its read ``expires_at``; a take that does not take skips it."""
        timeout = self.sandbox_settings().create_timeout_seconds
        taken = await self.session_ledger.take(
            row.workspace_key,
            Hold(kind=HoldKind.ACT, token=new_token()),
            timeout_ms=timeout_ms(timeout),
            row=row,
            over=(),
            expires_at=row.expires_at,
            check_expires_at=True,
        )
        if taken.outcome is not TakeOutcome.TAKEN:
            return
        await self._destroy_under_take(row, taken, remove_workspace=False, what=f"the reap of {row.id}")
        reaped.append(row.id)

    async def recover_orphans(self) -> list[str]:
        """Reconcile the rows with the objects the provider lists (:mod:`~tai42_kit.sandbox.recovery`)."""
        return await recovery.recover_orphans(self)

    # -- prepared environments -------------------------------------------------

    async def prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Prepare ``environment`` once under its ``preparing`` claim and return its ref."""
        return await self.prepared_environments.prepare(self, environment)

    async def list_prepared_environments(self) -> list[PreparedEnvironmentRef]:
        """The prepared environments cached and ready."""
        return await self.prepared_environments.list_ready()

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
        """The provider's own settings group carrying the dispatch knobs."""

    @property
    def exec_default_timeout_seconds(self) -> float:
        """The provider's configured default for one short exec (``exec`` itself still requires a timeout)."""
        return self.dispatch_settings().exec_default_timeout_seconds

    @property
    def reap_interval_seconds(self) -> float:
        """The provider's configured reap sweep cadence."""
        return self.dispatch_settings().reap_interval_seconds
