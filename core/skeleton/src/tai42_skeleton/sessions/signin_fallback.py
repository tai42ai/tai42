"""A kind's sign-in fall-back value, one credential of its sign-in connector: checked at each write and resolution."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from functools import partial

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.connectors.providers.registry import get_connector, not_installed_message
from tai42_skeleton.connectors.service.connection_service.validation import (
    MissingWayFieldError,
    UnknownWayFieldError,
    offered_ways,
    validate_fields,
)
from tai42_skeleton.sessions.kind_setting_writes import CheckedSetting, refuse_kind_setting_writes


class SigninFallbackValue(BaseModel):
    """The way of the sign-in connector the value is a credential of, and that way's fields."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    way: str
    fields: dict[str, str] = Field(repr=False)


def signin_fallback_value(setting: str, connector: ConnectorDescriptor, raw: str) -> SigninFallbackValue:
    """``raw``, the value of the fall-back setting ``setting``, read as a credential of ``connector``.

    Its fields are checked as a connection's; a value that is no such credential raises
    ``ValueError`` naming ``setting``. Only a ``form`` way that declares a field holds a credential
    the deployment can set.
    """
    try:
        value = SigninFallbackValue.model_validate_json(raw)
    except ValidationError as exc:
        raise ValueError(f"{setting} must be an object {{way, fields}}") from exc
    offered = {way.id: way for way in offered_ways(connector)}
    way = offered.get(value.way)
    if way is None:
        raise ValueError(f"{setting}: no way {value.way}; the ways are {', '.join(offered)}")
    if way.credential.kind != "form" or not way.credential.fields:
        raise ValueError(f"{setting}: way {way.id} holds nothing the deployment can set")
    try:
        validate_fields(way, value.fields)
    except UnknownWayFieldError as exc:
        raise ValueError(f"{setting}: {exc}") from exc
    except MissingWayFieldError as exc:
        raise ValueError(f"{setting}: way {exc.way} requires {exc.key}") from exc
    return value


def installed_signin_fallback_value(setting: str, connector_id: str, raw: str) -> SigninFallbackValue:
    """``raw``, the value of the fall-back setting ``setting``, read as a credential of the installed ``connector_id``.

    The connector is the installed one the connect reads; one not installed, or a value that is no
    credential of it, raises ``ValueError`` naming ``setting``.
    """
    try:
        connector = get_connector(connector_id).descriptor
    except KeyError as exc:
        raise ValueError(f"{setting}: {not_installed_message(connector_id)}") from exc
    return signin_fallback_value(setting, connector, raw)


def refuse_invalid_signin_fallbacks(
    changes: Mapping[str, str], stored: Mapping[str, str], loaded: Iterable[PluginSpec]
) -> None:
    """Refuse a write setting a loaded kind's fall-back setting to a value that is no credential of its connector.

    ``loaded`` are the specs of the plugins the manifest as the write leaves it loads: each
    ``agent-kind`` item's ``signin_fallback_setting`` and connector block are read from them, never
    from a registered kind, so the write that brings a kind is judged before its module is imported.
    """
    refuse_kind_setting_writes(changes, stored, _signin_fallback_settings(loaded))


def _signin_fallback_settings(loaded: Iterable[PluginSpec]) -> Iterator[CheckedSetting]:
    for spec in loaded:
        for item in spec.provides:
            setting = item.signin_fallback_setting
            if setting is None:
                continue
            if item.connector is None:
                raise AssertionError("the item validator admits the setting only beside a connector")
            yield setting, partial(signin_fallback_value, setting, item.connector)


__all__ = [
    "SigninFallbackValue",
    "installed_signin_fallback_value",
    "refuse_invalid_signin_fallbacks",
    "signin_fallback_value",
]
