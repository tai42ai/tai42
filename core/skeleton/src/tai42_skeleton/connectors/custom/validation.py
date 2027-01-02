"""The one validation of a custom connector's declaration against its type.

Every refusal is a ``ValueError`` whose text opens with ``connector <name>: ``, the name the maker
gave the connector. The declaration is read from the type alone; no type is named here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any, Final, cast
from urllib.parse import urlsplit

from pydantic import ValidationError
from tai42_contract.connectors.providers import ConnectorDescriptor, connector_ways_refusal
from tai42_contract.connectors.types import (
    ConnectorType,
    CustomConnectorRecord,
    CustomCredential,
    DefinitionFieldKind,
    FormCredential,
    connector_types,
    get_connector_type,
)
from tai42_contract.plugins.field_validation import check_one_line, has_disallowed_control_char
from tai42_contract.urls import check_web_url, is_loopback_host

from tai42_skeleton.connectors.providers.registry import SEED_CATEGORY_IDS


def _source(name: str) -> str:
    return f"connector {name}"


def _refused(name: str, text: str) -> ValueError:
    return ValueError(f"{_source(name)}: {text}")


# -- the definition --------------------------------------------------------------------------------


def _check_text(field: str, value: object) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a text")  # noqa: TRY004 - the definition's door reads every refused field as a ValueError
    if value:
        check_one_line(value, field=field)


def check_server_url(field: str, value: object) -> None:
    """Refuse a ``value`` of ``field`` that is not the address of a server: https, http on a loopback host alone."""
    refusal = f"{field} must be an https URL (http for a loopback host)"
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        raise ValueError(refusal)
    check_web_url(value, field=field, schemes=("https", "http"))
    split = urlsplit(value)
    if split.scheme == "http" and not is_loopback_host(split.hostname or ""):
        raise ValueError(refusal)


def _check_lines(field: str, value: object) -> None:
    if not isinstance(value, list) or any(
        not isinstance(line, str) or has_disallowed_control_char(line) for line in cast("list[object]", value)
    ):
        raise ValueError(f"{field} must be a list of lines with no control characters")


def _check_pairs(field: str, value: object) -> None:
    if not isinstance(value, dict) or any(
        not isinstance(text, str) for pair in cast("dict[object, object]", value).items() for text in pair
    ):
        raise ValueError(f"{field} must be texts by name")


def _check_code(field: str, value: object) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a source text")  # noqa: TRY004 - the text a request sent; the check around it answers a ValueError as a bad request


_KIND_CHECKS: Final[dict[DefinitionFieldKind, Callable[[str, object], None]]] = {
    "url": check_server_url,
    "text": _check_text,
    "lines": _check_lines,
    "pairs": _check_pairs,
    "code": _check_code,
    "connectors": _check_lines,
    "variables": _check_lines,
}


def check_definition(name: str, connector_type: ConnectorType, definition: Mapping[str, Any]) -> None:
    """Refuse a ``definition`` that is not a value of its kind per field of ``connector_type``.

    A key that is no field of the type, a required field absent or empty, and a value of another kind
    are refused, each naming the field. What a ``connectors`` or a ``variables`` field names is not looked up.
    """
    fields = {field.field: field for field in connector_type.definition}
    for key in definition:
        if key not in fields:
            raise _refused(name, f"{key} is not a field of type {connector_type.id}")
    for key, field in fields.items():
        value = definition.get(key)
        if field.required and value in (None, "", [], {}):
            raise _refused(name, f"{key} is required")
        if key not in definition:
            continue
        try:
            _KIND_CHECKS[field.kind](key, value)
        except ValueError as exc:
            raise _refused(name, str(exc)) from exc


# -- the credential --------------------------------------------------------------------------------


def check_credential_kind(name: str, connector_type: ConnectorType, kind: str) -> None:
    """Refuse a credential ``kind`` that ``connector_type`` does not take."""
    kinds = connector_type.credential.kinds
    if kind not in kinds:
        raise _refused(name, f"credential kind {kind} is not one of {connector_type.id}'s kinds: {', '.join(kinds)}")


def _check_credential(name: str, connector_type: ConnectorType, credential: CustomCredential) -> None:
    check_credential_kind(name, connector_type, credential.kind)
    if not isinstance(credential, FormCredential):
        return
    rule = connector_type.credential
    for field in credential.fields:
        if rule.field_name is not None and re.fullmatch(rule.field_name, field.name) is None:
            raise _refused(name, f"field name {field.name} must match {rule.field_name}")
        if field.prefix and not rule.prefix:
            raise _refused(name, f"prefix is not a field option of {connector_type.id}")


# -- the whole declaration -------------------------------------------------------------------------


def declared_type(name: str, type_id: str) -> ConnectorType:
    """The type registered under ``type_id``; one that is not registered is refused, naming those that are."""
    connector_type = get_connector_type(type_id)
    if connector_type is None:
        registered = ", ".join(known.id for known in connector_types())
        raise _refused(name, f"type {type_id} is not a registered type: {registered}")
    return connector_type


def check_type_fields(
    name: str, connector_type: ConnectorType, *, sandbox_profile: str | None, runs_as: str | None
) -> None:
    """Refuse a sandbox profile or a key to run as given to a connector whose ``connector_type`` takes none."""
    if sandbox_profile is not None and connector_type.launch != "sandbox":
        raise _refused(name, f"sandbox_profile is not a field of type {connector_type.id}")
    if runs_as is not None and connector_type.runs_as == "none":
        raise _refused(name, f"runs_as is not a field of type {connector_type.id}")


def _error_text(error: Mapping[str, Any]) -> str:
    """A model refusal's own words, less the prefix pydantic puts before a validator's text."""
    return str(error.get("ctx", {}).get("error", error["msg"]))


def validated_declaration(record: CustomConnectorRecord) -> ConnectorDescriptor:
    """The declaration ``record`` compiles to, once all of it is validated against its type."""
    name = record.name
    connector_type = declared_type(name, record.type)
    check_type_fields(name, connector_type, sandbox_profile=record.sandbox_profile, runs_as=record.runs_as)
    if record.category not in SEED_CATEGORY_IDS:
        raise _refused(name, f"category {record.category} is not one of: {', '.join(SEED_CATEGORY_IDS)}")
    check_definition(name, connector_type, record.definition)
    _check_credential(name, connector_type, record.credential)
    try:
        descriptor = connector_type.compile(record)
        if record.session_ttl_seconds is not None:
            descriptor = ConnectorDescriptor.model_validate(
                {**dict(descriptor), "session_ttl": record.session_ttl_seconds}
            )
    except ValidationError as exc:
        texts = [_error_text(error) for error in exc.errors(include_url=False)]
        raise _refused(name, "; ".join(texts)) from exc
    refusal = connector_ways_refusal(_source(name), descriptor)
    if refusal is not None:
        raise ValueError(refusal)
    return descriptor
