"""The single manifest-mutation pipeline.

Every manifest / env mutation crosses one pipeline so no writer can forget a step:

    [write exclusion: read → mutate → VALIDATE → held-unpick check → unbound-extension
     check → re-VALIDATE when its inputs moved → SEAL → persist] → local reload → broadcast → recycle settle

A settings-profile apply (:meth:`ConfigService.apply_replace_env`) crosses its variant:

    [write exclusion: VALIDATE → held-unpick check → unbound-extension check → re-VALIDATE
     when its inputs moved → ``@previous`` snapshot → (reload gate + fork gate: re-VALIDATE when its inputs
     moved → build) → persist] → broadcast → recycle settle

Every write entry holds the write exclusion from its first store read through its persist,
so no other write lands between a write's last validation and its persist; it is released
before the reload / broadcast tail. The exclusion is two holds, taken in this order: the
process-wide config-write lock, which queues the process's own writers, then the config
store's exclusive write span (:meth:`~tai42_contract.config.manager.ConfigManager.exclusive_write`),
which excludes every other span over the store, in every other process and in this one. A
request waiting for either is recorded on its generation like a reload-gate waiter
(:func:`~tai42_skeleton.app.reload_gate.hold_recorded`,
:func:`~tai42_skeleton.app.reload_gate.hold_recorded_blocking`), so a retire the holder
drives never severs it. A writer abandoned before its span's entry completed releases the
config-write lock at once and leaves the entry to its thread, which exits the span as soon
as it is in; the store span keeps the next writer out until then. A writer whose
cancellation lands as its entry completes exits the span itself. A span's exit completes
before its writer returns. A release of the write exclusion that fails after the persist is
recorded on the result under its name (``span_release_error``), and the reload / broadcast tail
still runs
(:mod:`~tai42_skeleton.config.service.exclusion`). An env write also holds the records of the
stored files it newly names from their check through its env persist. Lock order: config-write
lock → store write span → stored-file records → reload gate → fork gate, never the reverse;
nothing that holds the reload gate writes config.

Validation resolves ``!ENV`` markers against the env the store converges every worker to
(:meth:`_converged_env`), not against this process's env alone: a key another worker
removed from the store is gone for every worker at its next reload.

:class:`ConfigService` exposes the write entrypoints :meth:`apply_change` (a
read-modify-write through the config manager's transaction), :meth:`apply_replace`
(a whole-document replace), :meth:`apply_env_change` (an env merge),
:meth:`apply_derived_env_change` (an env merge derived from the stored env),
:meth:`apply_env_and_change` (an env write and a manifest mutation as one unit) and
:meth:`apply_replace_env` (a settings-profile apply). The first five return a structured
:class:`ApplyResult` carrying the persisted document (where applicable), the local reload
result, and the awaited per-worker fleet report.

Validation runs on the RESOLVED projection of the change (``!ENV`` markers
materialized in memory for validation ONLY — the PRESERVED document is what
persists) and rejects an invalid change before anything is persisted. The
backend-needs-bus invariant runs in the same step, in both directions and in
agreement with the boot/reload-time rule.

The SEAL step (:meth:`ConfigService.apply_change` /
:meth:`ConfigService.apply_replace`, never the env change) then guarantees no
resolved secret bakes to disk: because the only read surface for the manifest's
``mcp`` section is the RESOLVED view, a natural round-trip (read the resolved view,
edit, post it back) hands the pipeline resolved secret values. Before the document
persists, :func:`~tai42_skeleton.config.secret_seal.seal_resolved_secrets` puts back the
marker of every value nobody changed, and refuses (a
:class:`~tai42_skeleton.config.secret_seal.ResolvedSecretError`, a ``ValueError`` the
operations layer maps to a 400) a changed value that holds a secret in plain text.

The broadcast tail is the whole fleet, always: ``publish(ReloadConfig(op="reload_config"),
targets=None, local=<local reload result>)`` — a persisted change reaches every
worker, and each subscriber re-reads the persisted store itself. An unconfirmed
worker is a loud ERROR log and an explicit entry in the report, but the call still
succeeds because persist + local reload landed; recovery is the fleet-reload door.
Once the persist has committed the contract is structural: EVERY subsequent failure
surfaces as a :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError`
carrying a fleet report, never a raw exception. If the LOCAL reload raises after the
persist landed, the broadcast STILL goes out (siblings converge on the persisted
state) and the call re-raises the local failure with the fleet report attached; if
the broadcast itself raises anything the bus does not fold into a returned
bus-unreachable report, that too is re-raised as a ``FleetBroadcastError`` with the
unreachable report shape — a stranded fleet never hides behind a local error, and a
committed persist never escapes as a raw broadcast fault.

Once the broadcast returned, every pipeline settles the fleet recycle in one place
(:meth:`~tai42_skeleton.config.service.broadcast._BroadcastMixin._settle_recycle`): the
reload's report decides which workers need a restart and the recycle rolls over them. The
fleet soft-restart door (:meth:`ConfigService.reload_fleet`) settles through the same
decision.

The settings-profile apply is kept by :mod:`~tai42_skeleton.config.service.profile_apply`, the write of a
mounted server's settings by :mod:`~tai42_skeleton.config.service.mounted_settings`.
"""

from __future__ import annotations

import copy
import logging
import os
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError
from tai42_contract.manifest import TaiMCPConfig
from tai42_kit.model_refusals import refusals_text
from tai42_kit.process_lock import ProcessLock

from tai42_skeleton.app.recycle import RecycleReport, orchestrate_recycle
from tai42_skeleton.app.writer_exit import require_writer_exit_held
from tai42_skeleton.config.deployment_env import DeploymentOwnership, resolve_deployment_ownership
from tai42_skeleton.config.errors import OrphanEnvWriteError
from tai42_skeleton.config.service.broadcast import _BroadcastMixin
from tai42_skeleton.config.service.exclusion import WriteSpan, write_exclusion
from tai42_skeleton.config.service.mounted_settings import _MountedSettingsMixin
from tai42_skeleton.config.service.profile_apply import _ProfileApplyMixin
from tai42_skeleton.config.service.resolution import _environ, _ResolutionMixin
from tai42_skeleton.config.service.results import ApplyResult, PersistedChange
from tai42_skeleton.config.service.selection_holders import refuse_held_unpicks
from tai42_skeleton.config.service.titles import refuse_taken_titles, served_titles
from tai42_skeleton.config.service.validation import _ValidationMixin, validated_manifest
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.manifest.extended_tools import refuse_extensions_of_unbound_tools
from tai42_skeleton.operations.errors import operator_message
from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR, format_secret_marks

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

    from tai42_skeleton.app.bus import WorkerBus
    from tai42_skeleton.config.service.results import _FleetPublisher, _LiveSurfaceChecks, _ManifestStore, _ReloadAdmin
    from tai42_skeleton.config.service.validation import _ManifestValidationInputs

logger = logging.getLogger(__name__)


# Process-wide config-write lock: the queue of this process's writers. ``from_app`` builds a
# FRESH ConfigService per call, so this is module-level (not per-instance) — one queue for every
# writer of the process. Every write entry holds it from its first store read through its
# persist. It is one lock per process, held from any event loop and thread (a backend job's
# private loop included); each writer queued behind it waits on a dedicated thread of its own
# while its loop keeps running, not on a pool thread. A writer abandoned before its span's entry
# completed releases the lock and leaves that entry to its pool thread, which stays blocked until
# the span is entered and exited, so more than one pool thread can block on the span at once.
# Acquired through :func:`hold_recorded`, which records its waiters: a settings-profile apply
# holds it across its build, which may retire the generation a waiter belongs to.
#
# Lock order: config-write lock → store write span → reload gate → fork gate, never the
# reverse. The lock is taken first so the process's own writers queue on it instead of each
# blocking a pool thread on the store's span; the span is taken next, before the first store
# read, so no other write, of this process or another, lands inside this one — the combined
# op's READ→derive→WRITE span (the secret-marks append, the generated-key collision check)
# included, which the provider's per-call lock cannot close (``read_env`` sits OUTSIDE that
# lock). The profile apply takes the reload gate (as its driver) and the fork gate inside both;
# every other entry releases both before ``_reload_and_broadcast`` acquires the reload gate, and
# nothing that holds the reload gate writes config — no deadlock.
_config_write_lock = ProcessLock()
os.register_at_fork(after_in_child=_config_write_lock.reset_after_fork)


class ConfigService(_ProfileApplyMixin, _MountedSettingsMixin, _ValidationMixin, _ResolutionMixin, _BroadcastMixin):
    """The one pipeline every manifest / env mutation crosses.

    Constructed per call site from the running app via :meth:`from_app`, or directly
    with the config manager, the reload seam, and the worker bus for testing.
    """

    def __init__(
        self,
        config_manager: _ManifestStore,
        admin: _ReloadAdmin,
        bus: _FleetPublisher,
        *,
        live_surface_checks: _LiveSurfaceChecks,
        orchestrate: Callable[..., Awaitable[RecycleReport]] = orchestrate_recycle,
    ) -> None:
        """Bind the config manager, the admin reload seam, the worker bus, the live-surface checks and the recycle roll.

        ``live_surface_checks`` lists the live serving generation's served tools, read once as a
        validation input, dry-run binds one extension combo of a tool over its served base, and
        checks the ``api_tools`` curation against the live operation faces, raising on a refusal;
        the gate runs them on every candidate manifest. ``orchestrate`` is the fleet recycle
        roll a reload's recycle decision runs; it defaults to the running primitive
        and is injectable so the roll is exercised in isolation.
        """
        self._config_manager = config_manager
        self._admin = admin
        self._bus = bus
        self._live_surface_checks = live_surface_checks
        self._orchestrate = orchestrate

    def _write_exclusion(self) -> AbstractAsyncContextManager[WriteSpan]:
        """Hold the process-wide config-write lock, then the config store's exclusive write span.

        Every write entry holds this from before its first store read through its persist, its
        last statement inside it, and hands the yielded :class:`WriteSpan`'s ``release_error``
        to its tail. A caller waiting on either hold is recorded on its generation as waiting.
        Asking for it is where every write entry's change begins: the worker's exit is already
        held in the open writer-exit scope by the edge that admitted the change, until that edge
        settles (:func:`~tai42_skeleton.app.writer_exit.require_writer_exit_held`), so a recycle op
        from another worker's roll never ends this worker mid-change.
        """
        require_writer_exit_held(cast("WorkerBus", self._bus), "this config change")
        return write_exclusion(_config_write_lock, self._config_manager.exclusive_write())

    async def deployment_ownership(self, op_name: str) -> DeploymentOwnership:
        """The keys the deployment owns across the fleet for ``op_name``, read from this pipeline's bus census.

        Read once per operation; when the bus cannot answer, the names last read from the fleet
        are used and the fallback is logged (:func:`resolve_deployment_ownership`).
        """
        return await resolve_deployment_ownership(self._bus, op_name)

    async def read_deployment_settings(self, op_name: str) -> dict[str, str]:
        """The settings the deployment holds now: the env every worker sharing the store converges to.

        Judged by the fleet's ownership for ``op_name``, read once (:meth:`deployment_ownership`).
        """
        return self.effective_env({}, await self.deployment_ownership(op_name))

    @classmethod
    def from_app(cls) -> ConfigService:
        """Wire the pipeline from the running app.

        Pulls the active config manager, the admin reload seam, this process's worker bus and the
        live-surface checks.
        """
        from tai42_contract.app import tai42_app

        from tai42_skeleton.app import instance
        from tai42_skeleton.config.service.serving_side import ServingSideChecks

        return cls(
            config_manager=tai42_app.config.config_manager,
            # The bound app's admin facet is the skeleton's, which also lists a server's served names.
            admin=cast("_ReloadAdmin", tai42_app.admin),
            bus=instance.app.bus,
            live_surface_checks=ServingSideChecks(instance.app),
        )

    @classmethod
    def host_side(cls) -> ConfigService:
        """Wire the pipeline for a host-side process, after the boot read ran on the process app.

        A host-side process serves nothing: it runs the pipeline's write stage
        (:meth:`persist_change`) and the deployment converges on the change at its next start.
        It writes through the deployment's config manager, and reads the bus the boot read built
        for the deployment-ownership census only. Its admin and live-surface checks are the host-side
        ones (:mod:`~tai42_skeleton.config.service.host_side`). Raises when the boot read did not
        run, as the process app's bus does.
        """
        from tai42_skeleton.app import instance
        from tai42_skeleton.config.service.host_side import HostSideAdmin, HostSideChecks

        app = instance.app
        return cls(
            config_manager=app.config.config_manager,
            admin=HostSideAdmin(),
            bus=app.bus,
            live_surface_checks=HostSideChecks(),
        )

    def read_manifest_document(self) -> dict[str, Any]:
        """The persisted manifest in its PRESERVED view (empty when none exists yet), a copy the caller owns.

        A caller asks a mutator what it would change before driving :meth:`apply_change`, which
        persists, reloads and broadcasts whatever it is given.
        """
        return copy.deepcopy(self._read_preserved_manifest())

    async def apply_change(self, mutator: Callable[[dict[str, Any]], None]) -> ApplyResult:
        """Read-modify-write the manifest, then persist, reload, and broadcast to the fleet.

        The write stage (:meth:`persist_change`) followed by the live convergence of what it
        persisted (:meth:`converge`).
        """
        return await self.converge(await self.persist_change(mutator))

    async def persist_change(self, mutator: Callable[[dict[str, Any]], None]) -> PersistedChange:
        """Read-modify-write the manifest and persist it; nothing converges on the change here.

        Under the write exclusion, runs ``mutator`` on a copy of the PRESERVED manifest and
        VALIDATEs the resolved projection of the result before the held-unpick check lists any
        MCP server, then runs it again inside the config-manager transaction (validating the
        result anew when the stored manifest, the process env, the live
        serving generation or its tool surface changed meanwhile, against the served tools
        taken by the last await before the transaction) and persists.

        ``mutator`` edits the passed document IN PLACE and must be pure / re-runnable
        (the transaction may re-run it on a concurrency conflict). An invalid mutation
        raises before anything persists. The mutated document
        is SEALED against the pre-mutation document before it persists, so a mutator
        that ingests resolved secret values (a resolved round-trip) cannot bake a
        secret to disk — see :meth:`_seal_secrets`.
        """
        async with self._write_exclusion() as span:
            ownership = await self.deployment_ownership("apply_change")
            preserved = self._read_preserved_manifest()
            candidate = copy.deepcopy(preserved)
            mutator(candidate)
            persisted = await self._apply_change_locked(mutator, preserved, candidate, ownership)
        return PersistedChange(persisted, span.release_error)

    async def converge(self, persisted: PersistedChange) -> ApplyResult:
        """Locally reload and broadcast ``persisted`` to the whole fleet, then settle the recycle its report calls for.

        The live convergence of a persisted manifest change (:meth:`_reload_and_broadcast`).
        """
        return await self._reload_and_broadcast(
            document=persisted.document, span_release_error=persisted.span_release_error
        )

    async def _apply_change_locked(
        self,
        mutator: Callable[[dict[str, Any]], None],
        preserved: dict[str, Any],
        candidate: dict[str, Any],
        ownership: DeploymentOwnership,
    ) -> dict[str, Any]:
        """Validate, check and persist a manifest mutation.

        Validated against the env the stored env converges to under ``ownership``. The caller holds
        the write exclusion.
        """
        # An invalid mutation is refused before the held-unpick check lists any MCP server.
        validated = await self._validate_manifest_noting_inputs(candidate, ownership)
        await self._refuse_taken_titles(preserved, candidate, self.effective_env({}, ownership))
        await self._refuse_left_out_tools(preserved, candidate, ownership)
        # The inputs a re-validation inside the transaction reads: the candidate's when nothing
        # moved, else a fresh snapshot taken by the last await before the transaction.
        inputs = validated if validated.unchanged() else await self._manifest_validation_inputs()

        def guarded(document: dict[str, Any]) -> None:
            # Snapshot the preserved document the mutator received BEFORE it runs, so
            # the seal can retag the mutated document against the current manifest's
            # markers and their resolved values.
            current = copy.deepcopy(document)
            mutator(document)
            # ``candidate`` was validated; the result is validated again when it differs (the
            # manifest changed since ``candidate`` was built) or when the env, the live serving
            # generation or its tool surface changed during the listing.
            if document != candidate or not validated.unchanged():
                self._validate_manifest(document, ownership, inputs)
                self._refuse_unbound_extensions(document, self.effective_env({}, ownership))
            self._seal_secrets(document, current, self.effective_env({}, ownership))

        return self._config_manager.mutate_manifest(guarded)

    async def apply_replace(self, document: dict[str, Any]) -> ApplyResult:
        """Replace the whole manifest, then reload locally and broadcast to the fleet.

        Under the write exclusion, VALIDATEs the resolved projection of ``document`` BEFORE it is
        persisted (a replace has no mutator to abort) and replaces; then, the exclusion released, locally
        reloads and broadcasts to the whole fleet.

        The caller supplies the PRESERVED-view document (``!ENV`` markers, never
        resolved values) — the seam persists it verbatim. The document is SEALED
        against the CURRENT persisted manifest before it persists, so a replacement
        carrying a resolved secret (a resolved round-trip) gets its marker back or is refused —
        see :meth:`_seal_secrets`. The current manifest is not validated: a valid document
        replaces one that is broken, whose faults are logged (:meth:`_read_replaced_manifest`).
        """
        async with self._write_exclusion() as span:
            ownership = await self.deployment_ownership("apply_replace")
            preserved = self._read_replaced_manifest(self.effective_env({}, ownership))
            validated = await self._validate_manifest_noting_inputs(document, ownership)
            await self._refuse_taken_titles(preserved, document, self.effective_env({}, ownership))
            await self._refuse_left_out_tools(preserved, document, ownership)
            # Validated again, against a fresh snapshot of its inputs, when the env, the live
            # serving generation or its tool surface changed during the listing.
            if not validated.unchanged():
                self._validate_manifest(document, ownership, await self._manifest_validation_inputs())
            self._seal_secrets(document, preserved, self.effective_env({}, ownership))
            persisted = self._config_manager.replace_manifest(document)
        return await self._reload_and_broadcast(document=persisted, span_release_error=span.release_error)

    async def _refuse_taken_titles(
        self, before: Mapping[str, Any], after: Mapping[str, Any], env: Mapping[str, str]
    ) -> None:
        """Refuse a write that adds an ``mcp`` title a tool, a stored preset or a connector is served under.

        Both documents' ``!ENV`` markers resolve against ``env``, the env the write leaves. A write
        whose titles all stand in the stored document adds none and is not projected.
        """
        if served_titles(after.get("mcp")) <= served_titles(before.get("mcp")):
            return
        with _environ(env, stored_env_file=self._stored_env_file()):
            kept = served_titles(self._resolve(before).get("mcp"))
        entries = self._typed_projection(after, env).mcp
        await refuse_taken_titles(kept, entries, self._live_surface_checks.name_holder)

    async def _refuse_left_out_tools(
        self,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        ownership: DeploymentOwnership,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Refuse a write that leaves out a tool: one something still uses, then one its own extensions name.

        :meth:`_refuse_held_unpicks` runs first, so a tool the write stops picking is refused with its
        holders; :meth:`_refuse_unbound_extensions` then judges ``after`` whole, changed or not.
        """
        await self._refuse_held_unpicks(before, after, ownership, env=env)
        self._refuse_unbound_extensions(after, self.effective_env({}, ownership) if env is None else env)

    def _refuse_unbound_extensions(self, document: Mapping[str, Any], env: Mapping[str, str]) -> None:
        """Raise ``ValueError`` when ``document``, resolved against ``env``, extends a tool it shows nothing binds."""
        refuse_extensions_of_unbound_tools(
            self._typed_projection(document, env), self._live_surface_checks.curated_operation
        )

    async def _refuse_held_unpicks(
        self,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        ownership: DeploymentOwnership,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Refuse a write whose MCP selection change would stop picking a tool something still uses.

        ``before`` resolves its ``!ENV`` markers against the deployment's settings judged by the
        caller's ``ownership``, ``after`` against ``env`` when given (the post-change env of a write that
        changes the env), else against the same. ``after`` is projected to the typed manifest; of
        ``before``, which may be broken, the ``mcp`` entries that read are taken. The holders
        are judged in the write's candidate: ``after`` and the settings of ``env``, or, for a write
        that keeps the env, the deployment's settings judged by the caller's ``ownership``. Raises
        the 409, 503 or 502 of :func:`refuse_held_unpicks` before anything persists. A write that keeps
        the env and leaves the ``mcp`` section as stored changes no selection and is not projected.
        """
        if env is None and before.get("mcp") == after.get("mcp"):
            return
        current = self.effective_env({}, ownership)
        settings_env = env if env is not None else current
        stored = self._readable_entries(before, current)
        after_manifest = self._typed_projection(after, settings_env)
        await refuse_held_unpicks(stored, after_manifest, self._admin.served_mcp_names, settings_env)

    def _typed_projection(self, document: Mapping[str, Any], env: Mapping[str, str]) -> Manifest:
        """The ``Manifest`` of a PRESERVED document resolved against ``env``, its combos not dry-run."""
        with _environ(env, stored_env_file=self._stored_env_file()):
            return validated_manifest(self._resolve(document), document)

    def _readable_entries(self, document: Mapping[str, Any], env: Mapping[str, str]) -> list[TaiMCPConfig]:
        """The ``mcp`` entries of the stored ``document`` that read; one broken by hand picks no tool and is logged."""
        with _environ(env, stored_env_file=self._stored_env_file()):
            section = self._resolve(document).get("mcp")
        entries: list[TaiMCPConfig] = []
        for index, entry in enumerate(section if isinstance(section, list) else []):
            try:
                entries.append(TaiMCPConfig.model_validate(entry))
            except ValidationError as exc:
                logger.warning(
                    "the stored manifest's mcp.%d does not read, so it picks no tool: %s",
                    index,
                    refusals_text(TaiMCPConfig, exc, given=document["mcp"][index], markers=True),
                )
        return entries

    async def apply_env_change(self, changes: dict[str, str], secret_keys: list[str] | None = None) -> ApplyResult:
        """Apply env changes, validating the effective config before anything is written.

        ``secret_keys`` (when not ``None``) replaces the stored secret marks in the same
        validated write.

        Under the write exclusion, VALIDATE the effective/resolved config (the manifest's
        ``!ENV`` markers materialized against the post-change env) through the SAME
        backend-needs-bus gate and merge the changes; then, the exclusion released, locally
        reload and broadcast to the whole fleet. An invalid effective config raises before
        anything is written.
        """
        if secret_keys is not None:
            changes = {**changes, SECRET_MARKS_ENV_VAR: format_secret_marks(dict.fromkeys(secret_keys))}
        async with self._write_exclusion() as span:
            ownership = await self.deployment_ownership("apply_env_change")
            await self._apply_env_change_locked(changes, ownership, span, judge_setting_values=True)
        return await self._reload_and_broadcast(document=None, span_release_error=span.release_error)

    async def apply_derived_env_change(
        self, derive: Callable[[dict[str, str]], dict[str, str]], *, judge_setting_values: bool = True
    ) -> ApplyResult:
        """Apply env changes derived from the stored env, read under the write exclusion.

        ``derive`` receives the CURRENT stored env and returns the changes, so a write that
        landed before this one is what they are derived from. The changes then cross the same
        validate, held-unpick and write steps as :meth:`apply_env_change`, and the reload and
        broadcast run once the exclusion is released. An exception ``derive`` raises propagates
        with nothing written.

        ``judge_setting_values=False`` is for a write that puts back what stood before: a value a
        loaded settings group refuses is then stored, except one of the settings the validation
        itself reads. Every other refusal still runs.
        """
        async with self._write_exclusion() as span:
            ownership = await self.deployment_ownership("apply_derived_env_change")
            await self._apply_env_change_locked(
                derive(self._read_stored_env()), ownership, span, judge_setting_values=judge_setting_values
            )
        return await self._reload_and_broadcast(document=None, span_release_error=span.release_error)

    async def _apply_env_change_locked(
        self, changes: dict[str, str], ownership: DeploymentOwnership, span: WriteSpan, *, judge_setting_values: bool
    ) -> None:
        """Validate and write env ``changes`` judged by ``ownership``, inside the caller's exclusion ``span``."""

        def validate(inputs: _ManifestValidationInputs) -> None:
            self._validate_env(changes, ownership, inputs, judge_setting_values=judge_setting_values)

        validated = await self._env_validation_inputs()
        validate(validated.process)
        document = self._read_preserved_manifest()
        after = self.effective_env(changes, ownership)
        await self._refuse_left_out_tools(document, document, ownership, env=after)
        await self._hold_named_stored_files(span, after, ownership)
        # Validated again when the process env, the stored env or manifest, or the live serving
        # generation or its tool surface changed while the held-unpick and stored-file checks awaited.
        await self._validate_again_if_moved(validated, validate)
        self._config_manager.write_env(changes)

    async def apply_env_and_change(
        self,
        prepare: Callable[[dict[str, str]], Awaitable[tuple[dict[str, str], Callable[[dict[str, Any]], None]]]],
        *,
        manifest_pointer: str | None = None,
        judge_setting_values: bool = True,
    ) -> ApplyResult:
        """Combined env-write + manifest-mutate as ONE consistent unit.

        The ``set_mcp_secret_env`` door writes a secret VALUE to the env store and a
        matching ``!ENV ${KEY}`` MARKER into the manifest; the two must stay consistent.
        ``prepare`` receives the CURRENT stored env (read once under the write exclusion) and
        returns ``(changes, mutator)`` — it derives the generated/explicit key, the
        appended secret marks, and the marker-writing mutator FROM that snapshot. Running
        it inside the exclusion is what makes the read→derive→write span atomic.

        Ordering keeps env + manifest consistent, all under the write exclusion so
        concurrent writes, in this process or another sharing the store, cannot interleave
        their read→write (a lost secret-marks append, or two ops minting the same generated
        key):

        0. Acquire the write exclusion, read the stored env ONCE, and call
           ``prepare(stored)`` to build the changes + mutator against that snapshot.
        1. Build the candidate mutated manifest and validate it against the effective
           env, and validate the candidate again when its inputs moved during the
           held-unpick check — a failure raises before any write. The candidate is built
           from the manifest read in this step; the transaction (step 3) re-applies the
           mutator to the live document and validates that result, so a stored manifest
           that moved is checked there.
        2. Write the env FIRST. Env-first (not manifest-first) guarantees there is never
           a persisted ``!ENV`` marker referencing an env key that is not yet stored (a
           marker that would silently resolve to ``"N/A"``); the reverse ordering would.
        3. Persist the manifest with the PURE ``mutator`` — it only edits the passed
           document, so an external store's optimistic-concurrency REPLAY (re-read + re-run on a
           409) is side-effect-free and never double-writes the env, which is not
           inside the replayed span. A manifest that is not written takes no setting back —
           that would risk leaving a still-referenced marker resolving silently to
           ``"N/A"`` — and raises :class:`OrphanEnvWriteError` with the cause, the settings
           that stay and, unless the change itself was refused, that it may be run again.
        4. RELEASE the write exclusion, THEN locally reload and broadcast to the whole
           fleet. The reload acquires ``reload_gate``; the write exclusion is released
           first so the two never nest (no deadlock) — the read→write span is entirely
           before the reload gate.

        ``manifest_pointer`` is the caller's target pointer, named in the orphan report
        when it is known (``set_mcp_secret_env`` supplies it).

        ``judge_setting_values=False`` is for a write whose values code not loaded yet will read (a
        plugin install or update, imported by the reload after the write): a value a loaded
        settings group refuses is then stored, a platform setting's included, except one of the
        settings the validation itself reads. Every other refusal still runs.
        """
        # STEP 0-3 run under the write exclusion: the stored read, the caller's derive,
        # and both persists are one atomic span so a concurrent write cannot read the same
        # marks/keys and clobber this op's write. The reload tail (STEP 4) is OUTSIDE the
        # exclusion so ``reload_gate`` is never acquired while it is held.
        async with self._write_exclusion() as span:
            ownership = await self.deployment_ownership("apply_env_and_change")
            persisted = await self._apply_env_and_change_locked(
                prepare,
                ownership,
                span,
                manifest_pointer=manifest_pointer,
                judge_setting_values=judge_setting_values,
            )
        # STEP 4 — lock RELEASED; reload + broadcast (acquires reload_gate) runs outside it.
        return await self._reload_and_broadcast(document=persisted, span_release_error=span.release_error)

    async def _apply_env_and_change_locked(
        self,
        prepare: Callable[[dict[str, str]], Awaitable[tuple[dict[str, str], Callable[[dict[str, Any]], None]]]],
        ownership: DeploymentOwnership,
        span: WriteSpan,
        *,
        manifest_pointer: str | None,
        judge_setting_values: bool,
    ) -> dict[str, Any]:
        """STEP 0-3 of :meth:`apply_env_and_change` judged by ``ownership``, the caller holding the exclusion ``span``.

        Returns the persisted manifest for the caller's reload tail.
        """
        # STEP 0 — read the stored env ONCE under the exclusion; the caller derives the
        # changes + mutator from it (the key generation and the secret-marks append are
        # both read-then-write against this snapshot).
        stored = self._read_stored_env()
        changes, mutator = await prepare(stored)

        # STEP 1 — validate the combined change against the post-change effective env
        # (mutated manifest, X-band payload, dangling markers, backend-needs-bus). The
        # candidate is built OUTSIDE the store so the effective-env-dependent checks run
        # BEFORE anything persists (an external store's transaction cannot resolve markers against the
        # not-yet-live env, so validation cannot move inside it).
        preserved = self._read_preserved_manifest()
        candidate = copy.deepcopy(preserved)
        mutator(candidate)

        def validate(inputs: _ManifestValidationInputs) -> None:
            self._validate_env_and_manifest(
                changes, candidate, ownership, inputs, judge_setting_values=judge_setting_values
            )

        validated = await self._env_validation_inputs()
        validate(validated.process)
        after = self.effective_env(changes, ownership)
        await self._refuse_taken_titles(preserved, candidate, after)
        await self._refuse_left_out_tools(preserved, candidate, ownership, env=after)
        await self._hold_named_stored_files(span, after, ownership)
        # The candidate is validated again before the env write when the process env, the stored
        # env, or the live serving generation or its tool surface changed while the held-unpick
        # and stored-file checks awaited. A moved stored manifest is checked inside the transaction,
        # which re-applies the mutator to the live document and validates the result. The inputs
        # returned are current at the last await before the transaction, whose validation
        # binds over their served tools.
        inputs = (await self._validate_again_if_moved(validated, validate)).process

        # STEP 2 — env-write-FIRST. Env-first (not manifest-first) guarantees there is
        # never a persisted ``!ENV`` marker referencing an env key not yet stored.
        self._config_manager.write_env(changes)

        # STEP 3 — persist the manifest with a guarded, PURE, re-runnable mutator: it seals
        # the mutated document against its pre-mutation snapshot before persist (parity with
        # ``apply_change`` — a mutator can never bake a resolved secret to disk), and it edits
        # only the passed document, so an external store's optimistic-concurrency REPLAY (re-read + re-run
        # on a 409) is side-effect-free and never double-writes the env, which is outside the
        # replayed span.
        refused = False

        def guarded(document: dict[str, Any]) -> None:
            nonlocal refused
            refused = True
            current = copy.deepcopy(document)
            mutator(document)
            # Parity with ``apply_change.guarded``: re-validate the mutated document
            # inside the transaction so an external store's optimistic-concurrency REPLAY against a
            # concurrently-changed manifest never persists an unvalidated result. ONE validator for
            # every caller — the env-aware ``_validate_env_and_manifest`` (``_validate_manifest``
            # would judge it without the values this write supplies). It binds the combos over the
            # served tools taken by the last await before the transaction.
            self._validate_env_and_manifest(
                changes, document, ownership, inputs, judge_setting_values=judge_setting_values
            )
            self._refuse_unbound_extensions(document, after)
            self._seal_secrets(document, current, after)
            refused = False

        try:
            persisted = self._config_manager.mutate_manifest(guarded)
        except Exception as exc:
            place = f" at {manifest_pointer}" if manifest_pointer else ""
            cause = operator_message(exc) or type(exc).__name__
            raise OrphanEnvWriteError(
                f"The manifest was not written{place}: {cause}", settings=sorted(changes), rerun=not refused
            ) from exc
        return persisted
