"""An importable conformance suite any sandbox provider runs against a live instance.

The bar a provider must clear is "map every neutral field onto your runtime, or reject what you
cannot honor". That bar is only real if it is executable, so it lives here as a driveable suite
rather than a review checklist: a provider's tests build a live
:class:`~tai42_kit.sandbox.base.ManagedSandbox`, hand it to :func:`run_sandbox_conformance`,
and get the same behaviour every consumer relies on — session lifecycle, ``spec.env`` as every
exec's base env, a one-shot exec's stdin, the output its timeout counts and the output a
process it started holds past its command's exit, read to its end, the interactive byte-stream
seam (the output received before a ``kill()`` read after it, a read past the deadline of an exec
ended within it, its output past what the provider's transport buffers and a reader slower than
any grace included, a kill past the exec's deadline,
the deadline's kill of an exec nothing reads and of one that closed its output, the output its
timeout counts, read or not, and the timeout of an exec whose output a process it started still
holds at its deadline included), the stop of what a command left in its process group past its
own exit, at its deadline and by ``kill()``, workspace-path resolution, consumer-label
round-trip, a persistent workspace's survival of a reap, TTL reap, and loud spec rejection.

The suite also covers the disks (one, or two with a ``home_path``), sleep and wake, and
``remove_workspace``; the exec output bound, the put-file bound, the containment of file paths,
the platform's marker kept out of the files verbs, ``list_dir`` and the directory transfer; the
three credential channels' invisibility; the prepared environment's cache, claim and retention;
the durable ledger, the creating claim and each recovery case; the key's hold — a create over a
held key, a wake on another worker, the races of a touch and a reap, a sleep or a destroy and of
a walk and a create, an act whose primitive raises, two creates on one key — and two sessions at
once; each refusal raised as a ``SandboxRefusedError`` and each failure as no refusal's kind;
and, where the config turns them on, the tiers and the allow-list. A verb the config names
refused is asserted refused in its item's place.

The checks live by concern: the session-lifecycle checks — the files verbs and two sessions at
once among them — in :mod:`~tai42_kit.sandbox.conformance_session`, the exec seam checks in
:mod:`~tai42_kit.sandbox.conformance_exec`, the disk checks in
:mod:`~tai42_kit.sandbox.conformance_disks`, the bound, containment and marker checks in
:mod:`~tai42_kit.sandbox.conformance_bounds`, the refusal checks in
:mod:`~tai42_kit.sandbox.conformance_refusals`, the prepared-environment checks in
:mod:`~tai42_kit.sandbox.conformance_prepared`, the ledger and recovery checks in
:mod:`~tai42_kit.sandbox.conformance_ledger`, the key's-hold checks in
:mod:`~tai42_kit.sandbox.conformance_holds`, the tier checks in
:mod:`~tai42_kit.sandbox.conformance_tiers`, the checks of what an exec's deadline does in
:mod:`~tai42_kit.sandbox.conformance_deadline`, the checks that a stop kills what a command left
in its process group in :mod:`~tai42_kit.sandbox.conformance_group_stop`, and the harness they all
drive with — the provider's :class:`~tai42_kit.sandbox.conformance_harness.SandboxConformanceConfig`,
the permissive policy the suite binds, the specs it creates and the stop of a descendant a case
started — in :mod:`~tai42_kit.sandbox.conformance_harness`.

pytest-free and dependency-free, so it ships in the wheel and any test runner can
call it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from tai42_kit.sandbox import (
    conformance_bounds,
    conformance_deadline,
    conformance_disks,
    conformance_exec,
    conformance_group_stop,
    conformance_harness,
    conformance_holds,
    conformance_ledger,
    conformance_prepared,
    conformance_refusals,
    conformance_session,
    conformance_tiers,
)
from tai42_kit.sandbox.base import ManagedSandbox

_Check = Callable[[ManagedSandbox, conformance_harness.SandboxConformanceConfig], Awaitable[None]]


@dataclass(frozen=True)
class _Item:
    """One item of the suite and what of the provider it needs to run.

    ``persistent`` runs only where the config's ``check_persistent_survives`` is on: a single-tier
    provider refuses its persistent spec among ``reject_specs`` instead. ``tiers`` runs only where
    the config's ``check_network_tiers`` is on.
    """

    check: _Check
    needs: Literal["persistent", "tiers"] | None = None

    def runs_on(self, config: conformance_harness.SandboxConformanceConfig) -> bool:
        """Whether ``config`` turns this item on."""
        if self.needs == "persistent":
            return config.check_persistent_survives
        if self.needs == "tiers":
            return config.check_network_tiers
        return True


# Every item of the suite, in the order it runs.
_ITEMS: tuple[_Item, ...] = (
    _Item(conformance_exec.check_exec_and_env),
    _Item(conformance_exec.check_one_shot_large_stdin),
    _Item(conformance_exec.check_one_shot_unread_stdin),
    _Item(conformance_exec.check_interactive_exec),
    _Item(conformance_exec.check_kill_keeps_received_output),
    _Item(conformance_deadline.check_late_read_after_exit),
    _Item(conformance_deadline.check_late_read_of_large_output),
    _Item(conformance_deadline.check_slow_read_of_large_output),
    _Item(conformance_deadline.check_kill_after_deadline),
    _Item(conformance_session.check_file_transfer),
    _Item(conformance_session.check_workspace_path),
    _Item(conformance_session.check_labels_round_trip),
    _Item(conformance_session.check_touch_extends),
    _Item(conformance_session.check_persistent_survives_reap, needs="persistent"),
    _Item(conformance_session.check_reap_and_destroy),
    _Item(conformance_session.check_spec_rejection),
    _Item(conformance_deadline.check_exec_timeout),
    _Item(conformance_deadline.check_exec_timeout_counts_output),
    _Item(conformance_deadline.check_interactive_exec_timeout),
    _Item(conformance_deadline.check_interactive_timeout_counts_output),
    _Item(conformance_deadline.check_interactive_timeout_counts_large_output),
    _Item(conformance_deadline.check_unread_exec_killed_at_deadline),
    _Item(conformance_deadline.check_output_closed_exec_killed_at_deadline),
    _Item(conformance_deadline.check_output_held_after_exit_read_to_end),
    _Item(conformance_deadline.check_output_holder_at_deadline_times_out),
    _Item(conformance_deadline.check_signalled_exec_with_output_holder_times_out),
    _Item(conformance_group_stop.check_one_shot_deadline_kills_what_the_command_left_in_its_group),
    _Item(conformance_group_stop.check_interactive_deadline_kills_what_the_command_left_in_its_group),
    _Item(conformance_group_stop.check_kill_kills_what_the_command_left_in_its_group),
    _Item(conformance_exec.check_credential_channels_are_invisible),
    _Item(conformance_bounds.check_exec_output_bound),
    _Item(conformance_bounds.check_put_file_bound),
    _Item(conformance_bounds.check_file_path_containment),
    _Item(conformance_session.check_list_dir_and_directory_transfer),
    _Item(conformance_bounds.check_the_marker_is_the_platform_s),
    _Item(conformance_disks.check_one_disk_without_home_path, needs="persistent"),
    _Item(conformance_disks.check_two_disks_with_home_path, needs="persistent"),
    _Item(conformance_disks.check_sleep_and_wake_with_the_new_spec, needs="persistent"),
    _Item(conformance_disks.check_remove_workspace, needs="persistent"),
    _Item(conformance_prepared.check_prepared_environment),
    _Item(conformance_ledger.check_durable_ledger),
    _Item(conformance_ledger.check_creating_claim_renewed_through_a_slow_create),
    _Item(conformance_ledger.check_recovery_leaves_a_live_compute_alone, needs="persistent"),
    _Item(conformance_ledger.check_recovery_recovers_a_lost_compute, needs="persistent"),
    _Item(conformance_ledger.check_recovery_destroys_a_compute_with_no_row),
    _Item(conformance_ledger.check_recovery_keeps_the_disks_of_a_compute_with_no_row, needs="persistent"),
    _Item(conformance_ledger.check_recovery_removes_a_lapsed_creating_row),
    _Item(conformance_holds.check_create_over_a_held_key, needs="persistent"),
    _Item(conformance_holds.check_ephemeral_cells, needs="persistent"),
    _Item(conformance_holds.check_two_creates_on_one_new_key, needs="persistent"),
    _Item(conformance_holds.check_a_slept_row_woken_on_another_worker, needs="persistent"),
    _Item(conformance_holds.check_touch_against_a_reap),
    _Item(conformance_holds.check_touch_against_an_act_that_ends_the_row, needs="persistent"),
    _Item(conformance_holds.check_an_act_whose_primitive_raises, needs="persistent"),
    _Item(conformance_holds.check_a_walk_and_a_create_on_one_key),
    _Item(conformance_session.check_two_sessions_at_once),
    _Item(conformance_refusals.check_refusals_and_failures),
    _Item(conformance_tiers.check_declared_tiers, needs="tiers"),
    _Item(conformance_tiers.check_egress_allow_list, needs="tiers"),
)


async def run_sandbox_conformance(
    sandbox: ManagedSandbox, config: conformance_harness.SandboxConformanceConfig
) -> None:
    """Drive the suite against a live ``sandbox``: every item ``config`` turns on, in order.

    Binds a permissive policy first (an unbound policy is a loud programming error). An empty
    return is the certification; a failed item raises.
    """
    sandbox.bind_policy(conformance_harness.permissive_policy())
    for item in _ITEMS:
        if item.runs_on(config):
            await item.check(sandbox, config)
