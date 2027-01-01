"""What the suites of a route that converts share: a route that records what its tool target is handed, a route
into a session, and a message with files."""

from __future__ import annotations

import json
import statistics
from collections.abc import Callable
from typing import Any

from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_e2e.api_routes import api_route, route_message
from tai42_e2e.content_samples import NOTES_PDF
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_route_targets import served_attachment
from tai42_e2e.session_setup import opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.timing import timed

from ..media_formats._media_formats_support import PDF, PNG  # noqa: TID252 the media formats' own names

#: One of a place's conversions: its from-format and its to-format.
Line = dict[str, str]

PDF_TO_PNG: Line = {"from_format": PDF, "to_format": PNG}

#: The turns a time is the median of, and a rate that admits them all.
TIMED_TURNS = 10
TIMED_ROUTE: dict[str, Any] = {"turns_per_hour_override": 1000}


def slug(uniq: Callable[[str], str], tag: str) -> str:
    """A name a route or a web page's identity may have."""
    return uniq(tag).replace("_", "-")


def served_link(stack: TaiStack, media_id: str) -> str:
    """The full address the deployment serves ``media_id`` at, which a converting tool is given."""
    return f"{stack.origin(stack.port_b)}{MEDIA_ROUTE_PREFIX}{media_id}"


async def recording_tool_route(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    *,
    value: str = "(.attachments | tostring)",
    **fields: Any,
) -> tuple[str, str]:
    """An api route run as the key ``runs_as`` to the recording tool, which is handed ``value`` of the payload;
    ``(route, probe)``."""
    route, probe = slug(uniq, "convert-route"), uniq("convert-probe")
    await api_route(
        api,
        route,
        "tool",
        "e2e_record",
        runs_as,
        start_expr={"content": f'{{key: "{probe}", value: {value}}}'},
        reply_expr={"content": '"ok"'},
        **fields,
    )
    return route, probe


async def session_target_of(
    api: ApiClient, uniq: Callable[[str], str], target_kind: str, template_lines: list[Line]
) -> str:
    """A ``target_kind`` target whose template converts by ``template_lines``; its name."""
    agent = await template(api, uniq, conversions=template_lines)
    return agent if target_kind == "agent" else await opened(api, agent)


async def session_route(
    api: ApiClient,
    uniq: Callable[[str], str],
    key: SeededKey,
    target_kind: str,
    *,
    template_lines: list[Line],
    **fields: Any,
) -> tuple[str, str]:
    """An api route of ``key`` to a :func:`session_target_of`; ``(route, target name)``."""
    target = await session_target_of(api, uniq, target_kind, template_lines)
    route = slug(uniq, "convert-route")
    await api_route(api, route, target_kind, target, key.key_id, **fields)
    return route, target


async def uploaded_pdf(api: ApiClient, data: bytes, name: str = "report.pdf") -> str:
    """The media id of the PDF ``data`` uploaded as ``name``."""
    return await uploaded_media(api, name, PDF, data)


async def send_files(api: ApiClient, route: str, *media_ids: str, wait_seconds: float = 20) -> dict[str, Any]:
    """The message ``look`` with the documents ``media_ids``, sent on ``route``; what the door answered."""
    attachments = [served_attachment("document", media_id) for media_id in media_ids]
    return await route_message(api, route, "user-7", "look", wait_seconds=wait_seconds, attachments=attachments)


async def median_turn_ms(api: ApiClient, route: str) -> float:
    """The median milliseconds of ``TIMED_TURNS`` answered turns on the recording ``route``, each with a PDF of its own
    uploaded before it."""
    times: list[float] = []
    for _ in range(TIMED_TURNS):
        media_id = await uploaded_pdf(api, NOTES_PDF)
        answered, milliseconds = await timed(send_files(api, route, media_id))
        assert answered["answer"]["answer"] == "ok"
        times.append(milliseconds)
    return round(statistics.median(times), 1)


async def handed_files(stack: TaiStack, probe: str, *, turn: int = 1) -> list[dict[str, Any]]:
    """The attachments the recording tool was handed in the route's ``turn``-th turn."""
    records = await wait_decoded_records(stack, probe, count=turn)
    return json.loads(records[turn - 1]["value"])


__all__ = [
    "PDF_TO_PNG",
    "TIMED_ROUTE",
    "TIMED_TURNS",
    "Line",
    "handed_files",
    "median_turn_ms",
    "recording_tool_route",
    "send_files",
    "served_link",
    "session_route",
    "session_target_of",
    "slug",
    "uploaded_pdf",
]
