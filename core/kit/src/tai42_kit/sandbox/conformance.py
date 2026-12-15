"""An importable conformance suite any sandbox provider runs against a live instance.

The bar a provider must clear is "map every neutral field onto your runtime, or reject what you
cannot honor". That bar is only real if it is executable, so it lives here as a driveable suite
rather than a review checklist: a provider's tests build a live
:class:`~tai42_kit.sandbox.base.ManagedSandbox`, hand it to :func:`run_sandbox_conformance`,
and get the same behaviour every consumer relies on, item by item as ``_ITEMS`` lists them. A
facet the provider does not offer and a verb the config names refused are asserted refused in their
item's place; an item with no such refusal to assert is left out and named.

The checks live by concern: the session-lifecycle checks, a file's transfer and two sessions at
once among them, in :mod:`~tai42_kit.sandbox.conformance_session`; a directory's listing and its
transfer in :mod:`~tai42_kit.sandbox.conformance_directories`; a create that does not reach its
running session in :mod:`~tai42_kit.sandbox.conformance_create`; a key another act holds in
:mod:`~tai42_kit.sandbox.conformance_holds`; the two disks and the wake over them in
:mod:`~tai42_kit.sandbox.conformance_disks`; whose disks a create comes up over in
:mod:`~tai42_kit.sandbox.conformance_markers`; the ledger and the recovery in
:mod:`~tai42_kit.sandbox.conformance_ledger`; the credential channels and the prepared environments in
:mod:`~tai42_kit.sandbox.conformance_env`; the refusals and the failures in
:mod:`~tai42_kit.sandbox.conformance_refusals`; the network reach in
:mod:`~tai42_kit.sandbox.conformance_network`; the exec seam in
:mod:`~tai42_kit.sandbox.conformance_exec`; what an exec's deadline does in
:mod:`~tai42_kit.sandbox.conformance_deadline`, and to an exec whose output a process it started
holds in :mod:`~tai42_kit.sandbox.conformance_output_holder`; that a stop kills what a command left
in its process group in :mod:`~tai42_kit.sandbox.conformance_group_stop`; and the bounds, the
containment and the platform's marker at the files verbs in
:mod:`~tai42_kit.sandbox.conformance_bounds`. They all drive with the harness,
:mod:`~tai42_kit.sandbox.conformance_harness`, read a workspace key past the verbs with
:mod:`~tai42_kit.sandbox.conformance_key`, and judge a deadline case once its exec got where the
case needs it with :mod:`~tai42_kit.sandbox.conformance_growing_deadline`.

pytest-free and dependency-free, so it ships in the wheel and any test runner can
call it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from tai42_kit.sandbox import (
    conformance_bounds,
    conformance_create,
    conformance_deadline,
    conformance_directories,
    conformance_disks,
    conformance_env,
    conformance_exec,
    conformance_group_stop,
    conformance_harness,
    conformance_holds,
    conformance_ledger,
    conformance_markers,
    conformance_network,
    conformance_output_holder,
    conformance_refusals,
    conformance_session,
)
from tai42_kit.sandbox.base import ManagedSandbox

_Check = Callable[[ManagedSandbox, conformance_harness.SandboxConformanceConfig], Awaitable[None]]


logger = logging.getLogger(__name__)

_Need = Literal["persistent", "environment", "environment_template", "network", "allow_list", "home_path"]

# Why an item is left out where the provider has not what it needs.
_WITHOUT: dict[_Need, str] = {
    "persistent": "the provider keeps no persistent session",
    "environment": "the provider prepares no environment",
    "environment_template": "the config names no environment template",
    "network": "the config gives no network probe",
    "allow_list": "the provider enforces no egress allow-list",
    "home_path": "the config turns the home path check off",
}


@dataclass(frozen=True)
class _Item:
    """One item of the suite and what of the provider it ``needs`` to run."""

    check: _Check
    needs: tuple[_Need, ...] = ()

    def left_out(self, config: conformance_harness.SandboxConformanceConfig) -> str | None:
        """The line naming this item and its first need ``config`` leaves unmet; ``None`` where it runs."""
        met: dict[_Need, bool] = {
            "persistent": config.check_persistent_survives,
            "environment": config.supports.environment is not None,
            "environment_template": config.environment_template is not None,
            "network": config.network_probe is not None,
            "allow_list": config.supports.egress_allow_list,
            "home_path": config.check_home_path,
        }
        for need in self.needs:
            if not met[need]:
                return f"{self.check.__name__} left out: {_WITHOUT[need]}"
        return None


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
    _Item(conformance_session.check_capabilities),
    _Item(conformance_session.check_file_transfer),
    _Item(conformance_session.check_workspace_path),
    _Item(conformance_session.check_labels_round_trip),
    _Item(conformance_session.check_touch_extends),
    _Item(conformance_session.check_persistent_survives_reap, needs=("persistent",)),
    _Item(conformance_session.check_ephemeral_dies_with_its_session),
    _Item(conformance_session.check_reap_and_destroy),
    _Item(conformance_session.check_spec_rejection),
    _Item(conformance_deadline.check_exec_timeout),
    _Item(conformance_deadline.check_exec_timeout_counts_output),
    _Item(conformance_deadline.check_interactive_exec_timeout),
    _Item(conformance_deadline.check_interactive_timeout_counts_output),
    _Item(conformance_deadline.check_interactive_timeout_counts_large_output),
    _Item(conformance_deadline.check_unread_exec_killed_at_deadline),
    _Item(conformance_deadline.check_output_closed_exec_killed_at_deadline),
    _Item(conformance_output_holder.check_output_held_after_exit_read_to_end),
    _Item(conformance_output_holder.check_output_holder_at_deadline_times_out),
    _Item(conformance_output_holder.check_signalled_exec_with_output_holder_times_out),
    _Item(conformance_group_stop.check_one_shot_deadline_kills_what_the_command_left_in_its_group),
    _Item(conformance_group_stop.check_interactive_deadline_kills_what_the_command_left_in_its_group),
    _Item(conformance_group_stop.check_kill_kills_what_the_command_left_in_its_group),
    _Item(conformance_env.check_credential_channels_are_invisible),
    _Item(conformance_bounds.check_exec_output_bound),
    _Item(conformance_bounds.check_put_file_bound),
    _Item(conformance_bounds.check_transfer_timeout),
    _Item(conformance_bounds.check_file_path_containment),
    _Item(conformance_directories.check_list_dir),
    _Item(conformance_directories.check_directory_transfer),
    _Item(conformance_directories.check_directory_put_containment),
    _Item(conformance_bounds.check_the_marker_is_the_platform_s),
    _Item(conformance_disks.check_the_home_is_served_by_no_file_verb, needs=("persistent",)),
    _Item(conformance_disks.check_the_home_is_at_the_spec_s_home_path, needs=("home_path",)),
    _Item(conformance_disks.check_sleep_and_wake_with_the_new_spec, needs=("persistent",)),
    _Item(conformance_disks.check_a_wake_applies_each_facet_of_the_new_spec, needs=("persistent",)),
    _Item(conformance_disks.check_remove_workspace, needs=("persistent",)),
    _Item(conformance_markers.check_the_first_create_marks_both_disks, needs=("persistent",)),
    _Item(conformance_markers.check_a_wake_over_lost_disks, needs=("persistent",)),
    _Item(conformance_markers.check_an_adoption_of_lost_disks, needs=("persistent",)),
    _Item(conformance_markers.check_creates_over_removed_disks, needs=("persistent",)),
    _Item(conformance_markers.check_a_first_create_stopped_before_its_markers, needs=("persistent",)),
    _Item(conformance_create.check_a_create_whose_primitive_raises),
    _Item(conformance_create.check_a_wake_whose_primitive_raises, needs=("persistent",)),
    _Item(conformance_create.check_a_create_whose_end_fails_too),
    _Item(conformance_create.check_a_wake_whose_end_fails_too, needs=("persistent",)),
    _Item(conformance_create.check_a_wake_whose_creator_stops, needs=("persistent",)),
    _Item(conformance_create.check_a_create_on_an_environment_not_ready),
    _Item(conformance_create.check_a_wake_on_an_environment_not_ready, needs=("persistent",)),
    _Item(conformance_create.check_a_create_taken_over),
    _Item(conformance_create.check_a_create_over_a_leftover_compute),
    _Item(conformance_create.check_a_create_over_a_leftover_under_the_key_s_name, needs=("persistent",)),
    _Item(conformance_create.check_a_creator_whose_claim_lapsed_removes_nothing),
    _Item(conformance_env.check_prepared_environment),
    _Item(conformance_env.check_a_package_on_path, needs=("environment", "environment_template")),
    _Item(
        conformance_env.check_the_environment_is_rebuilt_on_a_wake,
        needs=("environment", "persistent", "environment_template"),
    ),
    _Item(conformance_ledger.check_one_ledger_across_workers),
    _Item(conformance_ledger.check_creating_claim_renewed_through_a_slow_create),
    _Item(conformance_ledger.check_recovery_leaves_a_live_compute_alone),
    _Item(conformance_ledger.check_recovery_removes_a_lost_ephemeral_session),
    _Item(conformance_ledger.check_recovery_sleeps_a_lost_persistent_session, needs=("persistent",)),
    _Item(conformance_ledger.check_recovery_destroys_a_compute_with_no_row),
    _Item(conformance_ledger.check_recovery_keeps_the_disks_of_a_compute_with_no_row, needs=("persistent",)),
    _Item(conformance_ledger.check_recovery_removes_a_lapsed_creating_row),
    _Item(conformance_ledger.check_recovery_leaves_what_came_up_since_it_read_the_rows),
    _Item(
        conformance_ledger.check_recovery_leaves_an_environment_prepared_since_it_read_the_rows, needs=("environment",)
    ),
    _Item(conformance_ledger.check_recovery_removes_an_environment_no_prepare_holds, needs=("environment",)),
    _Item(conformance_holds.check_create_over_a_running_key),
    _Item(conformance_holds.check_a_key_of_the_other_durability, needs=("persistent",)),
    _Item(conformance_holds.check_acts_on_a_key_being_created, needs=("persistent",)),
    _Item(conformance_holds.check_an_ephemeral_create_over_durable_disks, needs=("persistent",)),
    _Item(conformance_holds.check_two_creates_on_one_new_key),
    _Item(conformance_holds.check_two_wakes_of_one_asleep_row, needs=("persistent",)),
    _Item(conformance_holds.check_a_slept_row_woken_on_another_worker, needs=("persistent",)),
    _Item(conformance_holds.check_touch_against_a_reap),
    _Item(conformance_holds.check_touch_against_a_destroy),
    _Item(conformance_holds.check_touch_against_a_sleep, needs=("persistent",)),
    _Item(conformance_holds.check_a_destroy_whose_primitive_raises),
    _Item(conformance_holds.check_a_sleep_whose_primitive_raises, needs=("persistent",)),
    _Item(conformance_holds.check_a_remove_workspace_whose_primitive_raises, needs=("persistent",)),
    _Item(conformance_holds.check_a_recovery_and_a_create_on_one_key),
    _Item(conformance_holds.check_a_sleep_and_a_recovery_on_one_key, needs=("persistent",)),
    _Item(conformance_holds.check_a_reap_and_a_recovery_on_one_key),
    _Item(conformance_holds.check_a_sleep_and_a_recovery_beside_a_destroy_that_fails, needs=("persistent",)),
    _Item(conformance_holds.check_a_destroy_overtaken_by_one_that_keeps_the_disks, needs=("persistent",)),
    _Item(conformance_session.check_two_sessions_at_once),
    _Item(conformance_refusals.check_refusals),
    _Item(conformance_refusals.check_an_act_on_an_asleep_session, needs=("persistent",)),
    _Item(conformance_refusals.check_failures),
    _Item(conformance_network.check_each_tier_s_reach, needs=("network",)),
    _Item(conformance_network.check_egress_allow_list, needs=("network",)),
    _Item(conformance_network.check_a_reload_with_an_entry_that_does_not_build, needs=("network", "allow_list")),
    _Item(conformance_network.check_an_engine_host_that_does_not_resolve, needs=("network",)),
    _Item(conformance_network.check_a_kind_whose_engine_hosts_raise, needs=("network",)),
    _Item(conformance_network.check_a_session_s_own_way_hosts, needs=("network",)),
    _Item(conformance_network.check_a_woken_session_s_own_way_hosts, needs=("network", "persistent")),
    _Item(conformance_network.check_the_internal_tier_s_private_network),
)


async def run_sandbox_conformance(
    sandbox: ManagedSandbox, config: conformance_harness.SandboxConformanceConfig
) -> list[str]:
    """Drive the suite against a live ``sandbox`` and return what was left out: one line per item, with its reason.

    Binds a permissive policy first (an unbound policy is a loud programming error). A return is the
    certification of every item not named in it; a failed item raises.
    """
    sandbox.bind_policy(conformance_harness.permissive_policy())
    left_out: list[str] = []
    for item in _ITEMS:
        line = item.left_out(config)
        if line is None:
            await item.check(sandbox, config)
        else:
            logger.info("sandbox conformance of %s: %s", type(sandbox).__name__, line)
            left_out.append(line)
    return left_out
