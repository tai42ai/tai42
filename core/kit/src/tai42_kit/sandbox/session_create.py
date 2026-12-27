"""The session create: the take of its key, the bring-up under the claim, and the end of one that fails.

The row is ``creating`` under the claim before anything is made, and ``running`` by the claim's own
write once the compute serves. A take whose answer is lost is ended where it landed, the key left as
the take found it. A new key's disks are made and marked by its first create; a wake,
and a create over a key's kept disks, bring the compute up over them and read their markers before
anything else runs in it. The session's env then goes into the compute's base-env file, the one
place it is held: no primitive is handed it. A create that fails or is cancelled has one end, whatever the step it
reached: its compute ended, the disks kept, and the key left as the take found it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, NoReturn, cast

from tai42_contract.sandbox import (
    ExecResult,
    SandboxActsFailedError,
    SandboxCreateTakenOverError,
    SandboxDiskLostError,
    SandboxDurabilityChangeError,
    SandboxEnvironmentNotReadyError,
    SandboxError,
    SandboxSessionSpec,
    SandboxSleepCause,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox.claim_take import take_or_give_back
from tai42_kit.sandbox.claims import Claim, raising_renewal, run_under_claim
from tai42_kit.sandbox.disk_marker import (
    check_markers_read,
    check_markers_written,
    disk_marker_paths,
    marker_read_command,
    marker_write_command,
)
from tai42_kit.sandbox.environment import path_entries
from tai42_kit.sandbox.exec_channels import base_env_file, base_env_path, base_env_write_command, check_spec_env
from tai42_kit.sandbox.ledger import CreateOutcome, SessionRow
from tai42_kit.sandbox.provider_seam import ProviderRef, ReadyEnvironment, SandboxDiskGoneError
from tai42_kit.utils.uncancellable_wait import finish_after_failure, finish_through_cancellation

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.ledger import CreateTake, SessionLedger
    from tai42_kit.sandbox.session import ManagedSandboxSession


async def create_session(
    sandbox: ManagedSandbox, spec: SandboxSessionSpec, way_host_addresses: tuple[str, ...]
) -> SessionRow:
    """Create or wake a session of the policy-resolved ``spec``; return its ``running`` row.

    ``way_host_addresses`` are the addresses the session's way hosts resolved to, its reach alone.
    An env its base-env file cannot carry is refused before anything is written.
    """
    check_spec_env(spec.env)
    row = creating_row(sandbox, spec)
    claim = Claim.new(sandbox.sandbox_settings().create_timeout_seconds)
    taken, cancelled = await _take(sandbox, row, claim)
    if taken.row is None:
        if taken.outcome is CreateOutcome.HELD:
            raise SandboxWorkspaceHeldError(row.workspace_key)
        raise SandboxDurabilityChangeError(row.workspace_key)
    create = _Create(sandbox, spec, way_host_addresses, row, claim, taken.outcome, taken.row)
    if cancelled is not None:
        await create.end_after(cancelled)
    try:
        return await create.run()
    except (asyncio.CancelledError, Exception) as failed:
        await create.end_after(failed)


async def _take(
    sandbox: ManagedSandbox, row: SessionRow, claim: Claim
) -> tuple[CreateTake, asyncio.CancelledError | None]:
    """Take ``row``'s key through a cancellation, returned beside a take that took: that one is then ended.

    The ledger's client sends a take whose answer it lost again: the second finds the key held by the first.
    """
    ledger, key = sandbox.session_ledger, row.workspace_key
    what = f"the take of workspace {key}"
    before = await ledger.read_workspace_row(key) if row.durability == "persistent" else None

    def give_back() -> Awaitable[bool]:
        return _end_landed_take(ledger, row, claim, before)

    taken, cancelled = await take_or_give_back(
        ledger.take_for_create(row, claim), give_back=give_back, timeout_seconds=claim.timeout_seconds, what=what
    )
    if taken.outcome is CreateOutcome.HELD and cancelled is None:
        if await finish_through_cancellation(give_back(), what=f"the end of {what}"):
            raise SandboxError(f"the answer of {what} was lost")
    elif taken.row is None and cancelled is not None:
        await finish_after_failure(
            give_back(), cancelled, timeout_seconds=claim.timeout_seconds, what=f"the end of {what}"
        )
    return taken, cancelled


async def _end_landed_take(ledger: SessionLedger, row: SessionRow, claim: Claim, before: SessionRow | None) -> bool:
    """Leave ``row``'s key as the take under ``claim`` found it; ``False`` where the take did not land.

    ``before`` is the key's row as read before the take, whose sleep's cause the take of an ``asleep`` one erased. A
    row that fell asleep between the two is put back as one put to sleep, its cause not known.
    """
    holder = await ledger.read_workspace_row(row.workspace_key)
    if holder is None or holder.claim != claim.token:
        return False
    if holder.id == row.id:
        return await ledger.remove_claimed(row, claim, disks_removed=False)
    found = before
    if found is None or found.id != holder.id or found.state != "asleep":
        found = replace(holder, state_cause="sleep", state_detail=None)
    return await ledger.put_back_asleep(found, claim)


class _Create:
    """One create over the key it took, from its bring-up to its ``running`` row or its end."""

    def __init__(
        self,
        sandbox: ManagedSandbox,
        spec: SandboxSessionSpec,
        way_host_addresses: tuple[str, ...],
        row: SessionRow,
        claim: Claim,
        outcome: CreateOutcome,
        found: SessionRow,
    ) -> None:
        """Bind the create to its ``claim``, the ``outcome`` of its take and the row it ``found``."""
        self._sandbox = sandbox
        self._ledger = sandbox.session_ledger
        self._spec = spec.model_copy(update={"env": {}})
        self._env = spec.env
        self._way_host_addresses = way_host_addresses
        # A wake brings the row it found up with the new spec.
        self._row = replace(row, id=found.id, created_at=found.created_at)
        self._claim = claim
        self._outcome = outcome
        self._found = found
        self._provider_ref: ProviderRef | None = None
        # The ``updated_at`` of the ``running`` row this create sent, made before the write.
        self._running_stamp: str | None = None
        # The token of this create's entry on its landed row, made before the entry's write.
        self._entry_token: str | None = None
        self._what = f"the create of {self._row.id}"
        self._provider_renewal = raising_renewal(self._renew, what=self._what)

    async def run(self) -> SessionRow:
        """Bring the compute up under the claim and write the ``running`` row."""
        return await run_under_claim(
            self._bring_up,
            claim=self._claim,
            renew=self._renew,
            release=self._write_running,
            abort=_leave_to_the_end,
            what=self._what,
        )

    async def _renew(self) -> bool:
        return await self._ledger.renew(self._row.id, self._claim)

    async def _bring_up(self) -> SessionRow:
        """Make what the session needs up to its serving compute; return the ``running`` row to write."""
        sandbox, spec = self._sandbox, self._spec
        environment = await self._use_environment()
        entries = () if environment is None or environment.mount is None else path_entries(environment.mount)
        persistent = spec.durability == "persistent"
        if persistent and self._outcome is CreateOutcome.FIRST:
            await sandbox._ensure_disks(self._row.workspace_key, spec)
            if not await self._ledger.record_kept_disks(self._row, self._claim):
                raise SandboxCreateTakenOverError(self._row.workspace_key)
        self._provider_ref = await self._create_compute(environment)
        runtime = await sandbox._session(self._provider_ref, self._row)
        if persistent:
            await self._settle_disk_markers(runtime)
        await self._write_base_env(runtime, entries)
        await sandbox._materialise_environment(self._provider_ref, spec, environment, self._provider_renewal)
        ttl_seconds = spec.ttl_seconds
        return replace(
            self._row,
            state="running",
            provider_ref=self._provider_ref,
            workspace_path=runtime.workspace_path,
            expires_at=(None if ttl_seconds is None else (sandbox._now() + timedelta(seconds=ttl_seconds)).isoformat()),
        )

    async def _use_environment(self) -> ReadyEnvironment | None:
        """The ``ready`` environment the spec names, its last use moved; ``None`` where it names none."""
        named = self._spec.prepared_environment
        if named is None:
            return None
        used = await self._sandbox.environment_ledger.use(named.cache_key)
        if used.environment is None:
            raise SandboxEnvironmentNotReadyError(named.cache_key)
        return used.environment

    async def _create_compute(self, environment: ReadyEnvironment | None) -> ProviderRef:
        try:
            return await self._sandbox._create_compute(
                self._row, self._spec, self._way_host_addresses, environment, self._provider_renewal
            )
        except SandboxDiskGoneError as gone:
            if self._outcome is CreateOutcome.FIRST:
                raise
            raise SandboxDiskLostError(gone.disk, None) from gone

    async def _settle_disk_markers(self, runtime: ManagedSandboxSession) -> None:
        """Mark the disks this create made, or read the markers of the ones it came up over."""
        paths = disk_marker_paths(workspace_path=runtime.workspace_path, home_path=runtime.home_path)
        key, session_id = self._row.workspace_key, self._row.id
        first = self._outcome is CreateOutcome.FIRST
        result = await self._run_own(runtime, marker_write_command(key, paths) if first else marker_read_command(paths))
        if first:
            check_markers_written(result, session_id=session_id)
        else:
            check_markers_read(result, session_id=session_id, workspace_key=key)

    async def _write_base_env(self, runtime: ManagedSandboxSession, entries: tuple[str, ...]) -> None:
        """Write the session's environment where every exec reads it.

        Its ``HOME`` is the home the runtime declares; ``entries``, a mounted prepared environment's command
        directories, are ahead on ``PATH``.
        """
        command = base_env_write_command(base_env_path(runtime.private_dir_path))
        content = base_env_file(self._env, home_path=runtime.home_path, path_entries=entries)
        result = await self._run_own(runtime, command, stdin=content)
        if result.exit_code != 0:
            raise SandboxError(
                f"the write of the environment of sandbox session {self._row.id} failed with exit code"
                f" {result.exit_code}: {result.stderr.strip()}"
            )

    async def _run_own(
        self, runtime: ManagedSandboxSession, command: list[str], *, stdin: bytes | None = None
    ) -> ExecResult:
        """Run a command of the create's own in the compute, under the compute's own environment."""
        settings = self._sandbox.sandbox_settings()
        return await runtime._exec(
            command,
            cwd=runtime.workspace_path,
            stdin=stdin,
            timeout_seconds=settings.file_transfer_timeout_seconds,
            max_output_bytes=settings.exec_output_max_bytes,
        )

    async def _write_running(self, running: SessionRow) -> bool:
        self._running_stamp = self._ledger.stamp()
        if not await self._ledger.write_running(running, self._claim, updated_at=self._running_stamp):
            raise SandboxCreateTakenOverError(running.workspace_key)
        return True

    async def end_after(self, failed: BaseException) -> NoReturn:
        """Run the create's end through every cancellation, then raise ``failed``, or a cancellation met."""
        await finish_after_failure(
            self._end(), failed, timeout_seconds=self._claim.timeout_seconds, what=f"the end of {self._what}"
        )

    async def _end(self) -> None:
        """End the compute this create made, its disks kept, and leave the key as the take found it.

        On a ``running`` row this create wrote it first writes its own entry, as a verb does, and
        ends that entry once its acts ran, whatever each did. Each act runs whatever the one before
        raised: an end of the compute that raises leaves it to the recovery.
        """
        errors: list[Exception] = []
        for act in (self._write_entry, self._end_compute, self._free_key):
            try:
                await act()
            except Exception as error:
                errors.append(error)
        if self._entry_token is not None:
            try:
                await self._ledger.end_entry(self._row.id, self._entry_token)
            except Exception as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise SandboxActsFailedError(f"the end of {self._what} failed: {errors!r}", errors)

    async def _landed(self) -> SessionRow | None:
        """The ``running`` row this create wrote, where it landed and its state was not written since."""
        if self._running_stamp is None:
            return None
        row = await self._ledger.read_row(self._row.id)
        if row is None or row.state != "running" or row.updated_at != self._running_stamp:
            return None
        return row

    async def _write_entry(self) -> None:
        landed = await self._landed()
        if landed is not None:
            self._entry_token = uuid.uuid4().hex
            await self._ledger.begin_end(landed, token=self._entry_token, timeout_seconds=self._claim.timeout_seconds)

    async def _end_compute(self) -> None:
        if self._provider_ref is not None:
            await self._sandbox._destroy_compute(self._provider_ref)

    async def _free_key(self) -> None:
        if self._outcome is CreateOutcome.WAKE:
            freed = await self._ledger.put_back_asleep(self._found, self._claim)
        else:
            freed = await self._ledger.remove_claimed(self._row, self._claim, disks_removed=False)
        if freed:
            return
        # The claim is gone: the running write landed unanswered, or the row is another worker's.
        row = await self._landed()
        if row is None:
            return
        if self._outcome is CreateOutcome.WAKE:
            cause = cast("SandboxSleepCause", self._found.state_cause)
            await self._ledger.write_asleep(row, cause=cause, detail=self._found.state_detail)
        else:
            await self._ledger.remove_ended(row, disks_removed=False)


async def _leave_to_the_end() -> None:
    """The claim's exit of a failed bring-up: none, the create's one end follows every failure."""


def creating_row(sandbox: ManagedSandbox, spec: SandboxSessionSpec) -> SessionRow:
    """The new ``creating`` row of a session of the policy-resolved ``spec``, as a create writes it."""
    environment = spec.prepared_environment
    return SessionRow(
        id=f"sbx-{uuid.uuid4().hex}",
        workspace_key=str(spec.workspace_key),
        state="creating",
        durability=spec.durability,
        state_cause=None,
        state_detail=None,
        image=spec.image,
        cache_key=None if environment is None else environment.cache_key,
        spec_digest=_spec_digest(spec),
        network=spec.network,
        isolation=spec.isolation,
        cpu=spec.cpu,
        memory_mb=spec.memory_mb,
        home_path=spec.home_path,
        ttl_seconds=spec.ttl_seconds,
        expires_at=None,
        created_at=sandbox._now().isoformat(),
        workspace_path=None,
        provider_ref=None,
        labels=dict(spec.labels),
    )


def _spec_digest(spec: SandboxSessionSpec) -> str:
    """The sha256 digest of a spec's shape, its env named by keys alone."""
    shape = spec.model_dump(mode="json", exclude={"env"})
    shape["env"] = sorted(spec.env)
    return "sha256:" + hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
