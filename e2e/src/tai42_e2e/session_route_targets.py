"""What the e2e sets drive a route's session target with: the owner whose key the route runs as, the target — an agent
whose route opens a session per address, or a session opened first — with its target config's state binding, a
poll-only api route to it, the session the route's turns run in, an address's thread on a poll-only api route, the
operator's sends on it, and a served file as a message's attachment."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import api_route, opened, person_key, route_opened_session, template
from tai42_e2e.stack import TaiStack

#: The target kinds a route delivers to a session through: every session-target case holds on both.
SESSION_TARGET_KINDS = ("agent", "session")


def route_owner(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, ApiClient]:
    """An editor's key and its client: the route, its target config and its state are the key's, its turns run as it."""
    key = person_key(stack, uniq)
    return key.key_id, key.api(stack.base_url())


async def session_target(
    api: ApiClient,
    uniq: Callable[[str], str],
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any] | None = None,
) -> str:
    """A ``target_kind`` target of a fake-kind template scripted by ``kind_settings``, its target config carrying
    ``binding``; its name. A session target is opened first, an agent target opens a session per address at its first
    message."""
    agent = await template(api, uniq, kind_settings=kind_settings)
    target = agent if target_kind == "agent" else await opened(api, agent)
    if binding is not None:
        await api.put(
            f"/api/conversation-configs/{target_kind}/{target}",
            json={"multichannel": False, "greeting_template": None, "state_binding": binding},
        )
    return target


async def routed_session_target(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any] | None = None,
    **fields: Any,
) -> tuple[str, str]:
    """A poll-only api route run as ``runs_as`` to a :func:`session_target`, carrying the route's other ``fields``;
    ``(route, target name)``."""
    target = await session_target(api, uniq, target_kind, kind_settings=kind_settings, binding=binding)
    route = uniq("session-route").replace("_", "-")
    await api_route(api, route, target_kind, target, runs_as, **fields)
    return route, target


async def route_session(api: ApiClient, route: str, target_kind: str, target: str) -> str:
    """The session the route's turns run in: the target itself, or the one the agent target's route opened."""
    return target if target_kind == "session" else await route_opened_session(api, route)


def api_thread_id(route: str, runs_as: str, user: str) -> str:
    """The api door's thread of ``user`` on ``route`` run as ``runs_as``."""
    return f"bridge:{route}:{quote(runs_as, safe='')}/{user}"


async def operator_sends(api: ApiClient, route: str, thread_id: str, *texts: str) -> None:
    """Send each of ``texts`` on the thread as the operator: a line its target neither said nor was handed."""
    for text in texts:
        await api.post(f"/api/conversations/{route}/thread/messages", json={"thread_id": thread_id, "text": text})


def served_attachment(kind: str, media_id: str) -> dict[str, str]:
    """A message's attachment of ``kind`` referencing the file the platform serves as ``media_id``."""
    return {"kind": kind, "url": f"{MEDIA_ROUTE_PREFIX}{media_id}"}


__all__ = [
    "SESSION_TARGET_KINDS",
    "api_thread_id",
    "operator_sends",
    "route_owner",
    "route_session",
    "routed_session_target",
    "served_attachment",
    "session_target",
]
