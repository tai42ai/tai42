"""The limits operations: a person's own figures, and an administrator's read and write of a person's override."""

from __future__ import annotations

from typing import Any, Final, get_args

from tai42_contract.errors import UnavailableError

from tai42_skeleton.access_control.user import acting_principal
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
    idle_shutdown_exceeds_lifetime,
    person_settings_defaults,
)
from tai42_skeleton.operations.limits.effective import effective_limits, override_of, values_in_effect
from tai42_skeleton.operations.limits.models import CountedLimitFigure, MyLimits, PersonLimits
from tai42_skeleton.operations.limits.person import Person, person_named
from tai42_skeleton.operations.limits.store import (
    LIMIT_VALUE_MAX,
    OVERRIDE_FIELDS,
    PersonLimitsOverride,
    person_limits_store,
)
from tai42_skeleton.operations.limits.usage import usage_of

#: The sentence of every refusal that needs a person's settings where no principal acts.
NO_PRINCIPAL_ACTS: Final = "no principal acts, so no person's limits apply"

#: The override's fields whose value is one of a fixed set, each with the values it admits.
_LITERAL_FIELDS: Final[dict[str, tuple[str, ...]]] = {
    "network_reach": get_args(NetworkReach),
    "environment_reach": get_args(EnvironmentReach),
}

#: The override's field whose value is a name the platform never reads.
_NAME_FIELD: Final = "disk_class"

#: The override's fields whose value is a positive integer a limit's column holds.
_COUNT_FIELDS: Final = tuple(
    field for field in OVERRIDE_FIELDS if field not in _LITERAL_FIELDS and field != _NAME_FIELD
)


def _person_limits(person: Person, override: PersonLimitsOverride, defaults: PersonSettingsDefaults) -> dict[str, Any]:
    """The answer of the two administrator doors: the override with its unset fields absent, over ``defaults``."""
    assert person.key is not None  # noqa: S101 — person_named answers a person with a key
    return {
        "person": person.key,
        "override": override.model_dump(mode="json", exclude_none=True),
        "defaults": values_in_effect(PersonLimitsOverride(), defaults).model_dump(mode="json"),
        "effective": values_in_effect(override, defaults).model_dump(mode="json"),
    }


def _checked_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """``patch`` once every field it names is a setting and holds a value that setting admits, or ``null``."""
    for field, value in patch.items():
        if field in _COUNT_FIELDS:
            if value is None:
                continue
            if not is_json_integer(value) or value <= 0:
                raise BadRequestError(f"{field} must be a positive integer")
            if value > LIMIT_VALUE_MAX:
                raise BadRequestError(f"{field} must be at most {LIMIT_VALUE_MAX}")
        elif field in _LITERAL_FIELDS:
            admitted = _LITERAL_FIELDS[field]
            if value is not None and value not in admitted:
                raise BadRequestError(f"{field} must be {' or '.join(admitted)}")
        elif field == _NAME_FIELD:
            if value is not None and (not isinstance(value, str) or not value):
                raise BadRequestError(f"{field} must be a non-empty string")
        else:
            raise BadRequestError(f"{field} is not a per-person setting")
    return patch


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
        max_open_sessions=CountedLimitFigure(
            limit=values.max_open_sessions, used=await usage_of("max_open_sessions", principals)
        ),
        max_agents=CountedLimitFigure(limit=values.max_agents, used=await usage_of("max_agents", principals)),
        max_lifetime_seconds=values.max_lifetime_seconds,
        idle_shutdown_seconds=values.idle_shutdown_seconds,
        network_reach=values.network_reach,
        environment_reach=values.environment_reach,
        disk_class=values.disk_class,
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

    Each limit is a positive integer of at most 9223372036854775807, the network reach ``open``
    or ``tools-only``, the environment reach ``base`` or ``custom`` and the disk class a non-empty
    name; the idle shutdown in effect may not exceed the lifetime in effect.
    Two writes of one person land one after the other, each checked against the override the
    other left. The answer is the read's.
    """
    require_admin(await resolve_caller())
    checked = _checked_patch(patch)
    resolved = await person_named(person)
    assert resolved.key is not None  # noqa: S101 — person_named answers a person with a key
    defaults = person_settings_defaults()
    async with person_limits_store().held(resolved.key) as held:
        written = held.override.model_copy(update=checked)
        values = values_in_effect(written, defaults)
        if idle_shutdown_exceeds_lifetime(values.idle_shutdown_seconds, values.max_lifetime_seconds):
            raise BadRequestError("idle_shutdown_seconds cannot exceed max_lifetime_seconds")
        await held.put(written)
    return _person_limits(resolved, written, defaults)


__all__ = ["NO_PRINCIPAL_ACTS", "get_my_limits", "get_person_limits", "set_person_limits"]
