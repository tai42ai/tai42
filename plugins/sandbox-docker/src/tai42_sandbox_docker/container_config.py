"""A session's container as the engine is asked for it: its volumes' names, its create payload and its list filter."""

from __future__ import annotations

import json
from typing import Any

from tai42_contract.sandbox import SandboxNetwork, SandboxSessionSpec, SandboxSpecRejectedError
from tai42_kit.sandbox import image_of, workspace_key_of

from tai42_sandbox_docker.sessions import WORKSPACE_PATH

# The stem of a persistent session's durable volume names, keyed by ``workspace_key`` so every
# create on one key binds the same two volumes.
RESOURCE_PREFIX = "tai-sbx-"

# The idle command: real work is driven through the exec API, never the container's main
# process, so the command the engine's init starts just sleeps and keeps the session container
# alive.
IDLE_COMMAND = ("sleep", "infinity")

# The isolated inner bridge a ``network="internal"`` session joins — a docker network
# created with the ``internal`` flag has no gateway to the outside.
INTERNAL_NETWORK = "tai-sbx-internal"

# The neutral network tier → engine NetworkMode. ``egress`` joins the engine's default
# NAT'd bridge (the deployment's egress firewall NATs it out); ``internal`` joins an isolated
# bridge with no external routing; ``none`` attaches no network beyond loopback.
NETWORK_MODES: dict[SandboxNetwork, str] = {"none": "none", "egress": "bridge", "internal": INTERNAL_NETWORK}

_NANO = 1_000_000_000
_MEBI = 1024 * 1024


def volume_name(workspace_key: str) -> str:
    """The deterministic engine volume name of ``workspace_key``'s workspace disk."""
    return f"{RESOURCE_PREFIX}{workspace_key}"


def home_volume_name(workspace_key: str) -> str:
    """The deterministic engine volume name of ``workspace_key``'s home disk; a key carries no ``.``."""
    return f"{volume_name(workspace_key)}.home"


def _nanocpus(cpu: float) -> int:
    nanocpus = round(cpu * _NANO)
    if nanocpus <= 0:
        raise SandboxSpecRejectedError(f"cpu cap {cpu!r} is not a positive value the engine can enforce")
    return nanocpus


def _memory_bytes(memory_mb: int) -> int:
    memory_bytes = int(memory_mb) * _MEBI
    if memory_bytes <= 0:
        raise SandboxSpecRejectedError(f"memory_mb cap {memory_mb!r} is not a positive value the engine can enforce")
    return memory_bytes


def _volume_mount(source: str, target: str) -> dict[str, Any]:
    return {"Target": target, "Source": source, "Type": "volume", "ReadOnly": False}


def _disk_mounts(spec: SandboxSessionSpec) -> list[dict[str, Any]]:
    """The mounts a session gets, all its own volumes: no host bind mount of any path is ever produced.

    A persistent session binds its key's two named volumes, the workspace's at
    :data:`WORKSPACE_PATH` and the home's at the spec's ``home_path``. An ephemeral one binds one
    anonymous workspace volume (empty ``Source``) removed with the container; its home is the
    image's own.
    """
    if spec.durability != "persistent":
        return [_volume_mount("", WORKSPACE_PATH)]
    if spec.home_path == WORKSPACE_PATH:
        raise SandboxSpecRejectedError(
            f"provider cannot mount the home disk at home_path {spec.home_path!r}: the workspace disk is mounted there"
        )
    key = workspace_key_of(spec)
    return [_volume_mount(volume_name(key), WORKSPACE_PATH), _volume_mount(home_volume_name(key), spec.home_path)]


def build_container_config(
    spec: SandboxSessionSpec,
    *,
    default_cpu: float | None = None,
    default_memory_mb: int | None = None,
) -> dict[str, Any]:
    """Map a policy-resolved :class:`SandboxSessionSpec` onto the engine ContainerCreate payload, or REJECT it.

    Rejects what the provider cannot enforce.
    Hardening is stamped on EVERY container (``no-new-privileges``, all capabilities
    dropped, never privileged, a writable rootfs only so ``/workspace`` is writable),
    and the mount set is exactly the session's own volumes. The engine's init is the
    container's main process, reaping what the execs leave behind.
    """
    image = image_of(spec)

    host_config: dict[str, Any] = {
        "SecurityOpt": ["no-new-privileges"],
        "CapDrop": ["ALL"],
        "Privileged": False,
        "ReadonlyRootfs": False,
        "NetworkMode": NETWORK_MODES[spec.network],
        "Mounts": _disk_mounts(spec),
        # The engine's init runs as PID 1 and starts the idle command: it reaps every process
        # reparented to it, as the anchor of each exec's process group and any process an exec
        # leaves behind once it ends.
        "Init": True,
    }

    cpu = spec.cpu if spec.cpu is not None else default_cpu
    if cpu is not None:
        host_config["NanoCpus"] = _nanocpus(cpu)
    memory_mb = spec.memory_mb if spec.memory_mb is not None else default_memory_mb
    if memory_mb is not None:
        host_config["Memory"] = _memory_bytes(memory_mb)

    return {
        "Image": image,
        "Cmd": list(IDLE_COMMAND),
        "WorkingDir": WORKSPACE_PATH,
        "Labels": dict(spec.labels),
        "HostConfig": host_config,
    }


def label_filter(label: str) -> str:
    """The engine list filter selecting resources carrying ``label`` (``name`` or ``name=value``)."""
    return json.dumps({"label": [label]})
