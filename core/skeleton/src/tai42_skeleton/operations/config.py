"""Deployment-config operations — ``/api/config/*``.

A thin skin over the config facets (``tai42_app.config``), the admin reload seam
(``tai42_app.admin``), the settings registry, and the worker bus:

* ``read_env`` — the stored env map plus the operator's secret-key marks.
* ``write_env`` — merge a ``{key: value}`` env map (all values strings) through the
  :class:`~tai42_skeleton.config.service.service.ConfigService` pipeline: validate the effective
  config, write the env, hot-reload the process, and broadcast the reload to the fleet.
* ``read_mode`` — the active config backend mode (``file`` or an external provider's mode).
* ``read_settings_schema`` — every registered settings group with per-field current
  resolved values.
* ``reload_config`` — a soft-restart (refresh env, reset settings caches,
  re-initialize from the manifest) on this worker, broadcast to the fleet. Distinct
  from the fleet soft-restart door ``fleet_reload_config`` (``/api/fleet/reload-config``).

``write_env`` and ``reload_config`` mutate the running deployment, so both are
``destructive`` and honor the reload gate.
"""

from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel, ConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.responses import ApplyResponse
from tai42_contract.secrets import SecretText
from tai42_kit.settings import present_env_value, registered_settings, settings_field_env_value

from tai42_skeleton.app import instance
from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.app.lifecycle.config_reload import stored_env
from tai42_skeleton.config import config_mode
from tai42_skeleton.config.boundary import ENV_KEY_RE
from tai42_skeleton.config.deployment_env import resolve_deployment_ownership
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.operations._broadcast import (
    apply_response,
    fleet_reload_response,
)
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, UpstreamError
from tai42_skeleton.operations.reload_notes import (
    CALLING_SESSION_ENDS,
    CALLING_SESSION_ENDS_WHERE_TARGETED,
    RELOADED_WORKERS_ARE_RESTARTED,
    unpicking_a_used_tool_is_refused,
)
from tai42_skeleton.operations.response_models.config import (
    ConfigModeView,
    EnvView,
    FleetReloadResponse,
    SettingsSchemaView,
)

# Importing this module registers ``EnvSecretMarksSettings`` (registration runs at
# class-definition time) so the marks group appears in the settings schema, and
# exposes the derived masked-key accessor the env read uses.
from tai42_skeleton.settings.env_secret_marks import (
    SECRET_MARKS_ENV_VAR,
    effective_secret_keys,
)


class EnvUpdate(BaseModel):
    """An env write: changes merged into the stored env, and optionally the whole set of secret marks.

    ``env`` maps names to string values (``""`` deletes a name). ``secret_keys`` absent or
    ``null`` leaves the stored marks untouched; a list REPLACES them (``[]`` deletes them).
    """

    model_config = ConfigDict(extra="forbid")

    env: dict[str, str]
    secret_keys: list[str] | None = None


class ReloadConfigRequest(BaseModel):
    """A local reload-config request.

    An optional ``targets`` list restricts the fan-out of the soft-restart to named workers (all workers
    when omitted).
    """

    targets: list[str] | None = None


def _stored_env() -> dict[str, str]:
    """The app's stored env map; where a key is missing the caller falls back to the deployment env / defaults."""
    return stored_env(tai42_app.config.config_manager)


@operation(
    summary="Read the stored env config, secret-key marks and the stored keys the deployment sets",
    tags=["config"],
    response_model=EnvView,
)
async def read_env() -> dict:
    """Return the stored env map alongside the operator's secret-key marks and the deployment-set keys.

    ``data.env`` is the stored env key-value map (a never-written store yields
    an empty map). ``data.secret_keys`` is the masked-key set
    (:func:`~tai42_skeleton.settings.env_secret_marks.effective_secret_keys`): the
    ``TAI_ENV_SECRET_KEYS`` marks stored beside those values, or the deployment's marks
    where it sets them. ``data.deployment_keys`` names the
    stored keys the deployment sets on any worker of the fleet, sorted: a key a worker's
    deployment env sets, or an accepted name of a settings field set under any of its names. Such
    a stored copy never takes effect (the deployment's value wins); a write may remove
    it or carry it unchanged, never set it to a new value. A deployment key with no
    stored copy is not named.
    """
    ownership = await resolve_deployment_ownership(instance.app.bus, "read_env")
    stored = _stored_env()
    return {
        "env": stored,
        "secret_keys": list(effective_secret_keys(stored, deployment_set=ownership.owns(SECRET_MARKS_ENV_VAR))),
        "deployment_keys": ownership.owned(stored),
    }


@operation(summary="Read the active config backend mode", tags=["config"], response_model=ConfigModeView)
async def read_mode() -> dict:
    """Return the active config backend mode."""
    return {"config_mode": config_mode()}


@operation(
    summary="List settings groups with their resolved field values",
    tags=["config"],
    response_model=SettingsSchemaView,
)
async def read_settings_schema() -> dict:
    """Return every registered settings group with per-field current values.

    The groups come in the alphabetical order of their names, without regard to case; groups of one
    name, in the order of their qualified names.

    Each group carries the settings class' field metadata plus a ``value`` per
    field, resolved as the answering process resolves it. Each layer reads a field under every
    name that sets it: its accepted names, the JSON name of a nested group it is in, and its
    delimited names. A field the deployment sets on any worker of the fleet, under any such
    name, keeps the deployment's value (its value in this process's env, then the shared
    ``TAI_DEFAULT_*`` namespace, then the field default — a stored copy never applies); a
    worker whose deployment does not set it runs that fallback. Every other field resolves from
    the stored env, then the shared ``TAI_DEFAULT_*`` namespace (process env, then the store),
    then the field default.
    Nested-group reference fields (``env_var == ""``) are non-editable and report
    ``value: null``. Secret fields report their real value — this authed surface
    round-trips values through the editor; masking is display-side only, never on the wire.

    Each field also carries ``value_source`` naming which layer supplied its
    resolved ``value`` so a UI can badge provenance: ``"deployment"`` (the field is
    set by the deployment env; it is locked, and a save that sets it is refused),
    ``"stored"`` (the stored env), ``"default_namespace"`` (a ``TAI_DEFAULT_*``
    fallback, from process env or the store), ``"field_default"`` (the bare field
    default), or ``null`` for a non-editable nested-group reference.

    Only IMPORTED settings classes appear: in a running skeleton the kit,
    skeleton, and manifest-loaded plugin modules — the intended scope.
    """
    ownership = await resolve_deployment_ownership(instance.app.bus, "read_settings_schema")
    stored = _stored_env()
    groups = []
    for cls_info in sorted(registered_settings(), key=lambda info: (info.name.casefold(), info.qualname)):
        fields = []
        for field in cls_info.fields:
            payload = field.model_dump()
            default_var = field.default_namespace_var
            # A field the deployment sets under any name that sets it (an accepted name, its
            # nested group's JSON name, a delimited name) is the deployment's.
            deployment_set = any(ownership.owns(name) for name in field.accepted_env_vars)
            # Each layer is read as the settings layer reads it (every name that sets the field,
            # empty as absent), so an empty value reports the next layer, as the field actually
            # resolves. The process env holds the deployment env plus the applied stored env, so
            # a field the deployment does not set reads its value from the store.
            stored_value = settings_field_env_value(stored, cls_info.qualname, field) if field.env_var else None
            process_default = present_env_value(os.environ, default_var) if field.env_var and default_var else None
            stored_default = present_env_value(stored, default_var) if field.env_var and default_var else None
            if not field.env_var:
                payload["value"] = None
                payload["value_source"] = None
            elif deployment_set:
                # The process env holds the deployment's value under every name it sets (a stored
                # copy is never applied over it); a field only another worker's deployment sets
                # resolves here to the shared namespace or the field default.
                deployed = settings_field_env_value(os.environ, cls_info.qualname, field)
                if deployed is None:
                    deployed = process_default if process_default is not None else field.default
                payload["value"] = deployed
                payload["value_source"] = "deployment"
            elif stored_value is not None:
                payload["value"] = stored_value
                payload["value_source"] = "stored"
            elif process_default is not None:
                # The field's own var is not stored, but it participates in the shared
                # ``TAI_DEFAULT_*`` namespace and that layer supplies a value — the truth an
                # operator sees, resolved before the bare field default.
                payload["value"] = process_default
                payload["value_source"] = "default_namespace"
            elif stored_default is not None:
                payload["value"] = stored_default
                payload["value_source"] = "default_namespace"
            else:
                payload["value"] = field.default
                payload["value_source"] = "field_default"
            fields.append(payload)
        groups.append(
            {
                "name": cls_info.name,
                "module": cls_info.module,
                "qualname": cls_info.qualname,
                "fields": fields,
            }
        )
    return {"groups": groups}


@operation(
    summary="Merge env changes into the stored env and reload the fleet",
    notes=(unpicking_a_used_tool_is_refused("written"), CALLING_SESSION_ENDS),
    tags=["config"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, UnavailableError, UpstreamError],
    request_model=EnvUpdate,
    response_model=ApplyResponse,
)
async def write_env(env: dict[str, SecretText], secret_keys: list[str] | None = None) -> Any:
    """Merge env changes into the stored env and reload this worker and the fleet.

    A hot-class key is re-read in place. A recycle-class key rolls a worker recycle across the
    fleet: the response's ``recycle`` carries the roll's rows (``null`` when the roll had no worker
    to visit: every worker's reload confirmed no recycle-class key moved off its bound value, or the
    only ones naming one were refused at their epoch build or are the writer whose own restart cannot
    follow as its exit), and when the roll converged and this worker needs its own restart, it
    recycles itself after replying — on the HTTP edge and on every projected tool door alike
    (a post-reply graceful self-exit its supervisor respawns). A write run under a bound the roll's
    waits can outlast (a dispatched job's budget, an armed turn budget) hands the roll to the bus
    member it acts for, which carries it out after the reply and departs itself last, once the roll
    converged, when it needs its own restart: ``roll_deferred`` is then ``true`` and
    ``roll_deferred_to`` names that member, ``recycle`` ``null`` and ``awaiting_respawn`` empty.
    A change that cannot take effect is refused with a 400 before anything is written, naming
    the key, under any spelling of its name: a key that locates the worker bus (a bus URL or the
    bus namespace), a deployment / boot-identity (X-band) key no editor may set, a key the
    deployment sets (set it in the deployment's environment and restart; removing its stored
    copy is allowed), and a value its settings group refuses. A fault the group finds in its
    settings as a whole is named by the group. A group that could not be read before the write
    refuses only what it names of the settings this write changes. A config the server cannot start
    with is refused with a 400 naming the cause, nothing written, also where the cause is a value
    already stored. The few settings the server reads to check a write at all, the worker bus's among them,
    refuse every write while a bad value is stored there, until it is mended.

    ``secret_keys`` (when not ``None``) replaces the operator's secret marks in the same write;
    the marks variable itself is never accepted as an ``env`` key.
    """
    if SECRET_MARKS_ENV_VAR in env:
        raise BadRequestError("set secret marks through the 'secret_keys' field, not as an env key")
    for mark in secret_keys or []:
        if not ENV_KEY_RE.fullmatch(mark):
            raise BadRequestError(f"secret_keys entry {mark!r} is not a valid env key")
    # Merge the env changes through the pipeline: ConfigService validates the
    # effective (resolved) config against the backend-needs-bus invariant, builds it, writes
    # the env, and broadcasts the reload to the whole fleet. An invalid env key or effective
    # config, or one the server cannot start with, rejects before anything is written and maps to 400.
    with translate_config_invariants(BadRequestError):
        try:
            result = await ConfigService.from_app().apply_env_change(env, secret_keys)
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
    return apply_response(result)


@operation(
    summary="Soft-restart the fleet from its manifest, restarting the drifted workers whose reload built",
    notes=(CALLING_SESSION_ENDS_WHERE_TARGETED, RELOADED_WORKERS_ARE_RESTARTED),
    tags=["config"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    request_model=ReloadConfigRequest,
    response_model=FleetReloadResponse,
)
async def reload_config(targets: list[str] | None = None) -> Any:
    """Soft-restart the fleet from its manifest, then restart the workers whose env needs a restart.

    Refreshes env from the config manager, resets every settings cache, and re-initializes from the
    manifest, in-process. Applied on this worker (when it is a target) and broadcast to the fleet (all
    workers, or only ``targets``); the response embeds the per-worker fleet report.

    Heavy (a full re-init); meant for env/config saves, not tool edits. A convergence
    op: its whole purpose is aligning siblings to persisted state, so a failed local
    reload still broadcasts and then re-raises with the fleet report attached.
    """
    outcome = await ConfigService.from_app().reload_fleet(targets, change="the fleet soft restart")
    return fleet_reload_response(outcome)
