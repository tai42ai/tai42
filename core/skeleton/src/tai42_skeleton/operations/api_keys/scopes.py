"""Scope catalog + CRUD doors: list scopes, add/remove a scope url, delete a scope."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import KEEP_PATTERN, KeepPattern, RouteChange
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.response_models.api_keys import (
    RouteWriteAck,
    ScopeDeleteResult,
    ScopeUrlAck,
    ScopeUrlMap,
)

from .models import _DISABLED_CODE, _DISABLED_MESSAGE, ScopeUrlAdd, ScopeUrlRemove
from .ownership import _record_policy_version


def route_write_refusal(exc: ValueError) -> BadRequestError:
    """The 400 of a route write the writer refused, naming the ``field`` where it is the pattern that is refused."""
    if isinstance(exc, management.RoutePatternError):
        return BadRequestError(str(exc), extra={"field": "pattern"})
    return BadRequestError(str(exc))


def route_pattern_arg(pattern: str | None, keep_pattern: bool) -> str | KeepPattern | None:
    """The pattern a route write hands the writer: the one given, or ``KEEP_PATTERN`` where it keeps the url's."""
    if not keep_pattern:
        return pattern
    if pattern is not None:
        raise BadRequestError("pattern and keep_pattern cannot both be given")
    return KEEP_PATTERN


async def _record_rewritten(rewritten: Mapping[str, dict[str, Any]]) -> None:
    """Record each policy a committed strip rewrote as a new version of its history.

    This keeps the history's ``is_current`` honest against enforcement: a rollback target that
    still listed the stripped scope would silently re-grant it.
    """
    for user_id, body in rewritten.items():
        await _record_policy_version(user_id, body)


async def recorded_route_change(change: RouteChange) -> dict[str, Any]:
    """Record the policies a one-url route write rewrote and return what its answer says of the keys."""
    await _record_rewritten(change.rewritten)
    return {"emptied_scope": next(iter(change.emptied_scopes), None), "rewritten_keys": len(change.rewritten)}


@operation(summary="List all scopes", tags=["access-control"], response_model=ScopeUrlMap)
async def list_scopes() -> dict[str, str]:
    """Every non-public route mapping as ``{url: scope_id}``."""
    # OFF: access control disabled → the honest empty mapping, no store touched.
    if not access_control_settings().enable:
        return {}
    return await management.get_all_existing_scopes()


@operation(
    summary="Add a URL to a scope",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, NotSupportedError],
    request_model=ScopeUrlAdd,
    response_model=ScopeUrlAck,
)
async def add_scope_url(scope_id: str, url: str, pattern: str | None, keep_pattern: bool = False) -> dict[str, Any]:
    """Map ``url`` to ``scope_id`` (optionally with a dynamic match ``pattern``).

    A url mapped again leaves its old scope and keeps no pattern it had unless the request gives one or
    says ``keep_pattern``; a scope left with no url is removed from every key that holds it.
    """
    # OFF: access control disabled → refuse the write with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    marker = access_control_settings().public_resource_id
    if scope_id == marker:
        # The public marker is a column value, not a scope. Routing it through the
        # generic scope setter would write a public pin behind the scope machinery's
        # back; the dedicated public-routes door is the only public-pin writer.
        raise BadRequestError(f"{marker!r} is the public marker, not a scope; use POST /api/auth/public-routes")
    try:
        change = await management.add_url_to_scope(scope_id, url, route_pattern_arg(pattern, keep_pattern))
    except ValueError as exc:
        raise route_write_refusal(exc) from exc
    return {"scope_id": scope_id, "url": url, **await recorded_route_change(change)}


@operation(
    summary="Remove a URL from all scopes",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=ScopeUrlRemove,
    response_model=RouteWriteAck,
)
async def remove_scope_url(url: str) -> dict[str, Any]:
    """Unmap ``url`` from every scope that references it.

    A scope left with no url is removed from every key that holds it. A url that was never mapped is
    a loud 404 (a typo, not a silent success).
    """
    # OFF: access control disabled → refuse the write with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    try:
        change = await management.remove_url_from_scope(url)
    except ValueError as exc:
        # A malformed url names no route row; the writer refuses it rather than guessing a form.
        raise BadRequestError(str(exc)) from exc
    if change is None:
        raise NotFoundError(f"url not mapped: {url!r}")
    return {"url": url, **await recorded_route_change(change)}


@operation(
    summary="Delete a scope",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=ScopeDeleteResult,
)
async def delete_scope(scope_id: str) -> dict[str, Any]:
    """Delete a scope, cascading it out of every referencing key.

    A scope that no url maps to and no key holds is a loud 404.
    """
    # OFF: access control disabled → refuse the delete with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    try:
        deleted, rewritten = await management.remove_scope(scope_id)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    if deleted == 0:
        raise NotFoundError(f"scope not found: {scope_id!r}")
    await _record_rewritten(rewritten)
    return {"scope_id": scope_id, "rewritten_keys": len(rewritten)}
