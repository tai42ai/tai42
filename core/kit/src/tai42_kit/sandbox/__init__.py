"""The sandbox session lifecycle, implemented once for every provider.

A provider implements only its runtime I/O — the primitives of
:class:`~tai42_kit.sandbox.provider_seam.ProviderPrimitives`, its objects carrying the kit's
:mod:`~tai42_kit.sandbox.markers` — by subclassing :class:`~tai42_kit.sandbox.base.ManagedSandbox` and
:class:`~tai42_kit.sandbox.session.ManagedSandboxSession`. Everything around that (the
durable Redis ledger and its claims, TTL bookkeeping, the verbs at the chokepoint, the kit
session every consumer receives with the exec and transfer bounds, the prepared
environments, the recovery, the ``TAI_SANDBOX_`` settings, and the SESSION-CREATE POLICY
CHOKEPOINT that enforces the operator-resolved :class:`SandboxPolicy` before any provider
primitive runs) lives here. A session is either ephemeral — its one disk dies with it — or
persistent, binding durable disks that survive sleep and reap; the tier is chosen per
session spec and honored uniformly across providers.
A provider whose execs run as host processes builds them on
:class:`~tai42_kit.sandbox.host_process.HostProcess` and its exec handle
:class:`~tai42_kit.sandbox.host_exec.HostExecHandle`, and runs a one-shot exec with
:func:`~tai42_kit.sandbox.host_exec.run_host_process`, and lists its computes through the
host-process compute record of :mod:`~tai42_kit.sandbox.host_compute_record`
(:func:`~tai42_kit.sandbox.host_compute_record.make_compute_directory`,
:func:`~tai42_kit.sandbox.host_compute_record.mint_compute_directory`,
:func:`~tai42_kit.sandbox.host_compute_record.compute_key_of`,
:func:`~tai42_kit.sandbox.host_compute_record.list_compute_directories`,
:func:`~tai42_kit.sandbox.host_compute_record.list_compute_directories_of_key`,
:func:`~tai42_kit.sandbox.host_compute_record.read_standing_computes`,
:func:`~tai42_kit.sandbox.host_compute_record.remove_compute_directory`,
:func:`~tai42_kit.sandbox.host_compute_record.remove_computes_left_on_key`,
:func:`~tai42_kit.sandbox.host_compute_record.list_compute_objects`,
:func:`~tai42_kit.sandbox.host_compute_record.destroy_recorded_compute`,
:func:`~tai42_kit.sandbox.host_compute_record.hold_directory_lock`), and keeps beside each
compute's record its session's facts (:mod:`~tai42_kit.sandbox.host_session_facts`). A provider whose
compute is held by a holder process starts it with :func:`~tai42_kit.sandbox.holder_start.start_holder`. Every
interactive exec handle is bounded by the one :class:`~tai42_kit.sandbox.exec_deadline.ExecDeadline`
its exec fixes as it starts, and by nothing where the exec is started with no deadline.
Both one-shot runners below end the exec at the exec output bound as at its timeout, the output
kept to the bound in a :class:`~tai42_kit.sandbox.exec_bounds.OneShotOutput`.
A provider whose execs run inside a
container and are killed through a sibling exec runs them under the scripts of
:mod:`~tai42_kit.sandbox.exec_group_scripts` and
:mod:`~tai42_kit.sandbox.exec_status_scripts`, composes a scan of its own for the processes
holding a file from the shell functions of :mod:`~tai42_kit.sandbox.open_file_scan`, reports each kill as a
:class:`~tai42_kit.sandbox.exec_kill.KillResult`
(:func:`~tai42_kit.sandbox.exec_status_scripts.kill_report`), runs a one-shot exec with
:func:`~tai42_kit.sandbox.sibling_kill_one_shot.run_one_shot`, and builds its exec handle on
:class:`~tai42_kit.sandbox.sibling_kill_handle.SiblingKillExecHandle`; it imports them from
those modules, which this package does not load, so a host-process provider never loads them.
Every provider feeds a one-shot exec's stdin while it reads the exec's output, with
:func:`~tai42_kit.sandbox.stdin_feed.read_while_feeding`. A provider that prepares environments installs a
definition's packages under its mount with the commands of
:func:`~tai42_kit.sandbox.environment.materialisation_commands`, whose commands' directories
:func:`~tai42_kit.sandbox.environment.path_entries` names. Cleanup that must finish though its
caller is cancelled (a cleanup kill, the teardown of a half-built session) is awaited through
:func:`~tai42_kit.utils.uncancellable_wait.wait_through_cancellation`, or, once the caller
failed or was cancelled, run within a bound with the failure raised after it through
:func:`~tai42_kit.utils.uncancellable_wait.finish_after_failure`.

It lives in kit and not the skeleton because a provider plugin may not import the
skeleton, and not the contract because the contract carries no logic. Kit is the
only package both a plugin and the skeleton may import. ``SandboxPolicy`` and its
ordering helpers are CONTRACT-defined (the contract cannot import the kit); the
kit imports and CONSUMES them at the chokepoint.
"""

from tai42_kit.sandbox.base import ManagedSandbox, image_of, workspace_key_of
from tai42_kit.sandbox.claims import ClaimLostError, ClaimRenewal
from tai42_kit.sandbox.conformance import SANDBOX_CONFORMANCE_ITEMS, SandboxConformanceItem, run_sandbox_conformance
from tai42_kit.sandbox.conformance_harness import (
    Endpoint,
    EnvironmentTemplate,
    NetworkProbe,
    SandboxConformanceConfig,
    permissive_policy,
)
from tai42_kit.sandbox.create_checks import check_reach
from tai42_kit.sandbox.exec_deadline import ExecDeadline
from tai42_kit.sandbox.fallen_compute import remove_fallen_compute
from tai42_kit.sandbox.holder_start import StartedHolder, start_holder
from tai42_kit.sandbox.host_compute_record import (
    ComputeHolder,
    ComputeRecord,
    ComputeState,
    MadeCompute,
    StandingCompute,
    compute_directory_of,
    compute_key_of,
    destroy_recorded_compute,
    hold_directory_lock,
    list_compute_directories,
    list_compute_directories_of_key,
    list_compute_objects,
    make_compute_directory,
    mint_compute_directory,
    read_standing_computes,
    remove_compute_directory,
    remove_computes_left_on_key,
    write_compute_record,
)
from tai42_kit.sandbox.host_exec import HostExecHandle, run_host_process
from tai42_kit.sandbox.host_process import HostProcess
from tai42_kit.sandbox.host_session_facts import SessionFacts, read_session_facts, write_session_facts
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.markers import (
    MARKER_DURABILITY,
    MARKER_ENVIRONMENT,
    MARKER_NETWORK,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WAY_HOSTS,
    MARKER_WORKSPACE,
    PRESENCE_MARKER,
    ComputeMarkers,
    DiskMarkers,
    EnvironmentMarkers,
    way_hosts_of,
)
from tai42_kit.sandbox.network import PRIVATE_RANGES, NetfilterRule, PublicReach, ReachEntry, ReachPolicy, tier_rules
from tai42_kit.sandbox.provider_seam import (
    ListedCompute,
    ListedEnvironment,
    ProviderObject,
    ProviderPrimitives,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
)
from tai42_kit.sandbox.reach_in_force import (
    EngineHostsReader,
    apply_reach,
    public_reach_in_force_is_list,
    put_reach_in_force,
    reach_in_force,
)
from tai42_kit.sandbox.session import ManagedSandboxSession
from tai42_kit.sandbox.settings import SandboxDispatchSettings, SandboxSettings, sandbox_settings
from tai42_kit.sandbox.stdin_feed import read_while_feeding

__all__ = [
    "MARKER_DURABILITY",
    "MARKER_ENVIRONMENT",
    "MARKER_NETWORK",
    "MARKER_ROW",
    "MARKER_SANDBOX",
    "MARKER_WAY_HOSTS",
    "MARKER_WORKSPACE",
    "PRESENCE_MARKER",
    "PRIVATE_RANGES",
    "SANDBOX_CONFORMANCE_ITEMS",
    "ClaimLostError",
    "ClaimRenewal",
    "ComputeHolder",
    "ComputeMarkers",
    "ComputeRecord",
    "ComputeState",
    "DiskMarkers",
    "Endpoint",
    "EngineHostsReader",
    "EnvironmentMarkers",
    "EnvironmentTemplate",
    "ExecDeadline",
    "HostExecHandle",
    "HostProcess",
    "KitSandboxSession",
    "ListedCompute",
    "ListedEnvironment",
    "MadeCompute",
    "ManagedSandbox",
    "ManagedSandboxSession",
    "NetfilterRule",
    "NetworkProbe",
    "ProviderObject",
    "ProviderPrimitives",
    "ProviderRef",
    "PublicReach",
    "ReachEntry",
    "ReachPolicy",
    "ReadyEnvironment",
    "SandboxConformanceConfig",
    "SandboxConformanceItem",
    "SandboxDiskGoneError",
    "SandboxDispatchSettings",
    "SandboxSettings",
    "SessionFacts",
    "StandingCompute",
    "StartedHolder",
    "apply_reach",
    "check_reach",
    "compute_directory_of",
    "compute_key_of",
    "destroy_recorded_compute",
    "hold_directory_lock",
    "image_of",
    "list_compute_directories",
    "list_compute_directories_of_key",
    "list_compute_objects",
    "make_compute_directory",
    "mint_compute_directory",
    "permissive_policy",
    "public_reach_in_force_is_list",
    "put_reach_in_force",
    "reach_in_force",
    "read_session_facts",
    "read_standing_computes",
    "read_while_feeding",
    "remove_compute_directory",
    "remove_computes_left_on_key",
    "remove_fallen_compute",
    "run_host_process",
    "run_sandbox_conformance",
    "sandbox_settings",
    "start_holder",
    "tier_rules",
    "way_hosts_of",
    "workspace_key_of",
    "write_compute_record",
    "write_session_facts",
]
