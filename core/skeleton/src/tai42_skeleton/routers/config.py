"""HTTP routes for the deployment config surface — ``/api/config/*``.

AUTHED thin adapters over operations in ``tai42_skeleton.operations.config`` and, for the
settings-profile routes, ``tai42_skeleton.operations.settings_profiles``:

* ``GET /api/config/env`` — the stored env config plus the operator's secret-key
  marks; admin-only (``action=secret``), the whole store being one admin-owned
  bulk read.
* ``POST /api/config/env`` — merge ``{"env": {key: value}}`` (all values strings) and,
  when ``secret_keys`` is a list, replace the operator's secret marks; then hot-reload the
  process config; returns the reload result.
* ``GET /api/config/mode`` — the active config backend mode (``file`` or an external provider's mode).
* ``GET /api/config/settings-schema`` — every registered settings group with its
  field metadata and each field's current resolved value; admin-only
  (``action=secret``), the same admin-owned bulk read.
* ``POST /api/config/reload`` — a local soft-restart (refresh env, reset settings
  caches, re-initialize from the manifest), fanned out to every worker when a
  backend is configured.
* ``/api/config/profiles`` and ``/api/config/profiles/{name}[/diff|/versions[/{version}]|/rollback|/apply]``
  — the settings-profile CRUD, diff, version history, rollback and apply.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations import BadRequestError, operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.config import read_env as _read_env_op
from tai42_skeleton.operations.config import read_mode as _read_mode_op
from tai42_skeleton.operations.config import read_settings_schema as _read_settings_schema_op
from tai42_skeleton.operations.config import reload_config as _reload_config_op
from tai42_skeleton.operations.config import write_env as _write_env_op
from tai42_skeleton.operations.settings_profiles import apply_profile as _apply_profile_op
from tai42_skeleton.operations.settings_profiles import delete_profile as _delete_profile_op
from tai42_skeleton.operations.settings_profiles import diff_profile as _diff_profile_op
from tai42_skeleton.operations.settings_profiles import get_profile as _get_profile_op
from tai42_skeleton.operations.settings_profiles import get_profile_version as _get_profile_version_op
from tai42_skeleton.operations.settings_profiles import list_profile_versions as _list_profile_versions_op
from tai42_skeleton.operations.settings_profiles import list_profiles as _list_profiles_op
from tai42_skeleton.operations.settings_profiles import put_profile as _put_profile_op
from tai42_skeleton.operations.settings_profiles import rollback_profile as _rollback_profile_op

#: The config family's door.
API_CONFIG_DOOR = DoorDeclaration(
    name="api:config",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page="settings",
    owner=__name__,
)
register_door(API_CONFIG_DOOR)

_ENV_BODY_SHAPE = 'the env write body is {"env": {name: value}, "secret_keys": [name] | null}'


async def _extract_env_update(request: Request) -> dict[str, Any]:
    """Parse and validate the env-write body at the HTTP edge, preserving the door's hand-authored 400 messages.

    A plain request-model parse would answer 422. Yields the operation's flat ``env`` and
    ``secret_keys`` kwargs.
    """
    body = await read_json_object(request)
    if not isinstance(body.get("env"), dict) or set(body) - {"env", "secret_keys"}:
        raise BadRequestError(_ENV_BODY_SHAPE)
    env = body["env"]
    if not all(isinstance(v, str) for v in env.values()):
        raise BadRequestError("all env values must be strings")
    secret_keys = body.get("secret_keys")
    if secret_keys is not None and (
        not isinstance(secret_keys, list) or not all(isinstance(k, str) for k in secret_keys)
    ):
        raise BadRequestError("'secret_keys' must be a list of strings or null")
    return {"env": env, "secret_keys": secret_keys}


async def _extract_profile_body(request: Request) -> dict[str, Any]:
    """Parse and validate a ``SettingsProfileBody`` (``{description, env, secret_keys}``) at the HTTP edge.

    Preserves the door's hand-authored 400s (a plain request-model parse would answer 422).
    ``description`` and ``secret_keys`` default to empty; ``env`` is a ``{str: str}`` map.
    """
    body = await read_json_object(request)
    description = body.get("description", "")
    if not isinstance(description, str):
        raise BadRequestError("'description' must be a string")
    env = body.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise BadRequestError("'env' must be a JSON object of string values")
    secret_keys = body.get("secret_keys", [])
    if not isinstance(secret_keys, list) or not all(isinstance(k, str) for k in secret_keys):
        raise BadRequestError("'secret_keys' must be a list of strings")
    return {"description": description, "env": env, "secret_keys": secret_keys}


async def _extract_profile_rollback(request: Request) -> dict[str, Any]:
    """The rollback body → the operation's flat ``version`` kwarg.

    A missing or non-integer ``version`` is a loud 400.
    """
    body = await read_json_object(request)
    version = body.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise BadRequestError("body must contain an integer 'version'")
    return {"version": version}


read_env = register_operation_route(
    tai42_app,
    operation_metadata_of(_read_env_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/env",
    method="GET",
    action="secret",
)

write_env = register_operation_route(
    tai42_app,
    operation_metadata_of(_write_env_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/env",
    method="POST",
    context_extractor=_extract_env_update,
    action="fenced",
)

read_mode = register_operation_route(
    tai42_app,
    operation_metadata_of(_read_mode_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/mode",
    method="GET",
    action="read",
)

read_settings_schema = register_operation_route(
    tai42_app,
    operation_metadata_of(_read_settings_schema_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/settings-schema",
    method="GET",
    action="secret",
)

reload_config = register_operation_route(
    tai42_app,
    operation_metadata_of(_reload_config_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/reload",
    method="POST",
    action="fenced",
)

# -- settings profiles --------------------------------------------------------
#
# The action-class per door is PINNED here (never inherited): a list is a plain
# ``read``; reading a profile / a version / the diff exposes REAL secret values, so
# each is the admin-only ``secret`` fence; a save / delete / rollback / apply mutates the
# deployment, so each is the admin-only ``fenced`` mutation. The apply door additionally
# is ``destructive`` + ``reload_gated`` (declared on the operation).

list_profiles = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_profiles_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles",
    method="GET",
    action="read",
)

get_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}",
    method="GET",
    action="secret",
)

put_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}",
    method="PUT",
    context_extractor=_extract_profile_body,
    action="fenced",
)

delete_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}",
    method="DELETE",
    action="fenced",
)

diff_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_diff_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}/diff",
    method="POST",
    action="secret",
)

list_profile_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_profile_versions_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}/versions",
    method="GET",
    action="read",
)

get_profile_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_profile_version_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}/versions/{version}",
    method="GET",
    action="secret",
)

rollback_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}/rollback",
    method="POST",
    context_extractor=_extract_profile_rollback,
    action="fenced",
)

# The apply door — fenced + destructive + reload_gated (the last two declared on the
# operation). NO request body: the profile name in the path is the whole request.
apply_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_apply_profile_op),
    door=API_CONFIG_DOOR.name,
    path="/api/config/profiles/{name}/apply",
    method="POST",
    action="fenced",
)
