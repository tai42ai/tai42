"""The reach in force: the one reach a process's creates and applies write, and the one act that builds and applies it.

The reach and its lock are the process's, never a provider instance's: a provider instance serves one
generation, while the reach in force outlives the swap to the next. The act runs one at a time under
the lock: it reads its inputs holding it, builds, sets the reach in force, applies it to the standing
computes and ends the sessions whose compute did not take it. The lock is taken on one event loop
alone, the serving one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tai42_contract.sandbox import SandboxSessionNotFoundError

from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.network import KindHosts, ReachPolicy, build_reach_policy, read_engine_hosts

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.ledger import SessionRow

logger = logging.getLogger(__name__)

# The installed agent kinds' engine-hosts declarations, by the kind's name, as they are when it is called.
type EngineHostsReader = Callable[[], Mapping[str, Callable[[], object]]]

# The allow-list, the internal CIDRs where the provider reads them and the kinds' engine hosts: an apply's inputs.
type _Inputs = tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, KindHosts], ...]]


@dataclass
class _Holder:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reach: ReachPolicy | None = None
    # The inputs the last act applied, set once it applied the reach and ended its untaken sessions.
    applied: _Inputs | None = None


_holder = _Holder()


def reach_in_force() -> ReachPolicy:
    """The reach the latest completed build gave, for a create; raised where none is in force yet."""
    reach = _holder.reach
    if reach is None:
        raise RuntimeError(
            "no sandbox reach is in force: a create cannot decide its network (the skeleton builds the reach "
            "through apply_reach once the provider's generation serves)"
        )
    return reach


def public_reach_in_force_is_list() -> bool:
    """Whether the public reach in force is a list's; ``False`` while no reach is in force."""
    reach = _holder.reach
    return reach is not None and reach.public_reach.is_list


def put_reach_in_force(reach: ReachPolicy | None) -> None:
    """Hold ``reach`` in force, built from no input and applied to nothing, under a lock of its own."""
    global _holder
    _holder = _Holder(reach=reach)


async def apply_reach(sandbox: ManagedSandbox, engine_hosts: EngineHostsReader, *, tick: bool) -> list[str]:
    """Build the reach from the allow-list and the kinds' engine hosts, hold it in force and apply it to ``sandbox``.

    On a provider whose capabilities declare ``internal_cidrs`` the apply writes the internal CIDRs
    beside the reach, and they are an input; on any other they are none. Nothing is done where the
    last act completed, its inputs (the allow-list, those internal CIDRs and the kinds' engine hosts)
    equal these and every entry of the reach in force built, nor, on a ``tick``, where the last act
    completed and every entry built; after a completed act a tick applies a build only where it
    changed an entry. Returns the text of each session ended because its compute did not take the
    reach, each logged; the errors of the ends that failed are raised together after the last. An
    act that raises or is cancelled in its reads or its build leaves the earlier reach in force and
    the earlier inputs recorded; one that does so in the apply or the ends leaves the new reach in
    force and no inputs recorded, so the next act, a tick's included, builds and applies what its
    inputs give.
    """
    holder = _holder
    async with holder.lock:
        completed = holder.applied is not None
        if tick and (holder.reach is None or (completed and not holder.reach.unbuilt)):
            return []
        settings = sandbox.sandbox_settings()
        allow = tuple(settings.egress_allow)
        cidrs = tuple(settings.internal_cidrs) if (await sandbox.capabilities()).internal_cidrs else ()
        kinds = read_engine_hosts(engine_hosts())
        inputs: _Inputs = (allow, cidrs, tuple(kinds.items()))
        if inputs == holder.applied and holder.reach is not None and not holder.reach.unbuilt:
            return []
        reach = await build_reach_policy(allow, kinds)
        previous, holder.reach = holder.reach, reach
        _log_entries(previous, reach)
        if tick and completed and reach == previous:
            return []
        holder.applied = None
        ended = await _end_untaken(sandbox, await sandbox._apply_reach_policy(reach))
        holder.applied = inputs
        return ended


async def _end_untaken(sandbox: ManagedSandbox, row_ids: list[str]) -> list[str]:
    """End, by its durability, each session of ``row_ids`` that runs once no create of it is in flight."""

    async def _end(row_id: str, ended: list[str]) -> None:
        row = await _settled_row(sandbox, row_id)
        if row is None or row.state != "running":
            return
        try:
            if row.durability == "persistent":
                await sandbox.sleep_session(row_id)
            else:
                await sandbox.destroy_session(row_id)
        except SandboxSessionNotFoundError:
            return
        text = f"ended the session {row_id}: its compute did not take the reach in force"
        logger.error("sandbox reach: %s", text)
        ended.append(text)

    return await act_on_each(
        dict.fromkeys(row_ids), _end, label=lambda row_id: f"the end of {row_id}", what="the reach's apply"
    )


async def _settled_row(sandbox: ManagedSandbox, row_id: str) -> SessionRow | None:
    """The row ``row_id`` once no create of it is in flight; ``None`` where it is gone or its create's claim lapsed."""
    ledger = sandbox.session_ledger
    while (row := await ledger.read_row(row_id)) is not None and row.state == "creating":
        if not await ledger.create_in_flight(row_id):
            row = await ledger.read_row(row_id)
            return None if row is None or row.state == "creating" else row
        await asyncio.sleep(sandbox.sandbox_settings().prepare_poll_seconds)
    return row


def _log_entries(previous: ReachPolicy | None, reach: ReachPolicy) -> None:
    """Log each entry that stopped building once, and each that builds again or is gone once."""
    before = {} if previous is None else _errors_by_entry(previous)
    after = _errors_by_entry(reach)
    for entry, error in after.items():
        if error is not None and before.get(entry) is None:
            logger.error("sandbox reach: an entry did not build: %s", error)
    for entry, error in before.items():
        if error is not None and after.get(entry) is None:
            state = "builds now" if entry in after else "is no longer an entry"
            logger.info("sandbox reach: the %s entry %s %s", *entry, state)


def _errors_by_entry(reach: ReachPolicy) -> dict[tuple[str, str], str | None]:
    groups = {"allow-list": reach.allow_list, "engine-host": reach.engine_hosts, "agent-kind": reach.unread_kinds}
    return {(group, entry.name): entry.error for group, entries in groups.items() for entry in entries}
