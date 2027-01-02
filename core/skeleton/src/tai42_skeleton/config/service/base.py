"""The internal cross-mixin seam of the composed pipeline.

The shared seams the concrete :class:`ConfigService` wires in, the resolution methods the
validation mixin reaches through the assembled class's MRO, and the pipeline steps the mixins
reach on each other and on the concrete class, declared once so each mixin type-checks its sibling
calls. The concrete implementations live on the mixins and the concrete class.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from fastmcp.tools.base import Tool
    from tai42_contract.manifest import ExtensionElement

    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.config.service.exclusion import WriteSpan
    from tai42_skeleton.config.service.results import (
        PersistedChange,
        _FleetPublisher,
        _LiveSurfaceChecks,
        _ManifestStore,
        _ReloadAdmin,
    )
    from tai42_skeleton.manifest import Manifest


class _ConfigServiceBase(ABC):
    """The cross-mixin contract every pipeline concern mixin builds on.

    The shared seams the concrete :class:`ConfigService` holds, the resolution methods the
    validators call across the MRO, and the write steps the mixins call on each other and on the
    concrete class.
    """

    _config_manager: _ManifestStore
    _admin: _ReloadAdmin
    _bus: _FleetPublisher
    _live_surface_checks: _LiveSurfaceChecks
    _broadcasts: bool

    @abstractmethod
    def _resolve(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """The RESOLVED projection of a PRESERVED document.

        ``!ENV`` markers are materialized against the env judged at the call.
        """

    @abstractmethod
    def _read_preserved_manifest(self) -> dict[str, Any]:
        """The persisted manifest in its PRESERVED view, or an empty document when none exists yet."""

    @abstractmethod
    def _read_stored_env(self) -> dict[str, str]:
        """The stored env map, treating a never-written store as empty."""

    @abstractmethod
    def _stored_env_file(self) -> str | None:
        """The file the stored env is kept in, or ``None`` when the config manager keeps it elsewhere."""

    @abstractmethod
    def _converged_env(self, stored: Mapping[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The env a reload from the ``stored`` env under ``ownership`` leaves this process with."""

    @abstractmethod
    def effective_env(self, changes: Mapping[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The effective env an :meth:`ConfigService.apply_env_change` produces."""

    @abstractmethod
    def _effective_replace_env(self, profile_env: dict[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The effective env a profile REPLACE produces."""

    @abstractmethod
    def _write_exclusion(self) -> AbstractAsyncContextManager[WriteSpan]:
        """Hold the process-wide config-write lock, then the config store's exclusive write span."""

    @abstractmethod
    async def _census_at_start(
        self, writer: WorkerIdentity, op_name: str, *, targets: list[str] | None
    ) -> tuple[dict[str, int] | None, dict[str, tuple[WorkerKind, int]]]:
        """The census read once before the local apply: the expected membership and the pinned recycle targets."""

    @abstractmethod
    async def _build_and_persist(
        self,
        env: Mapping[str, str],
        read_document: Callable[[], dict[str, Any]],
        ownership: DeploymentOwnership,
        span: WriteSpan,
        *,
        revalidate: Callable[[], Awaitable[object]],
        persist: Callable[[], dict[str, Any] | None],
    ) -> PersistedChange:
        """Build this process's generation from the env and PRESERVED manifest a write leaves, then store the write."""

    @abstractmethod
    def _typed_projection(self, document: Mapping[str, Any], env: Mapping[str, str]) -> Manifest:
        """The ``Manifest`` of a PRESERVED document resolved against ``env``, its combos not dry-run."""

    @abstractmethod
    def _refuse_unbindable_combos(
        self,
        tool_extensions: Mapping[str, Sequence[Sequence[ExtensionElement]]],
        placed: Iterable[tuple[str, str, Sequence[ExtensionElement]]],
        served: Mapping[str, Tool],
    ) -> None:
        """Refuse extension combos, their settings resolved, that would not bind.

        ``tool_extensions`` is every combo by tool: two of one tool that make different branches of one
        name raise ``ValueError``. ``placed`` is each combo to dry-run as ``(path, tool, combo)``, over the
        tool ``served`` holds under its name: a refused one raises ``ValueError`` naming its path.
        """

    @abstractmethod
    def _refuse_unbound_extensions(self, document: Mapping[str, Any], env: Mapping[str, str]) -> None:
        """Refuse a ``document``, resolved against ``env``, that extends a tool it shows nothing binds."""

    @abstractmethod
    async def deployment_ownership(self, op_name: str) -> DeploymentOwnership:
        """The keys the deployment owns across the fleet for ``op_name``, read from the bus census."""

    @abstractmethod
    async def read_deployment_settings(self, op_name: str) -> dict[str, str]:
        """The settings the deployment holds now: the env every worker sharing the store converges to."""

    @abstractmethod
    async def _refuse_left_out_tools(
        self,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        ownership: DeploymentOwnership,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Refuse a write that stops picking a tool something still uses, or extends one it shows nothing binds."""
