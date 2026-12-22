"""A poll-only api conversation route: its write, a message posted on it and the message's outcome, a session's reply
on it, and the session it opened."""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations.routes import API_CONVERSATIONS_MESSAGES_DOOR_NAME

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_rows import record_opened_rows
from tai42_e2e.waiting import wait_for_async


def api_route_body(target_kind: str, target_name: str, runs_as: str | None) -> dict[str, Any]:
    """A poll-only api conversation route to ``target_name``, its turn run as the key ``runs_as``; ``None`` sends no
    ``runs_as``, as a deployment with access control off requires."""
    body: dict[str, Any] = {
        "door": API_CONVERSATIONS_MESSAGES_DOOR_NAME,
        "target_kind": target_kind,
        "target_name": target_name,
    }
    if runs_as is not None:
        body["runs_as"] = runs_as
    return body


async def api_route(
    api: ApiClient, name: str, target_kind: str, target_name: str, runs_as: str | None, **fields: Any
) -> Any:
    """Write the caller's poll-only api route ``name`` (:func:`api_route_body`), with the route's other ``fields``;
    the write's answer."""
    body = {**api_route_body(target_kind, target_name, runs_as), **fields}
    return await api.post(f"/api/conversations/{name}", json=body)


async def route_message(
    api: ApiClient, route: str, user: str, text: str, *, wait_seconds: float, **more: Any
) -> dict[str, Any]:
    """Post ``text`` from ``user`` on ``route``, its answer waited for up to ``wait_seconds`` within the call.

    With no wait the door defers the answer (``202``); with one the turn must answer within it (``200``)."""
    body = {"external_user_id": user, "text": text, "wait_seconds": wait_seconds, **more}
    expect = 202 if wait_seconds == 0 else 200
    return await api.post(f"/api/conversations/{route}/messages", json=body, expect=expect)


async def route_opened_row(api: ApiClient, route: str) -> dict[str, Any]:
    """The listed row of the one session of the caller's that ``route`` opened, once it is listed."""
    (row,) = await record_opened_rows(api, "route", route)
    return row


async def route_opened_session(api: ApiClient, route: str) -> str:
    """The id of the one session of the caller's that ``route`` opened, once it is listed."""
    return str((await route_opened_row(api, route))["id"])


async def route_outcome(api: ApiClient, route: str, message_id: str) -> dict[str, Any]:
    """The record of the message ``message_id`` on ``route``, once its turn has an outcome: a session took it, say."""

    async def outcome() -> dict[str, Any] | None:
        record = await api.get(f"/api/conversations/{route}/messages/{message_id}")
        return record if record["answer_status"] is not None else None

    return await wait_for_async(outcome, deadline=SESSION_DEADLINE, message=f"{message_id} never had an outcome")


async def route_reply(api: ApiClient, route: str, reply_id: str) -> dict[str, Any]:
    """The session's reply ``reply_id`` on ``route``, once its record is written."""

    async def written() -> dict[str, Any] | None:
        response = await api.request_raw("GET", f"/api/conversations/{route}/messages/{reply_id}")
        return response.json()["data"] if response.status_code == 200 else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"no reply {reply_id} on route {route}")


__all__ = [
    "api_route",
    "api_route_body",
    "route_message",
    "route_opened_row",
    "route_opened_session",
    "route_outcome",
    "route_reply",
]
