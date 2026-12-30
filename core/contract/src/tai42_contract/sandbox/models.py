"""Vendor-neutral data shapes for the sandbox contract.

A sandbox is an isolated, disposable execution environment a consumer runs code
in. These models describe WHAT a session must be, never HOW a provider realizes
it: the provider maps each neutral field onto its runtime or REJECTS the ones it
cannot satisfy, exactly as the backend contract keeps the app runtime-agnostic.
A secret reaches a session through three channels and nothing else: ``spec.env`` at create, an
exec's ``env`` overlay and an exec's ``stdin``; the geometry knobs (``network`` / ``isolation``) are
neutral tiers each meaning one thing on every provider.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from datetime import datetime
from typing import Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, SecretStr, computed_field, field_validator, model_validator

# The network tier a session runs under, ordered open-ness weakest→strongest
# (``none`` < ``internal`` < ``egress``). Each tier means one thing on every provider, and
# every tier reaches the deployment's engine hosts: ``none`` reaches loopback, the resolver
# and the engine hosts and nothing else; ``internal`` the deployment's own private network
# (its services and name resolution) and the engine hosts, nothing else public; ``egress``
# the public internet (the allow-list's reach where one is set) and the engine hosts,
# nothing private of the deployment or its cluster. A provider that cannot hold a tier as
# it is meant refuses the spec at create.
SandboxNetwork = Literal["none", "internal", "egress"]

# The isolation tier a session runs under, ordered strength weakest→strongest
# (``none`` < ``container`` < ``vm``): ``none`` = no isolation (code runs directly
# on the host), ``container`` = OS/namespace-level isolation, ``vm`` =
# virtualization/kernel-level isolation. The provider maps each tier onto its
# runtime or REJECTS the ones it cannot satisfy; the vocabulary stays neutral,
# exactly as ``SandboxNetwork`` does.
SandboxIsolation = Literal["none", "container", "vm"]

# The durability tier of a session's workspace. ``persistent`` binds the session
# to durable disks named from ``workspace_key`` that survive sleep and reap;
# ``ephemeral`` gives one disk that dies with the session.
SandboxDurability = Literal["ephemeral", "persistent"]

# The durable disks of a ``persistent`` session, each named from its ``workspace_key``.
SandboxDisk = Literal["workspace", "home"]

# Every durable disk, the workspace first: the order a provider makes, reads and judges them in.
SANDBOX_DISKS: tuple[SandboxDisk, ...] = get_args(SandboxDisk)

# A session row's state in the ledger: ``creating`` while its create's claim holds it,
# ``running`` while its compute is up, ``asleep`` with its compute stopped and its disks kept.
SandboxSessionState = Literal["creating", "running", "asleep"]

# How an ``asleep`` row came to be so: ``sleep`` by the platform's own ``sleep_session``,
# ``recovered`` by the ledger's recovery, which records what it found beside it.
SandboxSleepCause = Literal["sleep", "recovered"]

# The kind of one workspace directory entry ``list_dir`` reports: ``dir`` a directory, ``file`` every
# other entry, a symbolic link or a device among them.
SandboxDirEntryKind = Literal["file", "dir"]

# A workspace key is embedded into provider resource names, so it is charset- and
# length-constrained to what those names admit.
WORKSPACE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# The platform's marker file at each disk's root: one line, the id the disks are named from.
# No files verb lists, serves or accepts a path at it.
SESSION_MARKER_NAME = ".tai42-session"


def check_home_path(value: str) -> str:
    """Admit ``value`` as a home disk's mount point: a normalized absolute path below the root."""
    if not value.startswith("/") or posixpath.normpath(value) != value or value == "/":
        raise ValueError(f"home_path must be a normalized absolute path below the root: {value!r}")
    return value


class PreparedEnvironmentPackages(BaseModel):
    """The packages a prepared environment installs on its base image, per package manager."""

    model_config = ConfigDict(extra="forbid")

    apt: list[str] = Field(default_factory=list)
    pip: list[str] = Field(default_factory=list)
    npm: list[str] = Field(default_factory=list)


class PreparedEnvironment(BaseModel):
    """An environment a provider prepares once and caches: an image, or a base image and its packages.

    ``cache_key`` is the platform's digest of the definition, never the caller's: a changed
    definition is a new key.
    """

    model_config = ConfigDict(extra="forbid")

    # The exact runnable image reference; or ``base_image`` with ``packages`` built on it once.
    image: str | None = None
    base_image: str | None = None
    packages: PreparedEnvironmentPackages = Field(default_factory=PreparedEnvironmentPackages)

    # The image user's home, where a persistent session's home disk mounts. What the image is,
    # not what is built: it is no part of ``cache_key``.
    home_path: str

    @field_validator("home_path")
    @classmethod
    def _check_home_path(cls, value: str) -> str:
        return check_home_path(value)

    @model_validator(mode="after")
    def _check_one_definition(self) -> Self:
        if (self.image is None) == (self.base_image is None):
            raise ValueError("a prepared environment names its image or its base_image, one of the two")
        if self.image is not None and (self.packages.apt or self.packages.pip or self.packages.npm):
            raise ValueError("packages are installed on a base_image; an image is used as it is")
        return self

    @computed_field
    @property
    def cache_key(self) -> str:
        """The sha256 digest of the definition's canonical JSON."""
        definition = {"image": self.image, "base_image": self.base_image, "packages": self.packages.model_dump()}
        canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


class PreparedEnvironmentRef(BaseModel):
    """The name of a prepared environment, which a session spec carries."""

    model_config = ConfigDict(extra="forbid")

    cache_key: str


class SandboxSessionSpec(BaseModel):
    """The requested shape of one sandbox session.

    The CONSUMER declares the session it needs; the provider maps each field onto
    its runtime or REJECTS with :class:`~tai42_contract.sandbox.SandboxSpecRejectedError`
    what it cannot honor — it never silently downgrades a request. A spec names its image
    or its prepared environment, one of the two, and a persistent spec names its
    ``workspace_key``. A field the spec does not have is refused by its name.
    """

    model_config = ConfigDict(extra="forbid")

    # The exact runnable image reference; the consumer pins it (a digest, never a
    # bare tag, is the consumer's rule).
    image: str | None = None

    # The prepared environment the session runs on, in place of ``image``.
    prepared_environment: PreparedEnvironmentRef | None = None

    # Stable identity of the workspace, charset-validated so a provider can embed it in
    # resource names. The disks' logical names are ``tai-sbx-<workspace_key>`` and
    # ``tai-sbx-<workspace_key>.home``; each provider maps them deterministically to its own
    # object names. An ephemeral spec that names none gets a fresh key unique to its create.
    workspace_key: str | None = None

    # ``persistent`` binds the session to durable disks that survive sleep and reap;
    # ``ephemeral`` gives one disk that dies with the session. The provider maps the tier
    # onto its runtime or REJECTS if it cannot honor ``persistent`` — never silently downgrades.
    durability: SandboxDurability

    # The base environment of every ``exec`` / ``exec_start`` in the session, injected into a
    # clean env (never the host env); a per-exec ``env=`` overlay overrides it on collision.
    # One of the three credential channels: every value is a secret, never logged, and the
    # provider delivers it so it is readable from neither its object description nor any
    # process list.
    env: dict[str, SecretStr] = Field(default_factory=dict)

    network: SandboxNetwork = "egress"

    # The host names the session's kind declares; every tier reaches the deployment's engine
    # hosts. ``[]`` for a kind declaring none.
    engine_hosts: list[str] = Field(default_factory=list)

    # The host names the way of the session's one sign-in credential expands to, reached by this
    # session alone whatever its tier. ``[]`` where no credential or no way host applies.
    way_hosts: list[str] = Field(default_factory=list)

    # The isolation level the session must run at. ``None`` INHERITS the operator
    # policy's isolation floor at the kit create seam; a set value REQUESTS
    # at-least-that level, validated against the floor there. The provider maps the
    # effective level onto its runtime or REJECTS if it cannot reach it.
    isolation: SandboxIsolation | None = None

    # Resource caps; the provider enforces them or REJECTS if it cannot — never
    # silently ignores.
    cpu: float | None = None
    memory_mb: int | None = None

    # The image user's home, an absolute path the caller names. A persistent session's second
    # durable disk mounts there, kept across sleeps; an ephemeral session's home is its
    # compute's own directory there and dies with it.
    home_path: str

    # The class of a persistent session's durable disks, a name only the provider reads; ``None``
    # takes the provider's own default. A provider that does not offer the facet REJECTS a spec
    # naming one.
    disk_class: str | None = Field(default=None, min_length=1)

    # The reap deadline for an idle session, in seconds; must be positive. ``None`` leaves the
    # session's lifetime to the consumer that owns it: the ledger never reaps it.
    ttl_seconds: int | None = Field(gt=0)

    # Consumer bookkeeping; providers must round-trip these.
    labels: dict[str, str] = Field(default_factory=dict)

    @field_validator("workspace_key")
    @classmethod
    def _check_workspace_key(cls, value: str | None) -> str | None:
        if value is not None and not WORKSPACE_KEY_RE.fullmatch(value):
            raise ValueError(f"workspace_key must match {WORKSPACE_KEY_RE.pattern}: {value!r}")
        return value

    @field_validator("home_path")
    @classmethod
    def _check_home_path(cls, value: str) -> str:
        return check_home_path(value)

    @model_validator(mode="after")
    def _check_identity(self) -> Self:
        if (self.image is None) == (self.prepared_environment is None):
            raise ValueError("a spec names its image or its prepared_environment, one of the two")
        if self.durability == "persistent" and self.workspace_key is None:
            raise ValueError("workspace_key: a persistent spec names the workspace its disks are named from")
        if self.durability != "persistent" and self.disk_class is not None:
            raise ValueError("disk_class: a disk class names a persistent spec's saved disks")
        return self


class ExecResult(BaseModel):
    """The outcome of a completed non-interactive ``exec``.

    ``output_truncated`` is set where the output passed the exec output bound: the process was
    ended there, and ``output_bytes_dropped`` counts the bytes past the bound.
    """

    exit_code: int
    stdout: str
    stderr: str
    output_truncated: bool = False
    output_bytes_dropped: int = Field(default=0, ge=0)


class SandboxResourceReading(BaseModel):
    """One resource of a session as its provider reports it: a value, or ``null`` with the reason."""

    value: float | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _check_value_or_reason(self) -> Self:
        if (self.value is None) == (self.reason is None):
            raise ValueError("a resource reading carries its value or the reason it has none, one of the two")
        return self


class SandboxSessionInfo(BaseModel):
    """The observable state of a session's ledger row, returned by ``info()`` / ``list_sessions()``."""

    id: str
    # The image reference the consumer requested at create (``spec.image``), round-tripped as
    # the REQUESTED reference, never an engine attestation of what is running; ``None`` where
    # the spec named a prepared environment, whose key is ``cache_key``.
    image: str | None
    cache_key: str | None = None
    workspace_key: str
    # The provider's ABSOLUTE root path for this session's workspace, the same value the
    # session exposes as its ``workspace_path``; ``None`` while the row is ``creating``.
    workspace_path: str | None
    durability: SandboxDurability
    state: SandboxSessionState
    # How an ``asleep`` row came to be so, and with ``recovered`` what the recovery found; both
    # ``None`` in any other state, the detail ``None`` with ``sleep``.
    state_cause: SandboxSleepCause | None = None
    state_detail: str | None = None
    created_at: datetime
    # The spec's TTL, which a touch moves ``expires_at`` by; both ``None`` for a session with no TTL.
    ttl_seconds: int | None
    expires_at: datetime | None
    # The cpu, in cores, and the memory, in megabytes, the session runs with.
    cpu: SandboxResourceReading
    memory: SandboxResourceReading
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_state_cause(self) -> Self:
        if self.state != "asleep":
            if self.state_cause is not None or self.state_detail is not None:
                raise ValueError("state_cause and state_detail are set on an asleep row only")
        elif self.state_cause is None:
            raise ValueError("an asleep row carries its state_cause")
        elif (self.state_cause == "recovered") != (self.state_detail is not None):
            raise ValueError("state_detail is the recovery's finding: set with recovered, null with sleep")
        return self


class SandboxDirEntry(BaseModel):
    """One entry of a workspace directory, as ``list_dir`` reports it."""

    name: str
    kind: SandboxDirEntryKind
    bytes: int = Field(ge=0)
    modified_at: datetime


class SandboxStreamChunk(BaseModel):
    """One interleaved output frame from an interactive ``exec_start``."""

    stream: Literal["stdout", "stderr"]
    data: bytes


class SandboxStreamExit(BaseModel):
    """The interactive iterator's final item, carrying the exec's exit code.

    ``output_truncated`` and ``output_bytes_dropped`` as on :class:`ExecResult`.
    """

    exit_code: int
    output_truncated: bool = False
    output_bytes_dropped: int = Field(default=0, ge=0)
