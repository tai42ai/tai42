"""The two declarations a kind answers when called — its engine hosts and its state lifetime — read and checked once.

The open's route refuses an invalid answer with ``503`` and the holder fails its create with it;
both read it here, so the text is one.
"""

from __future__ import annotations

from tai42_contract.agent_kinds import AgentKind


class KindDeclarationError(Exception):
    """A kind's declaration that raised or answered a value of the wrong shape; its text names the kind."""


def read_engine_hosts(kind: AgentKind) -> list[str]:
    """The host names ``kind`` declares now; a raise or anything but a list of strings is refused."""
    try:
        hosts: object = kind.engine_hosts()
    except Exception as exc:
        raise KindDeclarationError(f"agent kind {kind.name} declares no valid engine hosts: {exc}") from exc
    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
        raise KindDeclarationError(f"agent kind {kind.name} declares no valid engine hosts: {hosts!r}")
    return list(hosts)


def read_state_lifetime(kind: AgentKind) -> int | None:
    """The state lifetime ``kind`` declares now, in seconds, or ``None`` for a kind that declares none."""
    declaration = kind.state_lifetime_seconds
    if declaration is None:
        return None
    try:
        seconds: object = declaration()
    except Exception as exc:
        raise KindDeclarationError(f"agent kind {kind.name} declares no valid state lifetime: {exc}") from exc
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        raise KindDeclarationError(f"agent kind {kind.name} declares no valid state lifetime: {seconds!r}")
    return seconds


__all__ = ["KindDeclarationError", "read_engine_hosts", "read_state_lifetime"]
