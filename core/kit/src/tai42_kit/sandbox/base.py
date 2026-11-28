"""``ManagedSandbox`` — the kit chokepoint every provider call takes, written once.

A provider implements only its runtime I/O primitives; everything around them — the durable
ledger and its claims (:mod:`~tai42_kit.sandbox.ledger`, :mod:`~tai42_kit.sandbox.claims`), the
verbs at the chokepoint and the session-create policy, the kit session every consumer receives
(:mod:`~tai42_kit.sandbox.kit_session`), the runtime sessions this worker holds
(:mod:`~tai42_kit.sandbox.held_sessions`), the prepared environments
(:mod:`~tai42_kit.sandbox.prepared`) and the recovery (:mod:`~tai42_kit.sandbox.recovery`) —
lives in the kit, so every provider holds them identically and no provider carries a copy.

It lives in kit and not the skeleton because a provider may not import the skeleton, and not
the contract because the contract carries no logic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from abc import abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import overload

from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    Sandbox,
    SandboxDurability,
    SandboxNetwork,
    SandboxPolicy,
    SandboxResourceReading,
    SandboxSessionHasNoTtlError,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxSessionNotHeldError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldError,
    isolation_strength,
    network_openness,
)

from tai42_kit.sandbox import recovery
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
from tai42_kit.sandbox.prepared import PreparedEnvironments
from tai42_kit.sandbox.session import ManagedSandboxSession
from tai42_kit.sandbox.settings import SandboxDispatchSettings, SandboxSettings, sandbox_settings
from tai42_kit.sandbox.uncancellable_wait import finish_after_failure

# Labels the kit stamps on every spec a provider makes a session object from. A provider carries
# them on every session object it makes, so its listing names each object's workspace key and
# durability. The value of ``LABEL_SANDBOX`` is a constant marker; the value of ``LABEL_SESSION``
# is the id of the session's row.
LABEL_SANDBOX = "tai42.sandbox"
LABEL_WORKSPACE = "tai42.sandbox.workspace"
LABEL_DURABILITY = "tai42.sandbox.durability"
LABEL_SESSION = "tai42.sandbox.session"


@dataclass(frozen=True)
class LabelledObject:
    """A compute a provider made for a session that still stands — coming up or running — as its listing names it.

    ``workspace_key`` and ``durability`` are the labels the kit stamped on the spec it was made
    from; ``descriptor`` is the provider's own name of the compute, which its destroy reads.
    """

    workspace_key: str
    durability: SandboxDurability
    descriptor: str


class ManagedSandbox(Sandbox):
    """Sandbox provider base implementing the whole session lifecycle once.

    A provider implements :meth:`_create_session_resources`, :meth:`_destroy_session_resources`,
    :meth:`_list_labelled_objects` and :meth:`dispatch_settings`, and ships a
    :class:`ManagedSandboxSession` subclass carrying its runtime I/O. Every other act a verb needs
    is a primitive with a default that refuses it, naming the provider, until the provider
    implements it.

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

    def _enforce_policy(self, spec: SandboxSessionSpec, policy: SandboxPolicy) -> SandboxSessionSpec:
        """Return the spec resolved against ``policy`` and the allow-list rule, or REJECT it loudly.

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
        reserved = sorted(key for key in spec.labels if key.startswith(LABEL_SANDBOX))
        if reserved:
            raise SandboxSpecRejectedError(
                f"policy refused: label keys {reserved} are in the reserved {LABEL_SANDBOX!r} namespace, "
                "which is kit-owned for the recovery and must not be supplied by a consumer"
            )
        if spec.network == "egress" and self.sandbox_settings().egress_allow and not self.enforces_egress_allow_list:
            raise SandboxSpecRejectedError("this provider cannot enforce an egress allow-list")
        workspace_key = spec.workspace_key if spec.workspace_key is not None else f"eph-{uuid.uuid4().hex}"
        return spec.model_copy(update={"workspace_key": workspace_key, "isolation": effective_isolation})

    def _standard_labels(self, spec: SandboxSessionSpec, session_id: str) -> dict[str, str]:
        """The labels a provider carries on the session objects it makes from ``spec`` for the row ``session_id``."""
        return {
            LABEL_SANDBOX: "1",
            LABEL_WORKSPACE: str(spec.workspace_key),
            LABEL_DURABILITY: spec.durability,
            LABEL_SESSION: session_id,
        }

    # -- create --------------------------------------------------------------

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        """Create a session after enforcing the held policy — the kit session-create chokepoint.

        The row is written ``creating`` with its claim BEFORE the provider's primitive runs and
        becomes ``running`` by a write fenced by the claim's token when the object is up, which
        ends the claim. A persistent spec over its persistent ``asleep`` row is the wake; an act's
        take on the key is waited on; every other held key is refused
        (:meth:`_refuse_create_over`).
        """
        effective = self._enforce_policy(spec, self._require_policy())
        if effective.prepared_environment is not None:
            await self.prepared_environments.use_for_create(effective.prepared_environment)
        timeout = self.sandbox_settings().create_timeout_seconds
        while True:
            hold = Hold(kind=HoldKind.CREATE, token=new_token())
            row = self._creating_row(effective, spec, hold)
            taken = await self.session_ledger.take_for_create(
                row, hold, timeout_ms=timeout_ms(timeout), may_wake=effective.durability == "persistent"
            )
            if taken.outcome is TakeOutcome.TAKEN:
                return await self._bring_up(effective, taken)
            if taken.outcome is TakeOutcome.HELD and Hold.decode(taken.replaced).kind is HoldKind.CREATE:
                raise SandboxWorkspaceHeldError(row.workspace_key, "creating")
            if taken.outcome is TakeOutcome.HELD:
                await asyncio.sleep(HOLD_WAIT_SECONDS)
                continue
            existing = await self.session_ledger.read_row(taken.row_id)
            if existing is not None:
                self._refuse_create_over(effective, existing)

    def _creating_row(self, effective: SandboxSessionSpec, spec: SandboxSessionSpec, hold: Hold) -> SessionRow:
        ref = effective.prepared_environment
        return SessionRow(
            id=f"sbx-{uuid.uuid4().hex}",
            workspace_key=str(effective.workspace_key),
            state="creating",
            durability=effective.durability,
            state_cause=None,
            state_detail=None,
            image=effective.image,
            cache_key=None if ref is None else ref.cache_key,
            spec_digest=_spec_digest(effective),
            ttl_seconds=effective.ttl_seconds,
            expires_at=None,
            created_at=self._now().isoformat(),
            workspace_path=None,
            home_path=effective.home_path,
            holder=hold.token,
            create_id="",
            object_descriptor="",
            # The row holds the CONSUMER's labels; the reserved markers ride the spec the provider receives.
            labels=dict(spec.labels),
        )

    def _refuse_create_over(self, spec: SandboxSessionSpec, existing: SessionRow) -> None:
        """Refuse a create over a key a row holds and no hold is on, naming the row's state.

        A ``running`` or ``creating`` row is refused whatever its durability and whoever created
        it; an ``asleep`` row is refused to an ephemeral spec and to a row a persistent spec may
        not wake (an ephemeral row). A persistent spec over a persistent ``asleep`` row reaches
        no refusal: its take wakes it, and a row that changed under the take is read again.
        """
        if existing.state == "asleep" and spec.durability == "persistent" and existing.durability == "persistent":
            return
        raise SandboxWorkspaceHeldError(existing.workspace_key, existing.state)

    async def _bring_up(self, spec: SandboxSessionSpec, taken: TakeResult) -> KitSandboxSession:
        key = str(spec.workspace_key)
        row_id = taken.row_id
        woken = taken.found == "wake"
        made_from = spec.model_copy(update={"labels": {**spec.labels, **self._standard_labels(spec, row_id)}})
        made: ManagedSandboxSession | None = None

        async def _create() -> tuple[ManagedSandboxSession, SessionRow]:
            nonlocal made
            made = await self._create_session_resources(made_from)
            return made, self._running_row(spec, taken, made)

        try:
            runtime, row = await act_under_take(
                self.session_ledger,
                key,
                taken,
                _create,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the create of {row_id}",
                row_id=row_id,
                mode="write",
                fields=lambda up: up[1].to_hash(),
                abort_row_id=row_id,
                abort_mode="write" if woken else "remove",
                abort_fields=(
                    {
                        "state": "asleep",
                        "holder": "",
                        "state_cause": taken.cleared_cause,
                        "state_detail": taken.cleared_detail,
                    }
                    if woken
                    else None
                ),
            )
        except (asyncio.CancelledError, Exception) as failed:
            if made is None:
                # The kit holds no runtime of this create; what the primitive left standing is listed,
                # and the walk ends it.
                raise
            await finish_after_failure(
                self._resolve_unreceived_create(row_id, taken.hold.token, made),
                failed,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the end of the unreceived create of {row_id}",
            )
        session = KitSandboxSession(sandbox=self, row=row, policy=self._require_policy(), runtime=runtime)
        self.held_sessions.add(session)
        return session

    def _running_row(self, spec: SandboxSessionSpec, taken: TakeResult, runtime: ManagedSandboxSession) -> SessionRow:
        """A create's fenced ``running`` row: the spec's, the take's create id, the runtime's path and id."""
        now = self._now()
        ref = spec.prepared_environment
        return SessionRow(
            id=taken.row_id,
            workspace_key=str(spec.workspace_key),
            state="running",
            durability=spec.durability,
            state_cause=None,
            state_detail=None,
            image=spec.image,
            cache_key=None if ref is None else ref.cache_key,
            spec_digest=_spec_digest(spec),
            ttl_seconds=spec.ttl_seconds,
            expires_at=None if spec.ttl_seconds is None else (now + timedelta(seconds=spec.ttl_seconds)).isoformat(),
            created_at=now.isoformat(),
            workspace_path=runtime.workspace_path,
            home_path=spec.home_path,
            holder="",
            create_id=taken.hold.token,
            object_descriptor=runtime.id,
            labels=dict(spec.labels),
        )

    async def _resolve_unreceived_create(self, row_id: str, create_id: str, runtime: ManagedSandboxSession) -> None:
        """Resolve a create no caller received, its row read; the disks are kept either way.

        Where the row is the ``running`` row this create's write made, the session is ended under the
        key's hold; else the runtime it made is no row's compute and is destroyed.
        """
        found = await self._take_row(
            row_id, over=(), when=lambda row: row.state == "running" and row.create_id == create_id
        )
        row, taken = (None, None) if found is None else found
        if row is None or taken is None:
            await self._destroy_session_resources(runtime, remove_workspace=False)
            return
        await act_under_take(
            self.session_ledger,
            row.workspace_key,
            taken,
            lambda: self._end_compute(row, runtime, remove_workspace=False),
            timeout_seconds=self.sandbox_settings().create_timeout_seconds,
            what=f"the end of the unreceived create of {row_id}",
            row_id=row.id,
            mode="remove",
        )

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
        return [await self._build_info(row, None) for row in await self.session_ledger.list_rows()]

    async def session_info(self, session_id: str, *, runtime: ManagedSandboxSession | None) -> SandboxSessionInfo:
        """The observable state of the row ``session_id``, the provider's report of ``runtime`` where held."""
        row = await self.session_ledger.read_row(session_id)
        if row is None:
            raise SandboxSessionNotFoundError(session_id)
        return await self._build_info(row, runtime)

    async def _build_info(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> SandboxSessionInfo:
        cpu, memory = await self._report_resources(row, runtime)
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
                raise SandboxSessionNotHeldError(session.id)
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

    async def sleep_session(self, session_id: str) -> None:
        """Stop the session's compute under the key's hold and keep its disks; the row becomes ``asleep``.

        Idempotent on an ``asleep`` row; a ``creating`` row is waited on; a gone row is refused.
        """
        while True:
            found = await self._take_row(session_id, over=(), when=lambda row: row.state == "running")
            if found is None:
                raise SandboxSessionNotFoundError(session_id)
            row, taken = found
            if taken is not None:
                break
            if row.state == "asleep":
                return
            await asyncio.sleep(HOLD_WAIT_SECONDS)

        async def _sleep() -> None:
            # The read of the held runtime ends a stale handle: it is the act's work, so a kill that raises aborts.
            await self._sleep_session_resources(row, await self.held_sessions.runtime(row))
            await self.held_sessions.end(session_id)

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
                row, lambda runtime: self._end_compute(row, runtime, remove_workspace=remove_workspace)
            ),
            timeout_seconds=self.sandbox_settings().create_timeout_seconds,
            what=what,
            row_id=row.id,
            mode="remove",
        )

    async def _end_compute(
        self, row: SessionRow, runtime: ManagedSandboxSession | None, *, remove_workspace: bool
    ) -> None:
        """End a row's compute: the runtime session's destroy where held, else the destroy of its listed objects.

        With ``remove_workspace`` the disks go too: a held runtime's destroy removes them, and a
        persistent row this worker does not hold has its disks removed by the remove-disks primitive;
        a provider that lacks that primitive refuses the destroy before anything is ended.
        """
        if runtime is not None:
            await self._destroy_session_resources(runtime, remove_workspace=remove_workspace)
            return
        removes_disks = remove_workspace and row.durability == "persistent"
        if removes_disks and not self._offers_remove_workspace_disks():
            raise SandboxVerbNotSupportedError("remove_workspace", type(self).__name__)
        await self._destroy_listed_objects(row.workspace_key)
        if removes_disks:
            await self._remove_workspace_disks(row.workspace_key)

    async def _destroy_listed_objects(self, workspace_key: str) -> None:
        """Destroy every object the listing names for ``workspace_key``, its disks kept."""
        for obj in await self._list_labelled_objects():
            if obj.workspace_key == workspace_key:
                await self._destroy_labelled_object(obj)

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
                    raise SandboxWorkspaceHeldError(workspace_key, row.state)
                continue
            await asyncio.sleep(HOLD_WAIT_SECONDS)
        await act_under_take(
            self.session_ledger,
            workspace_key,
            taken,
            lambda: self._remove_workspace_disks(workspace_key),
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
        """Reconcile the rows with the provider's labelled objects (:mod:`~tai42_kit.sandbox.recovery`)."""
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

    # -- the provider's declarations -------------------------------------------

    @property
    def network_tiers(self) -> list[SandboxNetwork]:
        """The tiers this provider enforces as the contract means them; none unless the provider declares them."""
        return []

    @property
    def enforces_egress_allow_list(self) -> bool:
        """Whether this provider enforces the egress allow-list; not unless the provider declares it."""
        return False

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

    # -- provider primitives -------------------------------------------------

    @abstractmethod
    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        """Create the runtime resources for ``spec`` and return the provider's runtime session.

        ``spec`` arrives POLICY-RESOLVED: its ``isolation`` is the effective level, its
        ``workspace_key`` set and its ``labels`` carry the standard markers, which the provider
        carries on every object it makes. Over a key whose disks exist (a wake) the session comes
        up over them with this spec. The runtime returned is this create's own compute, no other
        session's: a compute standing on the key is never adopted. Its ``id`` names its compute as
        the listing names it by ``descriptor``. A create that raises may leave what it made
        standing; it is listed, and the walk ends it. The provider REJECTS with
        :class:`SandboxSpecRejectedError` what it cannot enforce — it never silently downgrades.
        """

    @abstractmethod
    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        """Tear down ``session``'s runtime resources; with ``remove_workspace`` its disks too.

        A compute already gone is ended: the call returns.
        """

    @abstractmethod
    async def _list_labelled_objects(self) -> list[LabelledObject]:
        """Every compute this provider made for a session that still stands — coming up or running — and nothing else.

        Each carries the key and durability stamped on its spec. Never a kept disk; a compute
        that no longer stands is the provider's own leftover, removed as the listing reads it,
        logged at warning naming its key, and not listed — so a ``running`` row with no object
        means its compute is gone. A provider whose compute is a process of the host lists through
        :mod:`~tai42_kit.sandbox.host_compute_record`. The listing decides nothing; the kit decides
        every case.
        """

    async def _destroy_labelled_object(self, obj: LabelledObject) -> None:
        """End a listed object's compute, its disks kept; idempotent on a gone object."""
        raise SandboxVerbNotSupportedError("the destroy of a listed object", type(self).__name__)

    async def _sleep_session_resources(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> None:
        """Stop the compute of ``row``'s session and keep its disks."""
        raise SandboxVerbNotSupportedError("sleep_session", type(self).__name__)

    async def _remove_workspace_disks(self, workspace_key: str) -> None:
        """Remove the disks named from ``workspace_key``; idempotent on a key with none.

        A provider that lacks it leaves this default: the kit refuses, before it acts, a destroy that needs it.
        """
        raise SandboxVerbNotSupportedError("remove_workspace", type(self).__name__)

    def _offers_remove_workspace_disks(self) -> bool:
        """Whether this provider overrides the base's refusing default of ``_remove_workspace_disks``."""
        return type(self)._remove_workspace_disks is not ManagedSandbox._remove_workspace_disks

    async def _prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Build or materialise ``environment`` and return its ref, keyed by its ``cache_key``."""
        raise SandboxVerbNotSupportedError("prepare_environment", type(self).__name__)

    async def _remove_prepared_environment(self, ref: PreparedEnvironmentRef) -> None:
        """Remove a prepared environment; idempotent on a gone ref."""
        raise SandboxVerbNotSupportedError("the removal of a prepared environment", type(self).__name__)

    async def _report_resources(
        self, row: SessionRow, runtime: ManagedSandboxSession | None
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        """The cpu and the memory ``row``'s session runs with; ``null`` with the reason where not reported."""
        reason = f"{type(self).__name__} does not report it"
        return SandboxResourceReading(reason=reason), SandboxResourceReading(reason=reason)


def _spec_digest(spec: SandboxSessionSpec) -> str:
    """The sha256 digest of a spec's shape, its env named by keys alone."""
    shape = spec.model_dump(mode="json", exclude={"env"})
    shape["env"] = sorted(spec.env)
    return "sha256:" + hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
