"""Validation on the resolved projection of a manifest / env / profile-replace change.

Covers the pydantic ``Manifest`` schema, the boundary refusals (X-band, unknown owned-prefix
settings, key material, a key the deployment sets, an unrecyclable change, dangling ``!ENV``,
incomplete admin pair, a value its settings group refuses, a setting naming a stored file
not shared with everyone, a loaded kind's sign-in fall-back value that is no credential of its
item's connector, an installed kind's connections setting value its entries' schema refuses),
the backend-needs-bus and backend-needs-hooks-store invariants in both directions, the workers-need-shared-stores
invariants (a multi-worker server keeps its sub-MCP registration store and hooks registry
shared), and the apply-window invariant (a bus-enabled config's fleet apply window covers the
retire's drain floor) against the post-change env.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError
from tai42_kit.db import named_database_settings
from tai42_kit.llm.checkpoint import default_checkpoint_connection
from tai42_kit.model_refusals import refusals_text
from tai42_kit.settings import SettingValueRefusal, present_env_value, settings_value_refusals

from tai42_skeleton.app.boot_rules import (
    check_apply_window_covers_drain,
    check_backend_needs_bus,
    check_backend_needs_hooks_store,
    check_workers_need_bus,
    check_workers_need_hooks_store,
    check_workers_need_sub_mcp_store,
    declared_drain_budgets,
    serve_workers,
)
from tai42_skeleton.app.bus_settings import BusSettings
from tai42_skeleton.app.epoch import Epoch, current_epoch_or_none
from tai42_skeleton.config.boundary import (
    ENV_KEY_RE,
    refuse_colliding_spellings,
    refuse_dangling_env_markers,
    refuse_deployment_owned,
    refuse_incomplete_admin_pair,
    refuse_key_material,
    refuse_unrecyclable_env_change,
    refuse_x_band,
)
from tai42_skeleton.config.errors import ManifestSchemaError
from tai42_skeleton.config.service.base import _ConfigServiceBase
from tai42_skeleton.config.service.resolution import _environ
from tai42_skeleton.config.service.titles import refuse_unsound_titles
from tai42_skeleton.db.discovery import manifest_plugin_specs
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import distribution_map_or_refusal
from tai42_skeleton.marketplace.row_connectors import refuse_tools_rows_missing_their_connector
from tai42_skeleton.operations.reference_check import as_template_ref, reference_fault_lines
from tai42_skeleton.operations.reference_graph import setting_references
from tai42_skeleton.sessions.connection_entries import refuse_invalid_connection_entries
from tai42_skeleton.sessions.signin_fallback import refuse_invalid_signin_fallbacks
from tai42_skeleton.settings.owned_settings import refuse_unknown_owned_env_write
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.sub_mcp.settings import SubMcpSettings
from tai42_skeleton.template.stored_refs import StoredRefSetting, stored_ref_settings
from tai42_skeleton.tools.binding.branch import refuse_ambiguous_branches
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding.surface import tool_surface_generation

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from fastmcp.tools.base import Tool
    from pydantic_settings import BaseSettings
    from tai42_contract.manifest import ExtensionElement
    from tai42_contract.plugins import PluginSpec
    from tai42_contract.tools import TemplateRef

    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.config.service.exclusion import WriteSpan
    from tai42_skeleton.marketplace.installed_packages import InstalledPackages

logger = logging.getLogger(__name__)

#: The name a settings write's hold of the stored files its env names is released under.
STORED_FILES_HOLD: Final = "the stored files' records hold"


def validated_manifest(resolved: Mapping[str, Any], written: Mapping[str, Any]) -> Manifest:
    """``resolved`` validated as ``Manifest``; a schema break is a ``ManifestSchemaError`` (:func:`refusals_text`).

    ``written`` is the same document with its ``!ENV`` markers kept, so the refusal tells no value a marker
    gave. A key nothing declares is named with its place.
    """
    try:
        return Manifest.model_validate(resolved)
    except ValidationError as exc:
        raise ManifestSchemaError(refusals_text(Manifest, exc, given=written, markers=True)) from None


def _stored_after(stored: Mapping[str, str], changes: Mapping[str, str]) -> dict[str, str]:
    """The env a merge of ``changes`` into ``stored`` would store.

    An empty value removes its key (the store drops empties).
    """
    return {key: value for key, value in {**stored, **changes}.items() if value != ""}


def _refuse_unrecyclable_merge(
    stored: Mapping[str, str], changes: Mapping[str, str], ownership: DeploymentOwnership
) -> None:
    """Refuse an env merge no recycle can carry; the env the merge would store is :func:`_stored_after`."""
    refuse_unrecyclable_env_change(stored, _stored_after(stored, changes), ownership, change="this env change")


def _refuse_malformed(written: Mapping[str, str]) -> None:
    """Refuse a setting of ``written`` whose name is no variable's or whose value the env of a process cannot hold.

    An empty value removes its name and is not set. Raises ``ValueError`` naming the setting, never its value.
    """
    for name, value in written.items():
        if value == "":
            continue
        if not ENV_KEY_RE.fullmatch(name):
            raise ValueError(f"setting {name!r}: a name must match {ENV_KEY_RE.pattern}")
        if not _is_env_text(value):
            raise ValueError(f"setting {name}: its value holds a NUL character or one the environment cannot hold")


def _is_env_text(text: str) -> bool:
    try:
        return b"\0" not in os.fsencode(text)
    except UnicodeEncodeError:
        return False


def _refuse_stored_env_write(
    written: Mapping[str, str],
    stored: Mapping[str, str],
    after: Mapping[str, str],
    ownership: DeploymentOwnership,
    *,
    source: str,
    puts_back_what_stood: bool = False,
) -> None:
    """Refuse what every write of the stored env is refused for, before anything is written.

    ``written`` is the write's declared payload, ``stored`` the stored env it is judged against
    and ``after`` the stored env it would leave. Refuses, in order: a malformed name or a value no
    process env can hold; an X-band key in ``written``;
    a key under an owned prefix no setting accepts; an ``after`` that sets one name under two
    spellings (named by ``source``); a change to key material; a new value for a key the
    deployment sets; and an installed kind's connections setting value its entries' schema refuses.
    The last three are change-aware: a value ``written`` carries as ``stored`` holds it is not
    refused, nor, where the write ``puts_back_what_stood``, key material ``stored`` no longer
    holds. Each refusal raises ``ValueError``.
    """
    _refuse_malformed(written)
    refuse_x_band(written.keys())
    refuse_unknown_owned_env_write([key for key, value in written.items() if value != ""])
    refuse_colliding_spellings(after, source=source)
    refuse_key_material(written, stored, puts_back_what_stood=puts_back_what_stood)
    refuse_deployment_owned(written, stored, ownership)
    refuse_invalid_connection_entries(written, stored)


def _unregistered_settings(env: Mapping[str, str]) -> list[type[BaseSettings]]:
    """The settings classes the server reads from ``env``, the process env at the call, and holds in no store.

    They are each named database ``env`` sets a connection setting of, and the connection the
    checkpoint store falls back to without a conn string.
    """
    connection = default_checkpoint_connection()
    return [*named_database_settings(env), *([connection] if connection is not None else [])]


def _names_a_changed_setting(refusal: SettingValueRefusal, before: Mapping[str, str], after: Mapping[str, str]) -> bool:
    """Whether ``refusal`` names an env var whose value differs between the envs ``before`` and ``after``."""
    if refusal.variable is None:
        return False
    return present_env_value(before, refusal.variable) != present_env_value(after, refusal.variable)


def _check_apply_window(effective: dict[str, str], *, stored_env_file: str | None) -> None:
    """Evaluate the apply-window invariant against the post-change env ``effective``.

    The bus settings and the declared drain budget are read fresh under ``effective`` (never
    the cached singletons, which hold the live env), so a change to either setting — or to
    the bus itself — is judged as the reloaded process would see it. A busless env uses no
    apply window. The drain-budget registry is reached outside the modeled env, so the app is
    never first built under it. ``stored_env_file`` is the stored env file :func:`_environ` skips.
    """
    with _environ(effective, stored_env_file=stored_env_file):
        bus = BusSettings()
    if not bus.enabled:
        return
    budgets = declared_drain_budgets()
    with _environ(effective, stored_env_file=stored_env_file):
        drain_budget = budgets.budget()
    check_apply_window_covers_drain(bus_enabled=True, apply_timeout=bus.apply_timeout, drain_budget=drain_budget)


def _check_bus_invariants(*, backend_module: str | None, workers: int, bus_configured: bool) -> None:
    """Evaluate the backend-needs-bus and workers-need-bus invariants for ``bus_configured``.

    ``bus_configured`` is whether the env of the change being validated configures the bus;
    ``workers`` is the server's worker count, read from the live process env by the caller.
    """
    check_backend_needs_bus(backend_module=backend_module, bus_configured=bus_configured)
    check_workers_need_bus(workers=workers, bus_configured=bus_configured)


def _check_store_invariants(*, backend_module: str | None, workers: int) -> None:
    """Evaluate the backend-needs-hooks-store and workers-need-shared-stores invariants under the current env.

    Called inside the modeled env of the change being validated, so the hooks and sub-MCP
    settings are read fresh (never the cached singletons) as the stores would read them after
    the change. ``workers`` is the server's worker count, read from the live process env by
    the caller: it is the stamp ``tai serve`` set at launch, which no change carries.
    """
    hooks_store_shared = not HooksSettings().in_memory
    check_backend_needs_hooks_store(backend_module=backend_module, hooks_store_shared=hooks_store_shared)
    check_workers_need_sub_mcp_store(workers=workers, sub_mcp_store_shared=not SubMcpSettings().in_memory)
    check_workers_need_hooks_store(workers=workers, hooks_store_shared=hooks_store_shared)


def _extension_combos(manifest: Manifest) -> Iterator[tuple[str, str, list[ExtensionElement]]]:
    """Every extension combo of ``manifest`` as ``(path, tool, combo)``, in document order."""
    for section, entries in (("tools", manifest.tools), ("mcp", manifest.mcp)):
        for entry in entries:
            for tool, combos in entry.extensions.items():
                for index, combo in enumerate(combos):
                    yield f"{section}[{entry.title}].extensions[{tool}][{index}]", tool, combo
    for tool, combos in manifest.api_tools.extensions.items():
        for index, combo in enumerate(combos):
            yield f"api_tools.extensions[{tool}][{index}]", tool, combo


async def _relieved_names(before: StoredRefSetting) -> set[str]:
    """The stored ids a setting's current value names, which a write of the setting is not re-checked for.

    A current value the platform can no longer read (its type refuses it, the walk cannot read it,
    a tool it names no longer reads its kwargs) relieves nothing: every file the new value names is
    checked, and the result is correct without the relief. An extractor fault propagates.
    """
    try:
        refs = await setting_references(before)
    except ValueError:
        logger.warning(
            "setting %s: its stored value no longer reads, so every file the new value names is checked",
            before.env_var,
        )
        return set()
    return {ref.name for ref in refs if ref.registry == "template"}


@dataclass(frozen=True, eq=False)
class _Projection:
    """A validated manifest projection and the specs of the plugins it loads, read import-free."""

    manifest: Manifest
    loaded: list[PluginSpec]


@dataclass(frozen=True, eq=False)
class _ManifestValidationInputs:
    """What :meth:`_ValidationMixin._validate_manifest` reads besides the document, taken at one moment.

    The process env (the env ``!ENV`` markers, combo settings and the invariants' settings are read
    from is derived from it and the stored env, which the write exclusion holds still), the live
    serving generation (the combo check dry-runs against its extension registry; a reload or a
    settings-profile apply installs a new one), the tool-surface generation (bumped on every tool
    bound or removed), the tools the live generation serves, by name (the bases the combo check
    binds over), and the installed packages (the specs a ``tools`` row's item is read from), read
    now because a plugin install writes its rows after its packages land.
    """

    env: dict[str, str]
    epoch: Epoch | None
    surface: int
    served: Mapping[str, Tool]
    installed: InstalledPackages

    def unchanged(self) -> bool:
        """Whether the process env, the live serving generation and its tool surface are still these.

        The served tools are compared through the tool-surface generation, which moves with every
        tool bound or removed.
        """
        return (
            dict(os.environ) == self.env
            and current_epoch_or_none() is self.epoch
            and tool_surface_generation() == self.surface
        )


@dataclass(frozen=True, eq=False)
class _EnvValidationInputs:
    """What an env-write validation reads, taken at one moment.

    The process inputs of :class:`_ManifestValidationInputs` plus the stored env (the change
    merges onto it) and the stored manifest (its ``!ENV`` markers resolve against the new env).
    """

    process: _ManifestValidationInputs
    stored_env: dict[str, str]
    manifest: dict[str, Any]


class _ValidationMixin(_ConfigServiceBase):
    """The validate-before-persist gate every pipeline entrypoint runs its change through.

    The resolved projection of a change is validated here before it is persisted.
    """

    async def _manifest_validation_inputs(self) -> _ManifestValidationInputs:
        """The inputs a manifest validation is about to read; taken before it reads them.

        The sync reads are taken first, so a surface that moves while the served tools are listed
        reads as changed.
        """
        env = dict(os.environ)
        epoch = current_epoch_or_none()
        surface = tool_surface_generation()
        served = await self._live_surface_checks.served_bases()
        return _ManifestValidationInputs(
            env=env,
            epoch=epoch,
            surface=surface,
            served=served,
            installed=distribution_map_or_refusal(),
        )

    def _validate_manifest(
        self, document: Mapping[str, Any], ownership: DeploymentOwnership, inputs: _ManifestValidationInputs
    ) -> None:
        """Validate the resolved projection of a manifest change against ``inputs``.

        Refuses any ``!ENV`` marker left dangling first, so it is named as dangling before the
        resolved projection, where it would read as ``"N/A"``, is validated; then checks the
        pydantic ``Manifest`` schema and the extension combos, then the backend-needs-bus,
        backend-needs-hooks-store, workers-need-bus and workers-need-shared-stores invariants.
        Markers, the projection and the invariants' settings are read from the env a reload applies from the store
        (:meth:`_converged_env` of the stored env under ``ownership``, the fleet's deployment
        ownership), not this process's env alone: the write holds the store's exclusive span, so
        that env is the one every worker converges to. The combos bind over the served tools of ``inputs``.
        """
        env = self._converged_env(self._read_stored_env(), ownership)
        refuse_dangling_env_markers(document, env)
        workers = serve_workers()
        with _environ(env, stored_env_file=self._stored_env_file()):
            manifest = self._validated_projection(document, inputs).manifest
            _check_bus_invariants(
                backend_module=manifest.backend_module, workers=workers, bus_configured=BusSettings().enabled
            )
            _check_store_invariants(backend_module=manifest.backend_module, workers=workers)

    async def _validate_manifest_noting_inputs(
        self, document: Mapping[str, Any], ownership: DeploymentOwnership
    ) -> _ManifestValidationInputs:
        """Validate ``document`` as :meth:`_validate_manifest` does; return the inputs it was validated against.

        The inputs are taken before the validation reads them, so a change landing while it runs
        reads as changed. A caller that awaits before it persists validates again unless the
        document and :meth:`_ManifestValidationInputs.unchanged` both still hold.
        """
        inputs = await self._manifest_validation_inputs()
        self._validate_manifest(document, ownership, inputs)
        return inputs

    async def _env_validation_inputs(self) -> _EnvValidationInputs:
        """The inputs an env-write validation is about to read; taken before it reads them."""
        return _EnvValidationInputs(
            process=await self._manifest_validation_inputs(),
            stored_env=self._read_stored_env(),
            manifest=self._read_preserved_manifest(),
        )

    def _env_validation_inputs_unchanged(self, inputs: _EnvValidationInputs) -> bool:
        """Whether the process inputs, the stored env and the stored manifest are still ``inputs``."""
        return (
            inputs.process.unchanged()
            and self._read_stored_env() == inputs.stored_env
            and self._read_preserved_manifest() == inputs.manifest
        )

    async def _validate_again_if_moved(
        self, validated: _EnvValidationInputs, validate: Callable[[_ManifestValidationInputs], None]
    ) -> _EnvValidationInputs:
        """Run ``validate`` again, against inputs taken now, when any of ``validated`` changed since it was taken.

        An env write validates against its inputs, then awaits; this step runs after that await
        and before the caller relies on the inputs. Returns the inputs the write stands validated against: ``validated``
        when nothing changed, else the ones taken here. A refusal raises before the caller's env write.
        """
        if self._env_validation_inputs_unchanged(validated):
            return validated
        inputs = await self._env_validation_inputs()
        validate(inputs.process)
        return inputs

    def _validate_env(
        self,
        changes: dict[str, str],
        ownership: DeploymentOwnership,
        inputs: _ManifestValidationInputs,
        *,
        judge_setting_values: bool,
    ) -> None:
        """Validate an env change before it persists, against ``inputs``.

        The change is judged as :meth:`_validate_env_and_manifest` judges a combined write, with the
        persisted manifest as the manifest the write leaves.
        """
        self._validate_env_and_manifest(
            changes, self._read_preserved_manifest(), ownership, inputs, judge_setting_values=judge_setting_values
        )

    def _validate_env_and_manifest(
        self,
        changes: dict[str, str],
        document: Mapping[str, Any],
        ownership: DeploymentOwnership,
        inputs: _ManifestValidationInputs,
        *,
        judge_setting_values: bool,
    ) -> None:
        """Validate an env write and the manifest ``document`` it leaves before either persists, against ``inputs``.

        ``document`` is the manifest the write leaves: the mutated manifest of a combined
        env-write + manifest-mutate, the persisted manifest of an env change. Refuses what
        :func:`_refuse_stored_env_write` refuses, a half-set admin pair, what
        :meth:`_refuse_unreadable_settings` refuses (unless ``judge_setting_values`` is ``False``),
        and a change no recycle can carry, resolves
        ``document``'s ``!ENV`` markers against the post-change effective env (so a marker
        the mutator just wrote resolves against the value the env write supplies, a marker that
        materializes a backend participates, and a dropped reference is caught as dangling),
        validates the resolved projection, refuses a sign-in fall-back value no credential of its
        item's connector among the plugins ``document`` loads, and evaluates the backend-needs-bus
        and backend-needs-hooks-store invariants against the post-change bus and hooks-store
        configuration (so removing either while a backend remains is rejected too), the
        workers-need-bus and workers-need-shared-stores invariants (so emptying the bus or a store a
        multi-worker server shares is rejected) and the apply-window invariant against the
        post-change env. The combos bind over the served tools of ``inputs``.
        """
        stored = self._read_stored_env()
        _refuse_stored_env_write(changes, stored, _stored_after(stored, changes), ownership, source="an env write")
        effective = self.effective_env(changes, ownership)
        refuse_incomplete_admin_pair(effective)
        if judge_setting_values:
            self._refuse_unreadable_settings(effective, ownership)
        workers = serve_workers()
        with _environ(effective, stored_env_file=self._stored_env_file()):
            refuse_dangling_env_markers(document, effective)
            manifest = self._validated_env_write_manifest(document, inputs, written=changes, stored=stored)
            # Resolve the bus through its settings against the effective env (a fresh
            # read, NOT the cached singleton) so a bus configured only via
            # ``TAI_DEFAULT_REDIS_URL`` — not ``TAI_BUS_REDIS_URL`` — is still seen as
            # enabled; a raw ``TAI_BUS_REDIS_URL`` read would falsely reject every
            # Studio env edit on a default-only deployment. The hooks and sub-MCP stores
            # are read the same way.
            _check_bus_invariants(
                backend_module=manifest.backend_module, workers=workers, bus_configured=BusSettings().enabled
            )
            _check_store_invariants(backend_module=manifest.backend_module, workers=workers)
        _check_apply_window(effective, stored_env_file=self._stored_env_file())
        # Last, so a change the bus invariants refuse is named by their rule.
        _refuse_unrecyclable_merge(stored, changes, ownership)

    def _refuse_unreadable_settings(self, effective: dict[str, str], ownership: DeploymentOwnership) -> None:
        """Refuse a write whose ``effective`` env holds a value a settings group refuses.

        The groups are the registered ones, the declared env readers (FastMCP's settings) and what
        :func:`_unregistered_settings` gives, of the code this process has loaded: a plugin not
        loaded yet has none.

        Change-aware, against the env the stored env converges to now: a group read under that env
        refuses all it refuses of ``effective``; one that could not be read refuses only what it names
        of the settings this write changes, since a group can report one fault at a time and the
        others it holds may have been stored before. A required setting left unset leaves its group
        readable, before the write as after it: its feature is not configured. Raises ``ValueError``
        with the texts of :func:`~tai42_kit.settings.settings_value_refusals`, each once.
        """
        stored_env_file = self._stored_env_file()
        with _environ(effective, stored_env_file=stored_env_file):
            refused = settings_value_refusals(_unregistered_settings(effective))
        if not refused:
            return
        current = self.effective_env({}, ownership)
        with _environ(current, stored_env_file=stored_env_file):
            unreadable = {refusal.group for refusal in settings_value_refusals(_unregistered_settings(current))}
        texts = {
            refusal.text
            for refusal in refused
            if refusal.group not in unreadable or _names_a_changed_setting(refusal, current, effective)
        }
        if texts:
            raise ValueError("\n".join(sorted(texts)))

    async def _hold_named_stored_files(
        self, span: WriteSpan, after: Mapping[str, str], ownership: DeploymentOwnership
    ) -> None:
        """Hold the stored files a write making the env ``after`` newly names; refuse one not shared with everyone.

        ``after`` is read against the env the stored env converges to now. Change-aware per
        setting: one whose raw value the write leaves as it is is not read; one it changes has every
        tool its value names resolved on the registry, an unserved one refused naming the setting,
        and is read for the files ``after`` names that the current value does not, so carrying a
        setting the hosting layer set naming a file not shared with everyone is not refused; a current
        value the platform can no longer read relieves nothing, so every file ``after`` names there is
        checked. Raises
        ``ValueError`` before anything is written. The hold is the write exclusion ``span``'s, named
        :data:`STORED_FILES_HOLD`, so the records are held through the env's persist and released
        with the exclusion, after it; a release that fails after the persist is the exclusion's
        recorded release failure under that name.
        """
        current = {setting.env_var: setting for setting in stored_ref_settings(self.effective_env({}, ownership))}
        named: list[tuple[str, list[TemplateRef]]] = []
        unresolved: list[str] = []
        for setting in stored_ref_settings(after):
            before = current.get(setting.env_var)
            if before is not None and before.raw == setting.raw:
                continue
            refs = await setting_references(setting)
            unresolved += [
                f"setting {setting.env_var}: {line}"
                for line in await reference_fault_lines(ref for ref in refs if ref.registry != "template")
            ]
            named_before = await _relieved_names(before) if before is not None else set()
            new_refs = [
                as_template_ref(ref) for ref in refs if ref.registry == "template" and ref.name not in named_before
            ]
            if new_refs:
                named.append((f"setting {setting.env_var}", new_refs))
        if unresolved:
            raise ValueError("\n".join(unresolved))
        await span.hold(STORED_FILES_HOLD, hold_files_shared_with_everyone(named, ValueError))

    async def validate_profile_env(self, profile_env: dict[str, str], ownership: DeploymentOwnership) -> None:
        """Validate a settings profile's env as a whole-env replace, against the inputs taken now.

        The check a profile passes before it is stored: the same validation the apply runs
        (:meth:`_validate_replace`, then the refusal of an extended tool nothing binds), judged by
        ``ownership``. A refusal raises ``ValueError``.
        """
        inputs = await self._manifest_validation_inputs()
        self._validate_replace(profile_env, ownership, inputs)
        self._refuse_unbound_extensions(
            self._read_preserved_manifest(), self._effective_replace_env(profile_env, ownership)
        )

    def _validate_replace(
        self,
        profile_env: dict[str, str],
        ownership: DeploymentOwnership,
        inputs: _ManifestValidationInputs,
        *,
        puts_back_what_stood: bool = False,
    ) -> None:
        """Validate a whole-env REPLACE (a settings-profile apply) before it persists, against ``inputs``.

        The apply's validate-before-persist entry, mirroring :meth:`ConfigService.apply_replace`.

        Refuses what :func:`_refuse_stored_env_write` refuses of the profile's DECLARED payload
        (NEVER the post-carry effective env — the applier legitimately CARRIES the whole X band
        across ``replace_env``), a half-set admin pair, what :meth:`_refuse_unreadable_settings`
        refuses, and a change that leaves a manifest ``!ENV`` marker dangling against the
        replace-effective env, refuses a sign-in fall-back value no credential of its item's
        connector among the plugins the persisted manifest loads, and evaluates the backend-needs-bus,
        backend-needs-hooks-store, workers-need-bus, workers-need-shared-stores and apply-window
        invariants against that same env. The persisted manifest's combos bind over the served
        tools of ``inputs``. ``puts_back_what_stood`` is for a replace that puts back an env that
        stood before: its values are not judged by :meth:`_refuse_unreadable_settings`, and key
        material the stored env no longer holds is put back too.
        """
        stored = self._read_stored_env()
        _refuse_stored_env_write(
            profile_env, stored, profile_env, ownership, source="a profile", puts_back_what_stood=puts_back_what_stood
        )
        effective = self._effective_replace_env(profile_env, ownership)
        refuse_incomplete_admin_pair(effective)
        if not puts_back_what_stood:
            self._refuse_unreadable_settings(effective, ownership)
        workers = serve_workers()
        with _environ(effective, stored_env_file=self._stored_env_file()):
            preserved = self._read_preserved_manifest()
            refuse_dangling_env_markers(preserved, effective)
            manifest = self._validated_env_write_manifest(preserved, inputs, written=profile_env, stored=stored)
            _check_bus_invariants(
                backend_module=manifest.backend_module, workers=workers, bus_configured=BusSettings().enabled
            )
            _check_store_invariants(backend_module=manifest.backend_module, workers=workers)
        _check_apply_window(effective, stored_env_file=self._stored_env_file())

    def _validated_env_write_manifest(
        self,
        document: Mapping[str, Any],
        inputs: _ManifestValidationInputs,
        *,
        written: Mapping[str, str],
        stored: Mapping[str, str],
    ) -> Manifest:
        """Validate the projection of ``document`` an env write leaves; return its manifest.

        Validates as :meth:`_validated_projection` does, then refuses a sign-in fall-back value
        ``written`` sets that is no credential of its item's connector among the plugins the
        projection loads (:func:`refuse_invalid_signin_fallbacks`, judged against ``stored``).
        """
        projection = self._validated_projection(document, inputs)
        refuse_invalid_signin_fallbacks(written, stored, projection.loaded)
        return projection.manifest

    def _validated_projection(self, document: Mapping[str, Any], inputs: _ManifestValidationInputs) -> _Projection:
        """Build and validate the RESOLVED in-memory projection of a PRESERVED document.

        The ``!ENV`` markers are materialized for validation only, then the projection is validated
        against the ``Manifest`` schema, its ``tools`` rows against the specs of the packages
        ``inputs`` holds installed, its ``mcp`` titles as they are served, the ``api_tools``
        curation against the live operation faces, and every extension combo of ``tools``, ``mcp``
        and ``api_tools`` is dry-run bound, in document order, with its settings resolved, over the
        tool the served tools of ``inputs`` hold under the combo's tool name (none when they hold no
        such tool). Before that dry run, two combos of one tool that make different branches of one
        name are refused. Raises on an invalid document; a ``tools`` row of an item that declares a
        connector and names none raises ``ValueError`` naming each such row; a title that breaks a
        served name raises ``ValueError``; one held twice raises the 409 of a taken name; a curation
        naming no operation face raises ``ValueError`` naming the names' places and the faces; two such
        combos raise ``ValueError`` naming the tool and the branch; a refused combo raises
        ``ValueError`` naming its path; a document that breaks the ``Manifest`` schema raises
        ``ManifestSchemaError`` naming each declared field path beside its rule, never a resolved
        value. An extended tool the document shows nothing binds is not refused here but after the
        held-unpick check, which names the holders of one the write stops picking
        (:meth:`_refuse_unbound_extensions`). Returns the manifest with the specs of the plugins it loads.
        """
        manifest = validated_manifest(self._resolve(document), document)
        refuse_unsound_titles(manifest.mcp)
        specs = [spec for spec, _package_root in manifest_plugin_specs(manifest, inputs.installed).values()]
        refuse_tools_rows_missing_their_connector(manifest, specs)
        self._live_surface_checks.check_curation(manifest.api_tools)
        self._refuse_unbindable_combos(manifest.tool_extensions, _extension_combos(manifest), inputs.served)
        return _Projection(manifest=manifest, loaded=specs)

    def _refuse_unbindable_combos(
        self,
        tool_extensions: Mapping[str, Sequence[Sequence[ExtensionElement]]],
        placed: Iterable[tuple[str, str, Sequence[ExtensionElement]]],
        served: Mapping[str, Tool],
    ) -> None:
        for tool, combos in tool_extensions.items():
            try:
                refuse_ambiguous_branches(tool, combos)
            except TaiValidationError as exc:
                raise ValueError(str(exc)) from exc
        for path, tool, combo in placed:
            try:
                self._live_surface_checks.check_combo(tool, combo, base=served.get(tool))
            except ExtensionComboRefusedError as exc:
                raise ValueError(f"{path}: {exc}") from exc
