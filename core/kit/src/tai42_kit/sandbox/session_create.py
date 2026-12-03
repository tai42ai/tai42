"""The session create: its take on the key, the provider's create under its claim, and a failed create's end.

The row is written ``creating`` with its claim BEFORE the provider's primitive runs and becomes
``running`` by a write fenced by the claim's token when the object is up, which ends the claim. A
create that fails leaves the key as its take found it: a woken row ``asleep`` again, a new row
removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

from tai42_contract.sandbox import SandboxSessionSpec, SandboxWorkspaceHeldError

from tai42_kit.sandbox.claims import HOLD_WAIT_SECONDS, Hold, HoldKind, new_token, timeout_ms
from tai42_kit.sandbox.key_acts import act_under_take
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import ReleaseMode, SessionRow, TakeOutcome, TakeResult
from tai42_kit.sandbox.uncancellable_wait import finish_after_failure

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.session import ManagedSandboxSession


async def create_session(
    sandbox: ManagedSandbox, effective: SandboxSessionSpec, spec: SandboxSessionSpec
) -> KitSandboxSession:
    """Create a session of the policy-resolved ``effective`` spec; ``spec`` is the consumer's as given.

    A persistent spec over its persistent ``asleep`` row is the wake; an act's take on the key is
    waited on; every other held key is refused (:func:`_refuse_create_over`).
    """
    timeout = sandbox.sandbox_settings().create_timeout_seconds
    while True:
        hold = Hold(kind=HoldKind.CREATE, token=new_token())
        row = _creating_row(sandbox, effective, spec, hold)
        taken = await sandbox.session_ledger.take_for_create(
            row, hold, timeout_ms=timeout_ms(timeout), may_wake=effective.durability == "persistent"
        )
        if taken.outcome is TakeOutcome.TAKEN:
            return await _bring_up(sandbox, effective, taken)
        if taken.outcome is TakeOutcome.HELD and Hold.decode(taken.replaced).kind is HoldKind.CREATE:
            raise SandboxWorkspaceHeldError(row.workspace_key, "creating")
        if taken.outcome is TakeOutcome.HELD:
            await asyncio.sleep(HOLD_WAIT_SECONDS)
            continue
        existing = await sandbox.session_ledger.read_row(taken.row_id)
        if existing is not None:
            _refuse_create_over(effective, existing)


def _creating_row(
    sandbox: ManagedSandbox, effective: SandboxSessionSpec, spec: SandboxSessionSpec, hold: Hold
) -> SessionRow:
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
        created_at=sandbox._now().isoformat(),
        workspace_path=None,
        home_path=effective.home_path,
        holder=hold.token,
        create_id="",
        object_descriptor="",
        # The row holds the CONSUMER's labels; the reserved markers ride the spec the provider receives.
        labels=dict(spec.labels),
    )


def _refuse_create_over(spec: SandboxSessionSpec, existing: SessionRow) -> None:
    """Refuse a create over a key a row holds and no hold is on, naming the row's state.

    A ``running`` or ``creating`` row is refused whatever its durability and whoever created
    it; an ``asleep`` row is refused to an ephemeral spec and to a row a persistent spec may
    not wake (an ephemeral row). A persistent spec over a persistent ``asleep`` row reaches
    no refusal: its take wakes it, and a row that changed under the take is read again.
    """
    if existing.state == "asleep" and spec.durability == "persistent" and existing.durability == "persistent":
        return
    raise SandboxWorkspaceHeldError(existing.workspace_key, existing.state)


async def _bring_up(sandbox: ManagedSandbox, spec: SandboxSessionSpec, taken: TakeResult) -> KitSandboxSession:
    row_id = taken.row_id
    found_mode, found_fields = _as_the_create_found_it(taken)
    made_from = spec.model_copy(update={"labels": {**spec.labels, **sandbox._standard_labels(spec, row_id)}})
    made: ManagedSandboxSession | None = None

    async def _create() -> tuple[ManagedSandboxSession, SessionRow]:
        nonlocal made
        made = await sandbox._create_session_resources(made_from)
        return made, _running_row(sandbox, spec, taken, made)

    try:
        runtime, row = await act_under_take(
            sandbox.session_ledger,
            str(spec.workspace_key),
            taken,
            _create,
            timeout_seconds=sandbox.sandbox_settings().create_timeout_seconds,
            what=f"the create of {row_id}",
            row_id=row_id,
            mode="write",
            fields=lambda up: up[1].to_hash(),
            abort_row_id=row_id,
            abort_mode=found_mode,
            abort_fields=found_fields,
        )
    except (asyncio.CancelledError, Exception) as failed:
        if made is None:
            # The kit holds no runtime of this create; what the primitive left standing is listed,
            # and the walk ends it.
            raise
        await finish_after_failure(
            _resolve_unreceived_create(sandbox, taken, made),
            failed,
            timeout_seconds=sandbox.sandbox_settings().create_timeout_seconds,
            what=f"the end of the unreceived create of {row_id}",
        )
    session = KitSandboxSession(sandbox=sandbox, row=row, policy=sandbox._require_policy(), runtime=runtime)
    sandbox.held_sessions.add(session)
    return session


def _running_row(
    sandbox: ManagedSandbox, spec: SandboxSessionSpec, taken: TakeResult, runtime: ManagedSandboxSession
) -> SessionRow:
    """A create's fenced ``running`` row: the spec's, the take's create id, the runtime's path and id."""
    now = sandbox._now()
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


async def _resolve_unreceived_create(
    sandbox: ManagedSandbox, taken: TakeResult, runtime: ManagedSandboxSession
) -> None:
    """Resolve a create no caller received, its row read; the disks are kept either way.

    Where the row is still this create's — the ``running`` row its write made, or the ``creating``
    row its own hold still holds — its compute is ended under the key's hold and the key left as
    the create's take found it. Else the runtime it made is no row's compute and is destroyed.
    """
    create_id = taken.hold.token
    found = await sandbox._take_row(
        taken.row_id, over=(), when=lambda row: row.state == "running" and row.create_id == create_id
    )
    row, running = (None, None) if found is None else found
    found_mode, found_fields = _as_the_create_found_it(taken)
    timeout_seconds = sandbox.sandbox_settings().create_timeout_seconds
    what = f"the end of the unreceived create of {taken.row_id}"
    fields = None if found_fields is None else lambda _: found_fields
    if row is not None and running is not None:
        await act_under_take(
            sandbox.session_ledger,
            row.workspace_key,
            running,
            lambda: sandbox._end_compute(row, runtime, remove_workspace=False),
            timeout_seconds=timeout_seconds,
            what=what,
            row_id=row.id,
            mode=found_mode,
            fields=fields,
        )
        return
    if row is not None and row.state == "creating" and row.holder == create_id:
        await act_under_take(
            sandbox.session_ledger,
            row.workspace_key,
            taken,
            lambda: sandbox._destroy_session_resources(runtime, remove_workspace=False),
            timeout_seconds=timeout_seconds,
            what=what,
            row_id=row.id,
            mode=found_mode,
            fields=fields,
            abort_row_id=row.id,
            abort_mode=found_mode,
            abort_fields=found_fields,
        )
        return
    await sandbox._destroy_session_resources(runtime, remove_workspace=False)


def _as_the_create_found_it(taken: TakeResult) -> tuple[ReleaseMode, dict[str, object] | None]:
    """The release that leaves a create's key as its take found it: a woken row ``asleep`` again, a new row removed."""
    if taken.found != "wake":
        return "remove", None
    return "write", {
        "state": "asleep",
        "holder": "",
        "state_cause": taken.cleared_cause,
        "state_detail": taken.cleared_detail,
    }


def _spec_digest(spec: SandboxSessionSpec) -> str:
    """The sha256 digest of a spec's shape, its env named by keys alone."""
    shape = spec.model_dump(mode="json", exclude={"env"})
    shape["env"] = sorted(spec.env)
    return "sha256:" + hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
