"""The api door message's media, end to end.

A caller uploads a file through ``POST /api/media`` (a pending upload of its own) and names it in a message's
``attachments`` by its served reference: the route's record of the message claims it at the write and owns it once
written, so it is served after. An id no claim takes refuses the write, the message's other uploads left pending;
a media an earlier message holds is carried by a later one. Any other url reaches a tool target's payload as it is
and refuses the write on an agent or a session target, in every mode, with the attachment's place and ``field``.

The tool target records the attachments its turn saw; no LLM is involved.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.session_driving import uploaded_media
from tai42_e2e.session_route_targets import SESSION_TARGET_KINDS, route_owner, routed_session_target, served_attachment

from ._bridge_support import BridgeHarness, get_served_media

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:storage",
    "probe-tools",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)

# An https callback URL with no server behind it: every case waits for its answer inline.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"
_NOT_OURS = "is no media of this platform: an agent or a session target takes only a media of this platform"


def _unknown_id() -> str:
    return secrets.token_urlsafe(32)


def _as_payload_carries(attachments: list[dict[str, str]]) -> list[dict[str, Any]]:
    """``attachments`` as a turn's payload carries them: each in the media item's whole shape."""
    return [MediaItem.model_validate(attachment).model_dump(mode="json") for attachment in attachments]


async def _recording_route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> tuple[str, str, ApiClient]:
    """A tool-target api route recording the attachments its turn saw; ``(route, probe key, caller client)``."""
    route = uniq("media-route").replace("_", "-")
    runs_as = uniq("media-exec")
    probe = uniq("media-probe")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_api_route(
        route_name=route,
        tool="e2e_record",
        runs_as=runs_as,
        callback_url=_UNREACHABLE_CALLBACK,
        start_expr=f'{{key: "{probe}", value: (.attachments | tostring)}}',
        reply_expr='"ok"',
    )
    caller = bridge.api(token=await bridge.mint_key(user_id=uniq("media-caller"), scopes=["e2e-all"]))
    return route, probe, caller


async def _send(api: ApiClient, route: str, attachments: list[dict[str, str]]) -> Any:
    return await api.request_raw(
        "POST",
        f"/api/conversations/{route}/messages",
        json={"external_user_id": "user-7", "text": "see", "wait_seconds": 20, "attachments": attachments},
    )


async def _served(bridge: BridgeHarness, media_id: str) -> int:
    return (await get_served_media(bridge.stack, f"{MEDIA_ROUTE_PREFIX}{media_id}")).status_code


async def test_an_upload_named_by_its_served_reference_is_bound_by_the_write_and_served_after(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route, probe, caller = await _recording_route(bridge, uniq)
    photo = await uploaded_media(caller, "photo.png", "image/png", TINY_PNG)
    assert await _served(bridge, photo) == 404

    sent = await _send(caller, route, [served_attachment("image", photo)])

    assert sent.status_code == 200, sent.text
    (seen,) = await wait_decoded_records(bridge.stack, probe)
    assert json.loads(seen["value"]) == _as_payload_carries([served_attachment("image", photo)])
    served = await get_served_media(bridge.stack, f"{MEDIA_ROUTE_PREFIX}{photo}")
    assert served.status_code == 200
    assert served.content == TINY_PNG


async def test_an_unknown_id_refuses_the_write_and_the_corrected_message_takes_its_uploads(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route, probe, caller = await _recording_route(bridge, uniq)
    first = await uploaded_media(caller, "a.png", "image/png", TINY_PNG)
    unknown = _unknown_id()

    refused = await _send(caller, route, [served_attachment("image", first), served_attachment("image", unknown)])

    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == f"media {unknown} is unknown, expired or not yours"
    assert (await bridge.api().get(f"/api/conversations/{route}/threads"))["items"] == []
    assert await _served(bridge, first) == 404
    second = await uploaded_media(caller, "c.png", "image/png", TINY_PNG)
    corrected = await _send(caller, route, [served_attachment("image", first), served_attachment("image", second)])
    assert corrected.status_code == 200, corrected.text
    assert len(await wait_decoded_records(bridge.stack, probe)) == 1
    assert [await _served(bridge, media_id) for media_id in (first, second)] == [200, 200]


async def test_a_media_an_earlier_message_holds_is_carried_by_a_later_one(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route, probe, caller = await _recording_route(bridge, uniq)
    photo = await uploaded_media(caller, "photo.png", "image/png", TINY_PNG)

    for _ in range(2):
        sent = await _send(caller, route, [served_attachment("image", photo)])
        assert sent.status_code == 200, sent.text

    assert len(await wait_decoded_records(bridge.stack, probe, count=2)) == 2
    assert await _served(bridge, photo) == 200


async def test_another_url_reaches_a_tool_target_s_payload_as_it_is(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route, probe, caller = await _recording_route(bridge, uniq)
    others = [
        {"kind": "image", "url": "https://cdn.example/p.png"},
        {"kind": "image", "url": "data:image/png;base64,iVBORw0KGgo="},
        {"kind": "image", "url": f"https://other.example{MEDIA_ROUTE_PREFIX}{_unknown_id()}"},
    ]

    sent = await _send(caller, route, others)

    assert sent.status_code == 200, sent.text
    (seen,) = await wait_decoded_records(bridge.stack, probe)
    assert json.loads(seen["value"]) == _as_payload_carries(others)


@pytest.mark.needs("setting:agent-kind:e2e-fake-kind")
@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
@pytest.mark.parametrize("initial_mode", ["agent", "manual"])
@pytest.mark.parametrize(
    "other",
    [
        {"kind": "image", "url": "https://cdn.example/p.png"},
        {"kind": "image", "url": "data:image/png;base64,iVBORw0KGgo="},
        {"kind": "link", "url": "https://docs.example/p"},
    ],
)
async def test_another_url_refuses_the_write_on_an_agent_or_a_session_target(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str, initial_mode: str, other: dict[str, str]
) -> None:
    runs_as, api = route_owner(bridge.stack, uniq)
    route, _target = await routed_session_target(
        api, uniq, runs_as, target_kind, kind_settings={}, initial_mode=initial_mode
    )
    photo = await uploaded_media(api, "photo.png", "image/png", TINY_PNG)

    refused = await _send(api, route, [served_attachment("image", photo), other])

    assert refused.status_code == 400, refused.text
    body = refused.json()
    assert body["error"].startswith(f"attachment 1 {_NOT_OURS}"), body
    assert body["field"] == "attachments"
    assert (await bridge.api().get(f"/api/conversations/{route}/threads"))["items"] == []
    assert await _served(bridge, photo) == 404
