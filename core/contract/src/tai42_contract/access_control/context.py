"""Request-scoped caller-identity context.

The host binds the calling user's id into a context variable for the duration of
each request it identifies; any plugin reads it back through :func:`get_current_user_id`
without depending on the host. The value defaults to ``None`` — an anonymous
caller, or any code path running outside a bound request.

Beside it, the host binds whether the identity a run acts as is authorized to READ
SECRETS (the ``action=secret`` admin fence) into a parallel variable read back through
:func:`caller_may_read_secrets`, rebinding it each time a run binds the identity it acts
as — a request's, a fire's, a worker job's. It defaults to ``False`` — fail-closed: an
anonymous caller, or code running where no identity is bound, is never treated as
secret-capable. A plugin gates a host-secret-exposing primitive on it so the reach of that
primitive is by construction identical to the reach of the secret fence.

With that same identity the host binds an opaque value standing for its rights, read back
through :func:`acting_identity`: what a plugin keeps a thing under when the thing was made with
the rights of the run that made it. Beside that value it binds the id of the account the run acts as,
read back through :func:`acting_principal`.

While the host validates a request's credential it binds the protected resource the
request addresses, read back through :func:`get_request_resource`, so an identity
provider can bind a token's audience to the endpoint it was issued for.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

__all__ = [
    "acting_identity",
    "acting_principal",
    "caller_may_read_secrets",
    "get_current_user_id",
    "get_request_resource",
    "reset_acting_identity",
    "reset_acting_principal",
    "reset_request_resource",
    "reset_request_secret_capability",
    "reset_request_user_id",
    "set_acting_identity",
    "set_acting_principal",
    "set_request_resource",
    "set_request_secret_capability",
    "set_request_user_id",
]

_current_user_id: ContextVar[str | None] = ContextVar("tai42_current_user_id", default=None)
_current_secret_capability: ContextVar[bool] = ContextVar("tai42_current_secret_capability", default=False)
_current_acting_identity: ContextVar[str | None] = ContextVar("tai42_current_acting_identity", default=None)
_current_acting_principal: ContextVar[str | None] = ContextVar("tai42_current_acting_principal", default=None)
_current_request_resource: ContextVar[str | None] = ContextVar("tai42_current_request_resource", default=None)


def get_current_user_id() -> str | None:
    """Return the calling user's id for the current request, or ``None`` when no caller is bound.

    No caller is bound for an anonymous request, or for code running outside a request.
    """
    return _current_user_id.get()


def set_request_user_id(user_id: str | None) -> Token[str | None]:
    """Bind ``user_id`` as the current context's caller and return the reset token.

    Pass the returned token to
    :func:`reset_request_user_id` to restore the previous value.
    """
    return _current_user_id.set(user_id)


def reset_request_user_id(token: Token[str | None]) -> None:
    """Restore the caller id to the value captured in ``token`` by the matching :func:`set_request_user_id` call."""
    _current_user_id.reset(token)


def caller_may_read_secrets() -> bool:
    """Whether the current caller is authorized to read the platform's secrets — the ``action=secret`` admin fence.

    Defaults to ``False`` (fail-closed): no caller bound, an anonymous request, or
    code running where no identity is bound is never secret-capable. The host binds the
    authoritative value with each identity a run acts as, computed from the same admin
    discriminator the secret fence enforces.
    """
    return _current_secret_capability.get()


def set_request_secret_capability(capable: bool) -> Token[bool]:
    """Bind whether the current caller may read secrets and return the reset token.

    The host calls this with each identity a run binds; pass the returned token to
    :func:`reset_request_secret_capability` to restore the previous value.
    """
    return _current_secret_capability.set(capable)


def reset_request_secret_capability(token: Token[bool]) -> None:
    """Restore the secret-read capability to the value captured in ``token``.

    Pairs with the matching :func:`set_request_secret_capability` call.
    """
    _current_secret_capability.reset(token)


def acting_identity() -> str | None:
    """Return the opaque value of the identity the current run acts as, or ``None`` when none is bound.

    Two runs whose values are equal are decided alike by every ownership and secret check the host
    makes on who acts; a check it makes on another, such as the owner of a record the run uses, is no
    part of it. ``None`` is a run no identity is bound for, which may read nothing while access
    control is on. The host binds the value with every identity a run acts as, a request's or a
    background run's. Compare it only: its text is the host's own and holds nothing to read.
    """
    return _current_acting_identity.get()


def set_acting_identity(value: str | None) -> Token[str | None]:
    """Bind ``value`` as the acting identity's and return the reset token.

    The host calls this with each identity a run binds; pass the returned token to
    :func:`reset_acting_identity` to restore the previous value.
    """
    return _current_acting_identity.set(value)


def reset_acting_identity(token: Token[str | None]) -> None:
    """Restore the acting identity to the value captured in ``token`` by the matching :func:`set_acting_identity`."""
    _current_acting_identity.reset(token)


def acting_principal() -> str | None:
    """Return the id of the account the current run acts as, or ``None``.

    A key acts as its owner, an account as itself; with access control off every run acts as the
    deployment's own account. ``None`` where no identity is bound or the platform acts for itself. The
    host binds it with every identity a run acts as, a request's or a background run's: it is what a
    plugin reads as the member a run acts for.
    """
    return _current_acting_principal.get()


def set_acting_principal(value: str | None) -> Token[str | None]:
    """Bind ``value`` as the id of the account the run acts as and return the reset token.

    The host calls this with each identity a run binds; pass the returned token to
    :func:`reset_acting_principal` to restore the previous value.
    """
    return _current_acting_principal.set(value)


def reset_acting_principal(token: Token[str | None]) -> None:
    """Restore the acting principal to the value captured in ``token`` by the matching :func:`set_acting_principal`."""
    _current_acting_principal.reset(token)


def get_request_resource() -> str | None:
    """Return the public URL of the protected resource the current request addresses, or ``None``.

    Set while the host validates the request's credential, when the request targets an MCP
    endpoint of a deployment that advertises an authorization server; ``None`` for every
    other request and outside a request. An identity provider may bind a token's audience
    to it.
    """
    return _current_request_resource.get()


def set_request_resource(resource: str | None) -> Token[str | None]:
    """Bind ``resource`` as the current request's protected resource and return the reset token.

    Pass the returned token to :func:`reset_request_resource` to restore the previous value.
    """
    return _current_request_resource.set(resource)


def reset_request_resource(token: Token[str | None]) -> None:
    """Restore the request resource to the value captured in ``token`` by the matching :func:`set_request_resource`."""
    _current_request_resource.reset(token)
