"""Manifest/env resolution and the secret seal.

Materialize a PRESERVED document's ``!ENV`` markers for validation and the seal, read the persisted
manifest/env, and derive the env the store converges a worker to and the effective env a change or
profile replace would produce.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, Final

import yaml
from ruamel.yaml.error import YAMLError
from tai42_kit.settings import env_file_reads_suspended, judged_settings_env

from tai42_skeleton.app.applied_env import applied_env_keys
from tai42_skeleton.config.boundary import EnvKeyClasses
from tai42_skeleton.config.deployment_env import DeploymentOwnership, deployment_env_value
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.marker_resolution import resolved_document
from tai42_skeleton.config.secret_seal import MarkedDocument, seal_resolved_secrets
from tai42_skeleton.config.service.base import _ConfigServiceBase

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

logger = logging.getLogger(__name__)

#: What reading or resolving a document raises for the text it holds: its two YAML readers' errors and
#: those of a value that does not convert. An ``OSError`` of the store is none of them and is raised.
_DOCUMENT_FAULTS: Final = (YAMLError, yaml.YAMLError, TypeError, ValueError, LookupError, AttributeError)


class _ResolutionMixin(_ConfigServiceBase):
    """The one resolution the pipeline uses for both validation and the secret seal.

    Plus the persisted-store reads and the effective-env derivations.
    """

    def _resolve(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """The RESOLVED projection of a PRESERVED document — ``!ENV`` markers materialized against the env.

        The env is the one judged in the block it is called in (:func:`_environ`), structure otherwise
        intact. The one resolution the pipeline uses for both validation and the secret seal. A value
        its YAML tag does not take is an ``InvalidManifestError``, which never holds the value.
        """
        return resolved_document(document, "the manifest")

    def _seal_secrets(
        self, document: dict[str, Any], current_preserved: Mapping[str, Any], env: Mapping[str, str]
    ) -> None:
        """Seal *document* in place against the current manifest before it persists.

        *current_preserved* is the CURRENT manifest in its preserved view (``!ENV``
        markers) — the pre-mutation document for :meth:`ConfigService.apply_change`, the
        persisted manifest for :meth:`ConfigService.apply_replace`; what is put back and what is
        refused: :func:`~tai42_skeleton.config.secret_seal.seal_resolved_secrets`. ``env`` is the env
        every worker converges to, so a worker behind on a changed secret knows its new value.
        """
        with _environ(env, stored_env_file=self._stored_env_file()):
            expanded = self._resolve(current_preserved)
        seal_resolved_secrets(document, MarkedDocument(current_preserved, expanded), env)

    def _read_preserved_manifest(self) -> dict[str, Any]:
        """The persisted manifest in its PRESERVED view, or an empty document when none exists yet.

        A deployment with no manifest registers no backend, so the env-change invariant has nothing to reject.
        """
        try:
            return self._config_manager.read_manifest_preserved()
        except FileNotFoundError:
            return {}

    def _read_replaced_manifest(self, env: Mapping[str, str]) -> dict[str, Any]:
        """The persisted manifest, in its PRESERVED view, that a whole-document replace is judged against.

        One that does not parse, or whose markers do not resolve against ``env``, stands as an empty
        document and its fault is logged, since the fault is not the posted document's.
        """
        try:
            document = self._read_preserved_manifest()
            with _environ(env, stored_env_file=self._stored_env_file()):
                self._resolve(document)
        except _DOCUMENT_FAULTS:
            logger.warning("the stored manifest does not read; this replace takes it for an empty one", exc_info=True)
            return {}
        return document

    def _converged_env(self, stored: Mapping[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The env a reload from the ``stored`` env under ``ownership`` leaves this process with.

        The reload's apply, made on a stored env this process may not have applied yet: a key
        the last env apply set that the reload no longer applies (``stored`` no longer holds it,
        or ``ownership`` names it) returns to its deployment value when the deployment env
        carried one and is dropped otherwise, the stored keys ``ownership`` does not name
        overlay the rest, and process env the store never owned stays. Every worker sharing the
        store converges to this env at its next reload, so a change that validates against it
        holds on every worker.
        """
        applied = {key: value for key, value in stored.items() if not ownership.owns(key)}
        effective = _without_stored_keys(os.environ, set(applied_env_keys() - applied.keys()))
        effective.update(applied)
        return effective

    def effective_env(self, changes: Mapping[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The effective env an :meth:`ConfigService.apply_env_change` produces, as the reloaded process sees it.

        The stored env is merged with ``changes`` (empties are dropped — the store
        filters them), then applied onto the env the stored env converges this process to
        (:meth:`_converged_env`) the way a reload applies it: a key the deployment sets keeps
        the deployment's value, and a key the change empties is treated as removed (returning
        to its deployment value when the deployment env carried one), so a bus-removing change
        is visible to the invariant.
        """
        stored = self._read_stored_env()
        removed = {key for key, value in changes.items() if value == "" and not ownership.owns(key)}
        merged = {key: value for key, value in {**stored, **changes}.items() if value != ""}
        effective = _without_stored_keys(self._converged_env(stored, ownership), removed)
        effective.update({key: value for key, value in merged.items() if not ownership.owns(key)})
        return effective

    def _effective_replace_env(self, profile_env: dict[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        """The effective env a profile REPLACE produces, as the reloaded process would see it.

        The profile env becomes the WHOLE stored env — keys the profile omits are
        DELETED — while the deployment X band is carried untouched from the current
        process env (X keys never enter a profile). Starting from the env the stored env
        converges this process to (:meth:`_converged_env`), the old stored keys drop out
        (returning to their deployment value when the deployment env carried one), the
        profile keys the deployment does not set overlay, and the carried X band overlays
        last; a key the deployment sets keeps the deployment's value, and system env the
        store never owned is left in place.
        """
        stored = self._read_stored_env()
        classes = EnvKeyClasses()
        carried = {key: value for key, value in os.environ.items() if classes.x_band(key)}
        effective = _without_stored_keys(
            self._converged_env(stored, ownership), {key for key in stored if not ownership.owns(key)}
        )
        effective.update({key: value for key, value in profile_env.items() if not ownership.owns(key)})
        effective.update(carried)
        return effective

    def _read_stored_env(self) -> dict[str, str]:
        """The stored env map, treating a never-written store as empty."""
        try:
            return self._config_manager.read_env()
        except FileNotFoundError:
            return {}

    def _stored_env_file(self) -> str | None:
        """The file the stored env is kept in, or ``None`` when the config manager keeps it elsewhere."""
        manager = self._config_manager
        return manager.env_path if isinstance(manager, FileConfigManager) else None


def _without_stored_keys(env: Mapping[str, str], keys: set[str]) -> dict[str, str]:
    """``env`` with the applied stored ``keys`` undone, as a reload's removed-key reconciliation undoes them.

    A key returns to its deployment value when the deployment env carried one, and is dropped otherwise.
    """
    effective = {key: value for key, value in env.items() if key not in keys}
    for key in keys:
        deployed = deployment_env_value(key)
        if deployed is not None:
            effective[key] = deployed
    return effective


@contextmanager
def _environ(env: Mapping[str, str], *, stored_env_file: str | None) -> Iterator[None]:
    """Judge ``env`` as the whole env for the duration of the block; the process's own env is untouched.

    A manifest's ``!ENV`` markers (:meth:`_ResolutionMixin._resolve`) and every settings class built
    in the block read ``env``, while a tool running beside it reads the process's settings.
    ``env`` carries the post-change stored env, so no settings construction reads
    ``stored_env_file`` (the stored env file, when the stored env is kept in one) inside the
    block: its contents are the pre-change stored env. Every other env file a settings class
    declares is still read, as the processes keep reading it after the change.
    """
    suspended = nullcontext() if stored_env_file is None else env_file_reads_suspended(stored_env_file)
    with judged_settings_env(env), suspended:
        yield
