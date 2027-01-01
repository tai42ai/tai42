"""A kind's sign-in credential in its one order.

The owner's own connection of the sign-in connector, else the deployment's shared one, else the
kind's fall-back setting's value, read as a credential of the installed connector. The step that
reaches a connection is the caller's: a turn serves it, a create only chooses it.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tai42_kit.settings.field_values import present_env_value

from tai42_skeleton.sessions.signin_fallback import SigninFallbackValue, installed_signin_fallback_value


class SigninFallbackRefusedError(Exception):
    """The fall-back setting's value is no credential of the installed sign-in connector; the text names the setting."""


@dataclass(frozen=True)
class SigninFallback:
    """The fall-back setting the order reached, its value as set, and that value read as a credential."""

    setting: str
    value: str
    credential: SigninFallbackValue


async def signin_credential[T](
    connector_id: str,
    fallback_setting: str | None,
    owner: str,
    connection: Callable[[str, str], Awaitable[T | None]],
) -> T | SigninFallback | None:
    """``owner``'s connection of ``connector_id`` as ``connection`` reaches it, else the fall-back's value.

    ``None`` where neither is reached; a fall-back value that is no credential of the installed
    ``connector_id`` raises :class:`SigninFallbackRefusedError`.
    """
    reached = await connection(connector_id, owner)
    if reached is not None:
        return reached
    if fallback_setting is None:
        return None
    value = present_env_value(os.environ, fallback_setting)
    if value is None:
        return None
    try:
        credential = installed_signin_fallback_value(fallback_setting, connector_id, value)
    except ValueError as exc:
        raise SigninFallbackRefusedError(str(exc)) from exc
    return SigninFallback(fallback_setting, value, credential)


__all__ = ["SigninFallback", "SigninFallbackRefusedError", "signin_credential"]
