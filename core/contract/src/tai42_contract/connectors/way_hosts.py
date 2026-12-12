"""A connector way's hosts: the host names a way declares over its non-secret fields, and their expansion.

An entry is a host-name template, ``{key}`` naming a field of the way, or a by-value host, which picks
its template by the connection's value of one field. A field whose value is a URL gives its host.
An entry over a field the connection holds no value for names nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, field_validator

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


def template_keys(template: str) -> list[str]:
    """The field keys ``template`` names, in order; a template with an empty name or a stray brace is refused."""
    if not template:
        raise ValueError("a host template is empty")
    keys = _PLACEHOLDER.findall(template)
    rest = _PLACEHOLDER.sub("", template)
    if "" in keys or "{" in rest or "}" in rest:
        raise ValueError(f"host template {template!r} names each field as {{key}}, its braces closed and never empty")
    return keys


class HostByValue(BaseModel):
    """A host picked by the connection's value of ``field``: the template ``hosts`` names for it, else ``otherwise``."""

    model_config = ConfigDict(extra="forbid")

    field: str
    hosts: dict[str, str]
    otherwise: str

    @field_validator("hosts")
    @classmethod
    def _check_hosts(cls, value: dict[str, str]) -> dict[str, str]:
        for template in value.values():
            template_keys(template)
        return value

    @field_validator("otherwise")
    @classmethod
    def _check_otherwise(cls, value: str) -> str:
        template_keys(value)
        return value


#: One entry of a way's ``hosts``.
WayHost = str | HostByValue


def check_way_hosts(entries: list[WayHost]) -> list[WayHost]:
    """``entries`` with each template's shape checked."""
    for entry in entries:
        if isinstance(entry, str):
            template_keys(entry)
    return entries


def way_host_keys(entry: WayHost) -> list[str]:
    """Every field key ``entry`` reads: a template's names; a by-value host's ``field`` and each of its templates'."""
    if isinstance(entry, str):
        return template_keys(entry)
    keys = [entry.field]
    for template in [*entry.hosts.values(), entry.otherwise]:
        keys.extend(template_keys(template))
    return keys


def _host_of(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme and parts.hostname:
        return parts.hostname
    return value


def _expanded(template: str, fields: Mapping[str, str]) -> str | None:
    values: dict[str, str] = {}
    for key in template_keys(template):
        value = fields.get(key)
        if not value:
            return None
        values[key] = _host_of(value)
    return _PLACEHOLDER.sub(lambda match: values[match.group(1)], template)


def expand_way_hosts(entries: Sequence[WayHost], fields: Mapping[str, str]) -> list[str]:
    """The host names ``entries`` give over a connection's ``fields``, in order; reads only the keys they name."""
    names: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            template = entry
        else:
            value = fields.get(entry.field)
            if not value:
                continue
            template = entry.hosts.get(value, entry.otherwise)
        name = _expanded(template, fields)
        if name is not None:
            names.append(name)
    return names


def unnamed_keys(entries: Iterable[WayHost], non_secret: set[str]) -> list[str]:
    """The keys ``entries`` read that are not in ``non_secret``, each once, in the order first read."""
    found: list[str] = []
    for entry in entries:
        for key in way_host_keys(entry):
            if key not in non_secret and key not in found:
                found.append(key)
    return found


__all__ = [
    "HostByValue",
    "WayHost",
    "check_way_hosts",
    "expand_way_hosts",
    "template_keys",
    "unnamed_keys",
    "way_host_keys",
]
