"""The limits operations: a person's own figures, and an administrator's read and write of a person's override."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, get_args

from tai42_contract.access_control import acting_principal
from tai42_contract.errors import UnavailableError

from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.adapter import is_json_integer
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.limits.defaults import (
    EnvironmentReach,
    NetworkReach,
    PersonSettingsDefaults,
    person_settings_defaults,
)
from tai42_skeleton.operations.limits.effective import effective_limits, override_of, values_in_effect
from tai42_skeleton.operations.limits.models import CountedLimitFigure, MyLimits, PersonLimits
from tai42_skeleton.operations.limits.person import Person, person_named
from tai42_skeleton.operations.limits.store import (
    OVERRIDE_FIELDS,
    PersonLimitsOverride,
    person_limits_store,
)
from tai42_skeleton.operations.limits.usage import CountedLimit, usage_of

#: The sentence of every refusal that needs a person's settings where no principal acts.
NO_PRINCIPAL_ACTS: Final = "no principal acts, so no person's limits apply"

#: The override's fields whose value is one of a fixed set, each with the values it admits.
_LITERAL_FIELDS: Final[dict[str, tuple[str, ...]]] = {
    "network_reach": get_args(NetworkReach),
    "environment_reach": get_args(EnvironmentReach),
}

#: The override's fields whose value is a positive integer, each with the largest it admits.
_COUNT_FIELDS: Final[dict[str, int]] = {
    field: bound.le
    for field, declared in PersonLimitsOverride.model_fields.items()
    for bound in declared.metadata
    if hasattr(bound, "le")
}


def _person_limits(person: Person, override: PersonLimitsOverride, defaults: PersonSettingsDefaults) -> dict[str, Any]:
    """The answer of the two administrator doors: the override with its unset fields absent, over ``defaults``."""
    assert person.key is not None  # noqa: S101 — person_named answers a person with a key
    return {
        "person": person.key,
        "override": override.model_dump(mode="json", exclude_none=True),
        "defaults": values_in_effect(PersonLimitsOverride(), defaults).model_dump(mode="json"),
        "effective": values_in_effect(override, defaults).model_dump(mode="json"),
    }


def _require_count(field: str, value: Any) -> None:
    if not is_json_integer(value) or value <= 0:
        raise BadRequestError(f"{field} must be a positive integer")
    if value > _COUNT_FIELDS[field]:
        raise BadRequestError(f"{field} must be at most {_COUNT_FIELDS[field]}")


def _require_version_bytes(value: Any, largest: int) -> None:
    """Refuse a person's largest version that is no positive integer or passes ``largest``, the deployment's own."""
    field = "max_publication_version_bytes"
    if is_json_integer(value) and value > largest:
        raise BadRequestError(f"{field} must be at most {largest}, the deployment's largest version")
    _require_count(field, value)


def _require_admitted(field: str, value: Any, defaults: PersonSettingsDefaults) -> None:
    """Refuse a ``value`` the setting ``field`` does not admit."""
    if field == "max_publication_version_bytes":
        _require_version_bytes(value, defaults.publications_max_version_bytes)
    elif field in _COUNT_FIELDS:
        _require_count(field, value)
    elif field in _LITERAL_FIELDS:
        admitted = _LITERAL_FIELDS[field]
        if value not in admitted:
            raise BadRequestError(f"{field} must be {' or '.join(admitted)}")
    elif not isinstance(value, bool):
        raise BadRequestError(f"{field} must be true or false")


def _checked_patch(patch: dict[str, Any], defaults: PersonSettingsDefaults) -> dict[str, Any]:
    """``patch`` once every field it names is a setting and holds a value that setting admits, or ``null``."""
    for field, value in patch.items():
        if field not in OVERRIDE_FIELDS:
            raise BadRequestError(f"{field} is not a per-person setting")
        if value is not None:
            _require_admitted(field, value, defaults)
    return patch


async def _counted(limit: CountedLimit, value: int, principal_ids: Sequence[str]) -> CountedLimitFigure:
    """The counted ``limit``'s ``value`` in effect, with how much of it ``principal_ids`` use now."""
    return CountedLimitFigure(limit=value, used=await usage_of(limit, principal_ids))


@operation(
    summary="Read my limits",
    tags=["limits"],
    errors=[NotSupportedError, OperationFailedError, UnavailableError],
    response_model=MyLimits,
)
async def get_my_limits() -> MyLimits:
    """The caller's per-person settings in effect, with the caller's person's current counts.

    A minted key reads its principal's person's figures.
    """
    principal_id = acting_principal()
    if principal_id is None:
        raise OperationFailedError(NO_PRINCIPAL_ACTS)
    limits = await effective_limits(principal_id)
    values = limits.values
    principals = limits.person.principal_ids
    return MyLimits(
        max_open_sessions=await _counted("max_open_sessions", values.max_open_sessions, principals),
        max_agents=await _counted("max_agents", values.max_agents, principals),
        max_lifetime_seconds=values.max_lifetime_seconds,
        network_reach=values.network_reach,
        environment_reach=values.environment_reach,
        share_with_everyone=values.share_with_everyone,
        max_publications=await _counted("max_publications", values.max_publications, principals),
        max_apps=await _counted("max_apps", values.max_apps, principals),
        max_publication_version_bytes=values.max_publication_version_bytes,
        publish_not_live=values.publish_not_live,
    )


@operation(
    summary="Read a person's limits",
    tags=["limits"],
    errors=[ForbiddenError, NotFoundError, NotSupportedError, UnavailableError],
    response_model=PersonLimits,
)
async def get_person_limits(person: str) -> dict[str, Any]:
    """A person's override, the deployment defaults, the values in effect and the row's key (admin only).

    ``person`` is a member id or any principal id of a person; an id that names no person
    — a service principal's and the deployment's own among them — is a 404.
    """
    require_admin(await resolve_caller())
    resolved = await person_named(person)
    return _person_limits(resolved, await override_of(resolved), person_settings_defaults())


@operation(
    summary="Set a person's limits",
    tags=["limits"],
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError, UnavailableError],
    request_model=PersonLimitsOverride,
    response_model=PersonLimits,
)
async def set_person_limits(person: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Write a person's override (admin only): a field present sets it, ``null`` clears it, an absent one stays.

    Each limit is a positive integer up to its field's maximum, a version's bytes up to the
    deployment's largest version, the network reach ``open`` or ``tools-only``, the environment
    reach ``base`` or ``custom``, and sharing with everyone and publishing without going live
    ``true`` or ``false``. Two writes of one person land one after the other, each over the override the
    other left. The answer is the read's.
    """
    require_admin(await resolve_caller())
    defaults = person_settings_defaults()
    checked = _checked_patch(patch, defaults)
    resolved = await person_named(person)
    assert resolved.key is not None  # noqa: S101 — person_named answers a person with a key
    async with person_limits_store().held(resolved.key) as held:
        written = held.override.model_copy(update=checked)
        await held.put(written)
    return _person_limits(resolved, written, defaults)


__all__ = ["NO_PRINCIPAL_ACTS", "get_my_limits", "get_person_limits", "set_person_limits"]
