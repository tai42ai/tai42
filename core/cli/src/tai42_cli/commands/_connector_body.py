"""A custom connector's definition and credential, read from the options of ``tai connectors add`` and ``edit``.

A definition is read by its type's declaration, as the server lists it, so no type is named here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import typer

from tai42_cli.commands._common import (
    compact,
    merge_assignments,
    parse_assignment_arg,
    read_file_or_stdin,
    reject_double_stdin,
)


def find_type(directory: Mapping[str, Any], type_id: str) -> dict[str, Any]:
    """The declaration of ``type_id`` among the types ``directory`` lists; one it does not list is a usage error."""
    types = {each["id"]: each for each in directory["types"]}
    if type_id not in types:
        raise typer.BadParameter(f"type {type_id} is not a registered type: {', '.join(types)}", param_hint="--type")
    return types[type_id]


# --- The definition --------------------------------------------------------


def _read_field_name(connector_type: Mapping[str, Any], name: str, *, param_hint: str) -> tuple[str, str, str | None]:
    """``FIELD`` or, of a field of pairs, ``FIELD.NAME``: the field, its kind, and the pair's name if given."""
    field, dot, pair = name.partition(".")
    kinds = {each["field"]: each["kind"] for each in connector_type["definition"]}
    if field not in kinds:
        raise typer.BadParameter(
            f"{field} is not a field of type {connector_type['id']}: {', '.join(kinds)}", param_hint=param_hint
        )
    if not dot:
        return field, kinds[field], None
    if kinds[field] != "pairs":
        raise typer.BadParameter(f"{field} is not a field of pairs", param_hint=param_hint)
    if not pair:
        raise typer.BadParameter(f"expected {field}.NAME, got {name!r}", param_hint=param_hint)
    return field, kinds[field], pair


def with_set(
    connector_type: Mapping[str, Any],
    definition: Mapping[str, Any],
    tokens: Sequence[str],
    *,
    client_secret_file: str | None,
    connector_id: Callable[[str], str],
) -> dict[str, Any]:
    """``definition`` with the ``--set`` ``tokens`` in it, each read by its field's kind.

    ``connector_id`` answers the id of a connector written as its id or its name.
    """
    whole: dict[str, str] = {}
    lines: dict[str, list[str]] = {}
    connectors: dict[str, list[str]] = {}
    pairs: dict[str, dict[str, str]] = {}
    sources: dict[str, str] = {}
    for token in tokens:
        name, value = parse_assignment_arg(token, param_hint="--set", form="FIELD=VALUE")
        field, kind, pair = _read_field_name(connector_type, name, param_hint="--set")
        if kind == "pairs":
            if pair is None:
                raise typer.BadParameter(f"expected {field}.NAME=VALUE, got {token!r}", param_hint="--set")
            merge_assignments(pairs.setdefault(field, {}), [(pair, value)], source="--set")
        elif kind == "connectors":
            connectors.setdefault(field, []).append(value)
        elif kind in ("lines", "variables"):
            lines.setdefault(field, []).append(value)
        else:
            merge_assignments(whole, [(field, value)], source="--set")
            if kind == "code" and value.startswith("@"):
                sources[field] = value[1:]
    reject_double_stdin(client_secret_file, *sources.values(), param_hint="--set")
    texts = {field: read_file_or_stdin(source, param_hint="--set") for field, source in sources.items()}
    merged = {field: {**definition.get(field, {}), **values} for field, values in pairs.items()}
    ids = {field: [connector_id(written) for written in named] for field, named in connectors.items()}
    return {**definition, **whole, **texts, **lines, **ids, **merged}


def without_fields(
    connector_type: Mapping[str, Any], definition: Mapping[str, Any], names: Sequence[str]
) -> dict[str, Any]:
    """``definition`` less each ``FIELD`` or ``FIELD.NAME`` of ``names``; one it does not hold is a usage error."""
    left = dict(definition)
    for name in names:
        field, _kind, pair = _read_field_name(connector_type, name, param_hint="--unset")
        if field not in left or (pair is not None and pair not in left[field]):
            raise typer.BadParameter(f"the connector has no {name}", param_hint="--unset")
        if pair is not None:
            left[field] = {key: value for key, value in left[field].items() if key != pair}
        else:
            del left[field]
    return left


#: What an entry of these kinds is stored as, of the names the connector's view gives it.
_ENTRY_KEYS = {"connectors": "id", "variables": "name"}


def stored_definition(connector_type: Mapping[str, Any], view: Mapping[str, Any]) -> dict[str, Any]:
    """The definition as a save takes it, from the one a connector's view carries."""
    definition = dict(view)
    for each in connector_type["definition"]:
        field, entry_key = each["field"], _ENTRY_KEYS.get(each["kind"])
        if entry_key is not None and field in definition:
            definition[field] = [entry[entry_key] for entry in definition[field]]
    return definition


def changes_marked(
    connector_type: Mapping[str, Any], mark: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> bool:
    """Whether a definition field the type marks ``mark`` differs between ``before`` and ``after``."""
    return any(
        each[mark] and before.get(each["field"]) != after.get(each["field"]) for each in connector_type["definition"]
    )


# --- The credential --------------------------------------------------------


def read_client_secret(source: str | None) -> str | None:
    """The client secret in the file ``source`` or, for ``-``, on stdin; an empty one is a usage error."""
    if source is None:
        return None
    secret = read_file_or_stdin(source, param_hint="--client-secret-file").strip()
    if not secret:
        raise typer.BadParameter("the client secret is empty", param_hint="--client-secret-file")
    return secret


def _parse_flag(name: str, value: str) -> bool:
    if value not in ("true", "false"):
        raise typer.BadParameter(f"{name} is true or false, got {value!r}", param_hint="--field")
    return value == "true"


def _parse_credential_field(spec: str) -> dict[str, Any]:
    """One ``--field`` spec as the field a save takes; ``prefix`` is there only where it is given."""
    given: dict[str, str] = {}
    merge_assignments(
        given, (parse_assignment_arg(part, param_hint="--field") for part in spec.split(",")), source="--field"
    )
    unknown = [key for key in given if key not in ("name", "label", "secret", "required", "prefix")]
    if unknown:
        raise typer.BadParameter(
            f"{unknown[0]} is not one of name, label, secret, required, prefix", param_hint="--field"
        )
    if not given.get("name"):
        raise typer.BadParameter(f"a field needs a name, got {spec!r}", param_hint="--field")
    field: dict[str, Any] = {
        "name": given["name"],
        "label": given.get("label", given["name"]),
        "secret": _parse_flag("secret", given.get("secret", "true")),
        "required": _parse_flag("required", given.get("required", "true")),
    }
    if "prefix" in given:
        field["prefix"] = given["prefix"]
    return field


def read_credential(
    *,
    no_credential: bool,
    oauth: bool,
    fields: Sequence[str] | None,
    client_id: str | None,
    client_secret_file: str | None,
    auth_method: str | None,
) -> dict[str, Any] | None:
    """The credential the options declare, ``None`` where none is named."""
    if [no_credential, oauth, bool(fields)].count(True) > 1:
        raise typer.BadParameter("pass only one of --no-credential, --oauth and --field")
    if client_id is None and (client_secret_file is not None or auth_method is not None):
        raise typer.BadParameter("--client-secret-file and --auth-method need --client-id")
    if client_id is not None and not oauth:
        raise typer.BadParameter("--client-id is given with --oauth alone")
    if no_credential:
        return {"kind": "none"}
    if fields:
        return {"kind": "form", "fields": [_parse_credential_field(spec) for spec in fields]}
    if not oauth:
        return None
    if client_id is None:
        return {"kind": "oauth"}
    client = {
        "client_id": client_id,
        "client_secret": read_client_secret(client_secret_file),
        "token_endpoint_auth_method": auth_method,
    }
    return {"kind": "oauth", "client": compact(client)}


def changes_credential(stored: Mapping[str, Any], given: Mapping[str, Any] | None) -> bool:
    """Whether ``given`` asks a person for something else than ``stored`` does; a sign-in's client does not count."""
    if given is None:
        return False
    if given["kind"] != stored["kind"]:
        return True
    return given["kind"] == "form" and [{"prefix": "", **field} for field in given["fields"]] != [
        {"prefix": "", **field} for field in stored["fields"]
    ]
