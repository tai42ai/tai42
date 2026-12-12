"""A kind's sign-in fall-back setting's value: one credential of its sign-in connector, ``{way, fields}``."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tai42_contract.connectors.providers import ConnectorDescriptor


class SigninFallbackValue(BaseModel):
    """The way of the sign-in connector the value is a credential of, and that way's fields."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    way: str
    fields: dict[str, str] = Field(repr=False)


def signin_fallback_value(setting: str, connector: ConnectorDescriptor, raw: str) -> SigninFallbackValue:
    """``raw``, the value of the fall-back setting ``setting``, read as a credential of ``connector``.

    Checked as a connect checks a connection; a value that is no such credential raises
    ``ValueError`` naming ``setting``. Only a ``form`` way that declares a field holds a credential
    the deployment can set.
    """
    try:
        value = SigninFallbackValue.model_validate_json(raw)
    except ValidationError as exc:
        raise ValueError(f"{setting} must be an object {{way, fields}}") from exc
    way = connector.way(value.way)
    if way is None:
        ways = ", ".join(candidate.id for candidate in connector.ways)
        raise ValueError(f"{setting}: no way {value.way}; the ways are {ways}")
    if way.credential.kind != "form" or not way.credential.fields:
        raise ValueError(f"{setting}: way {way.id} holds nothing the deployment can set")
    declared = {field.key for field in way.credential.fields}
    for key in value.fields:
        if key not in declared:
            raise ValueError(f"{setting}: {key} is not a field of way {way.id}")
    for field in way.credential.fields:
        if field.required and not value.fields.get(field.key):
            raise ValueError(f"{setting}: way {way.id} requires {field.key}")
    return value


__all__ = ["SigninFallbackValue", "signin_fallback_value"]
