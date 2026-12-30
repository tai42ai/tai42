"""The names tools are served under, and the texts that refuse one.

A leaf module with no app import, so a consumer that only needs a naming rule (a client
looking up a connected server's tool on the served surface) imports it without loading the
tool-binding engine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.chosen_name import SERVED_JOIN
from tai42_contract.tools import TOOL_NAME_MAX_LEN

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from tai42_contract.manifest import TaiMCPConfig

    from tai42_skeleton.connectors.providers.registry import ConnectorEntry


def as_served(name: str) -> str:
    """``name``, a server's title or its tool's own name, as it stands in a served name: lower-cased, ``-`` as ``_``."""
    return name.lower().replace("-", "_")


def normalized_name(prefix: str, name: str) -> str:
    """The served name of a server's tool ``name`` under ``prefix``: ``<prefix>__<name>``, the join always written."""
    return f"{as_served(prefix)}{SERVED_JOIN}{as_served(name)}"


def is_served_under(prefix: str, name: str) -> bool:
    """Whether ``name`` is a served name of a server whose tools are served under ``prefix``."""
    own = name.removeprefix(as_served(prefix) + SERVED_JOIN)
    return own not in ("", name) and normalized_name(prefix, own) == name


def connector_server_name(connector: str, sub_service: str, sub_services: Collection[str]) -> str:
    """The name of a connector's server of ``sub_service``: ``connector``, with the sub-service where it has several."""
    return f"{connector}_{sub_service}" if len(sub_services) > 1 else connector


def connector_prefixes(name: str, sub_services: Collection[str]) -> list[str]:
    """The prefixes a connector named ``name`` holds: its name, and its server's for each of several sub-services."""
    return list(dict.fromkeys([name, *(connector_server_name(name, sub, sub_services) for sub in sub_services)]))


def served_prefixes(connector: ConnectorEntry) -> list[str]:
    """Every prefix ``connector`` holds (:func:`connector_prefixes`)."""
    return connector_prefixes(connector.name, connector.descriptor.sub_services)


def connector_names(connectors: Iterable[ConnectorEntry], entries: Iterable[TaiMCPConfig]) -> dict[str, str]:
    """The holder of each connector's name: of ``connectors``, then of the ``mcp`` ``entries``' titles."""
    names: dict[str, str] = {}
    for connector in connectors:
        names.update(dict.fromkeys(served_prefixes(connector), f"connector {connector.name}"))
    for entry in entries:
        names.setdefault(as_served(entry.title), f"the manifest entry {entry.title}")
    return names


def prefix_of(name: str) -> str | None:
    """The prefix ``name`` is served under: the text before its first ``__``, ``None`` for a name with none."""
    prefix, join, _own = name.partition(SERVED_JOIN)
    return prefix if join else None


def prefix_holder(name: str, holders: Mapping[str, str]) -> str | None:
    """The holder of the prefix ``name`` is served under (:func:`prefix_of`), ``holders`` giving each prefix's.

    ``None`` for a name served under none, or whose prefix ``holders`` does not give.
    """
    prefix = prefix_of(name)
    return None if prefix is None else holders.get(prefix)


def toolkit_tool_name(toolkit: str, name: str) -> str:
    """The name a toolkit's tool ``name`` is bound under: ``<toolkit>_<name>``, or ``name`` where it carries the prefix.

    Both parts are written :func:`as_served`. The prefix is carried up to its ``_``: ``slacker``
    under ``slack`` is bound as ``slack_slacker``.
    """
    name, prefix = as_served(name), as_served(toolkit)
    already_prefixed = name == prefix or name.startswith(prefix + "_")
    return name if not prefix or already_prefixed else f"{prefix}_{name}"


def name_length_refusal(name: str) -> str | None:
    """Why the served name ``name`` is too long to bind, ``None`` where it is not."""
    if len(name) <= TOOL_NAME_MAX_LEN:
        return None
    return f"{name} is longer than {TOOL_NAME_MAX_LEN} characters"


def name_taken_refusal(name: str, holder: str) -> str:
    """The refusal of ``name``, which ``holder`` holds."""
    return f"{name} is taken by {holder}"
