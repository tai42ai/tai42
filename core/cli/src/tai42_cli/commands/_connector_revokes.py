"""How many connections an act that ends connectors revokes, said before it and after it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import echo_stderr
from tai42_cli.render import one_line, write_text


def _counted(noun: Mapping[str, str], count: int) -> str:
    return f"{count} {noun['one' if count == 1 else 'many']}"


def warn_revokes(noun: Mapping[str, str], count: int, *, others: int = 0) -> bool:
    """Say on stderr that an act revokes ``count`` connections, ``others`` of them other people's; whether any."""
    if count == 0:
        return False
    of_others = f" ({others} of other people)" if others else ""
    echo_stderr(one_line(f"This revokes {_counted(noun, count)}{of_others}"))
    return True


def warn_connectors_revoked(client: ApiClient, connectors: Sequence[Mapping[str, Any]]) -> bool:
    """Say what an act revokes of each of ``connectors``, as the server shows them to the caller.

    Returns whether any is known to have a connection.
    """
    if not connectors:
        return False
    # A connection's field values are shown to its owner alone.
    own = Counter(
        connection["connector_id"]
        for connection in client.get("/api/connections")["items"]
        if connection["values"] is not None and connection["state"] != "revoked"
    )
    warned = [_warn_connector_revoked(each, own[each["id"]]) for each in connectors]
    return any(warned)


def _warn_connector_revoked(connector: Mapping[str, Any], own: int) -> bool:
    """Say what an act revokes of ``connector``, the caller holding ``own``; whether any is known of."""
    noun, others = connector["noun"], connector["others_connected"]
    if others is not None:
        return warn_revokes(noun, own + others, others=others)
    if own:
        echo_stderr(
            one_line(f"This revokes {_counted(noun, own)} of yours; how many of other people is not shown to you")
        )
        return True
    echo_stderr(one_line(f"How many {noun['many']} of other people this revokes is not shown to you"))
    return False


def print_revoked(noun: Mapping[str, str], count: int, connector_id: str) -> None:
    """Print how many connections of ``connector_id`` the act revoked."""
    write_text(one_line(f"Revoked {_counted(noun, count)} of {connector_id}."))
