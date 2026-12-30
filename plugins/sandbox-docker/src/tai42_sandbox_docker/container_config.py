"""A session's container as the engine is asked for it: its name, volumes' names, create payload and list filter."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from typing import Any, NamedTuple

from tai42_contract.sandbox import SandboxDisk, SandboxDurability, SandboxSessionSpec, SandboxSpecRejectedError
from tai42_kit.sandbox import ComputeMarkers, ReadyEnvironment, image_of, workspace_key_of

from tai42_sandbox_docker.exec_control import PRIVATE_DIR_PATH
from tai42_sandbox_docker.sessions import WORKSPACE_PATH
from tai42_sandbox_docker.tier_networks import TIER_NETWORKS

# The label holding the container's MAC address. The engine forgets a stopped container's address,
# so the label is its one record.
MARKER_MAC = "tai42.sandbox.docker.mac"

# The label holding the id of the create that made a volume. The engine's create of a name that
# stands gives back that volume as it stands, so a create reads its own id back only where it made it.
MARKER_MAKE = "tai42.sandbox.docker.make"

# The stem of the engine name of every object of a key. A key carries no ``.``, so the parts
# joined with it never read as another key's.
_NAME_PREFIX = "tai-sbx."

# The idle command: real work is driven through the exec API, never the container's main
# process, so the command the engine's init starts just sleeps and keeps the session container
# alive. It is the container's entrypoint: an image's own entrypoint would take it as arguments.
IDLE_COMMAND = ("sleep", "infinity")

_NANO = 1_000_000_000
_MEBI = 1024 * 1024


def container_name(workspace_key: str, durability: SandboxDurability) -> str:
    """The engine name of a container of ``workspace_key``.

    A persistent key has one name, so the engine refuses it a second container; an ephemeral
    container's name is drawn anew at each call.
    """
    name = f"{_NAME_PREFIX}{workspace_key}"
    return name if durability == "persistent" else f"{name}.{secrets.token_hex(4)}"


def volume_name(workspace_key: str, disk: SandboxDisk) -> str:
    """The engine volume name of ``workspace_key``'s durable ``disk``."""
    return f"{_NAME_PREFIX}{workspace_key}.{disk}"


def workspace_volume_name(workspace_key: str) -> str:
    """The engine volume name of ``workspace_key``'s workspace disk."""
    return volume_name(workspace_key, "workspace")


def home_volume_name(workspace_key: str) -> str:
    """The engine volume name of ``workspace_key``'s home disk."""
    return volume_name(workspace_key, "home")


def random_mac_address() -> str:
    """A random locally administered unicast MAC address."""
    first, *rest = secrets.token_bytes(6)
    # Of the first octet, bit 1 set marks a locally administered address and bit 0 clear a unicast one.
    return ":".join(f"{octet:02x}" for octet in ((first & 0b11111100) | 0b10, *rest))


def session_image(spec: SandboxSessionSpec, environment: ReadyEnvironment | None) -> str:
    """The image a session of ``spec`` runs: its prepared ``environment``'s where it names one, else its own."""
    if environment is not None:
        return str(environment.provider_ref["image"])
    return image_of(spec)


def build_container_config(
    spec: SandboxSessionSpec,
    *,
    image: str,
    image_user: str,
    markers: ComputeMarkers,
    mac_address: str,
    default_cpu: float | None = None,
    default_memory_mb: int | None = None,
) -> dict[str, Any]:
    """Map a policy-resolved :class:`SandboxSessionSpec` onto the engine ContainerCreate payload running ``image``.

    The container names ``image_user``, the image's own; where that is ``""`` it names root, whom the engine runs it as
    anyway, since the engine gives an archive's entries only to a user the container names. Root is named by number: an
    image may hold no ``/etc/passwd``.

    Rejects what the provider cannot enforce. Hardening is stamped on EVERY container
    (``no-new-privileges``, all capabilities dropped, never privileged, a writable rootfs only so
    ``/workspace`` is writable), and the mount set is exactly the session's own volumes and
    the platform's private ``tmpfs``. The spec's
    env is in no part of the payload, which the engine shows to whoever inspects the container.
    """
    network = TIER_NETWORKS[spec.network].name
    return {
        "Image": image,
        "User": image_user or "0",
        "Entrypoint": list(IDLE_COMMAND),
        "Cmd": [],
        "WorkingDir": WORKSPACE_PATH,
        "Labels": {**markers.as_text(), MARKER_MAC: mac_address},
        "HostConfig": _host_config(spec, markers.workspace_key, network, default_cpu, default_memory_mb),
        "NetworkingConfig": {"EndpointsConfig": {network: {"MacAddress": mac_address}}},
    }


def refuse_unenforceable(
    spec: SandboxSessionSpec, *, default_cpu: float | None = None, default_memory_mb: int | None = None
) -> None:
    """Raise the refusal of what in ``spec`` the engine cannot enforce, as :func:`build_container_config` would."""
    _host_config(spec, workspace_key_of(spec), TIER_NETWORKS[spec.network].name, default_cpu, default_memory_mb)


class EngineCaps(NamedTuple):
    """Which caps an engine applies to a container."""

    cpu: bool
    memory: bool


def engine_caps(info: Mapping[str, Any]) -> EngineCaps:
    """The caps the engine whose ``info`` answer is given applies; an answer that does not say raises."""
    return EngineCaps(cpu=bool(info["CPUCfsQuota"]), memory=bool(info["MemoryLimit"]))


def effective_caps(
    cpu: float | None, memory_mb: int | None, default_cpu: float | None, default_memory_mb: int | None
) -> tuple[float | None, int | None]:
    """The caps a session runs under: each asked value, else its default."""
    return (cpu if cpu is not None else default_cpu, memory_mb if memory_mb is not None else default_memory_mb)


def refuse_unheld_by_engine(cpu: float | None, memory_mb: int | None, *, held: EngineCaps) -> None:
    """Raise the refusal naming each of the effective caps ``held`` lacks.

    The engine takes a cap it does not hold, applies nothing and reports it back as asked.
    """
    unheld = []
    if cpu is not None and not held.cpu:
        unheld.append(f"cpu {cpu!r} (CPUCfsQuota false)")
    if memory_mb is not None and not held.memory:
        unheld.append(f"memory_mb {memory_mb!r} (MemoryLimit false)")
    if unheld:
        raise SandboxSpecRejectedError(f"the Docker engine cannot enforce {', '.join(unheld)}")


def reported_caps(host_config: dict[str, Any]) -> tuple[float | None, float | None]:
    """The cpu, in cores, and the memory, in megabytes, a container's inspected ``HostConfig`` caps it at.

    The engine reports an absent cap as ``0``, read here as ``None``.
    """
    nanocpus, memory_bytes = host_config.get("NanoCpus") or 0, host_config.get("Memory") or 0
    return (nanocpus / _NANO if nanocpus else None, memory_bytes / _MEBI if memory_bytes else None)


def label_filter(label: str) -> str:
    """The engine list filter selecting resources carrying ``label`` (``name`` or ``name=value``)."""
    return json.dumps({"label": [label]})


def _host_config(
    spec: SandboxSessionSpec,
    workspace_key: str,
    network_mode: str,
    default_cpu: float | None,
    default_memory_mb: int | None,
) -> dict[str, Any]:
    host_config: dict[str, Any] = {
        "SecurityOpt": ["no-new-privileges"],
        "CapDrop": ["ALL"],
        "Privileged": False,
        "ReadonlyRootfs": False,
        "NetworkMode": network_mode,
        "Mounts": _disk_mounts(spec, workspace_key),
        # Writable by any user an image runs as.
        "Tmpfs": {PRIVATE_DIR_PATH: "mode=1777"},
        # The engine's init runs as PID 1 and starts the idle command: it reaps every process
        # reparented to it, as the anchor of each exec's process group and any process an exec
        # leaves behind once it ends.
        "Init": True,
    }
    cpu, memory_mb = effective_caps(spec.cpu, spec.memory_mb, default_cpu, default_memory_mb)
    if cpu is not None:
        host_config["NanoCpus"] = _nanocpus(cpu)
    if memory_mb is not None:
        host_config["Memory"] = _memory_bytes(memory_mb)
    return host_config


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


def _disk_mounts(spec: SandboxSessionSpec, workspace_key: str) -> list[dict[str, Any]]:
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
    return [
        _volume_mount(workspace_volume_name(workspace_key), WORKSPACE_PATH),
        _volume_mount(home_volume_name(workspace_key), spec.home_path),
    ]


def _volume_mount(source: str, target: str) -> dict[str, Any]:
    return {"Target": target, "Source": source, "Type": "volume", "ReadOnly": False}
