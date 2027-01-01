"""The named error for a setting a feature needs and the deployment has not set.

A feature whose connection identity is unset must fail LOUDLY at use, naming the
env var that turns it on — never a raw ``AttributeError``/``TypeError`` from a
``None`` reaching connection building, and never a silent localhost default. The
message shape is fixed so every gate reads the same:

    ``<subject> is not configured: set <ENV_VAR>.``

extended, where the field also participates in the shared ``TAI_DEFAULT_*``
namespace, with that alternative:

    ``<subject> is not configured: set <ENV_VAR> (or TAI_DEFAULT_REDIS_URL).``

``unset_required_settings`` names the required settings of a group the deployment leaves unset,
for the kinds row.
"""

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings
from tai42_contract.errors import CallerFacingError

from tai42_kit.settings.default_namespace import default_wins_unlogged
from tai42_kit.settings.field_values import fold_env_name
from tai42_kit.settings.value_refusals import _described, _fields_by_place


class NotConfiguredError(CallerFacingError):
    """A feature was used while a setting it needs is unset or empty.

    Not a ``ValueError``: the deployment is at fault, never the value a caller passed. The
    message names the feature and the env var to set.
    """


def not_configured_message(subject: str, env_var: str, default_var: str | None = None) -> str:
    """The named-error message for an unset connection setting.

    ``default_var`` is the field's ``TAI_DEFAULT_*`` alternative, named in the
    message when the field participates in the shared namespace; omit it for a
    field that only its own env var can set.
    """
    if default_var is None:
        return f"{subject} is not configured: set {env_var}."
    return f"{subject} is not configured: set {env_var} (or {default_var})."


def require[T](value: T | None, subject: str, env_var: str, default_var: str | None = None) -> T:
    """The configured ``value``, or raise the named error when it is ``None``."""
    if value is None:
        raise NotConfiguredError(not_configured_message(subject, env_var, default_var))
    return value


def require_secret(value: SecretStr | None, subject: str, env_var: str, default_var: str | None = None) -> str:
    """The secret's plaintext, or raise on unset OR empty — fail CLOSED.

    A secret that gates a trust boundary must not be satisfiable by an empty
    value, so both the unset and the empty cases raise.
    """
    secret = require(value, subject, env_var, default_var).get_secret_value()
    if not secret:
        raise NotConfiguredError(f"{env_var} is set but empty")
    return secret


def unset_required_settings(group: type[BaseSettings]) -> tuple[str, ...]:
    """The env vars of the required settings of ``group`` the deployment has not set, in the group's field order.

    ``()`` when the group reads. A refusal of a set value propagates: a wrong value is the deployment's
    fault, said where the group is read, never folded into "not set".
    """
    try:
        with default_wins_unlogged():
            group()
    except ValidationError as exc:
        errors = exc.errors(include_url=False)
        unset = [error["loc"][0] for error in errors if error["type"] == "missing" and len(error["loc"]) == 1]
        if len(unset) != len(errors):
            raise
        info = _described(group)
        by_place = _fields_by_place(info)
        unset_fields = [by_place[fold_env_name(str(place))] for place in unset]
        return tuple(field.env_var for field in info.fields if field in unset_fields)
    return ()
