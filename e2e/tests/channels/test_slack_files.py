"""The files of a Slack message: each fetched where Slack holds it and bridged as a turn of its own.

* a file of the workspace is fetched with the token of its own bot, which the turn's reply goes out with too, one
  kept on another service without it, and one Slack sends without its details is looked up first;
* a file in a pending question's thread never answers it: the words beside it do;
* a file that can never be received, and a shared message, are told once, and what comes with them still
  arrives; a fault that may pass leaves the event to Slack's redelivery, which brings each file once;
* a workspace's own limit on a picture's size stands over the installation's.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_TEAM, TINY_PNG, FakeSlack, MediaBlob
from tai42_e2e.connections import connected_account
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import SLACK_DEFAULT_RECIPIENT, channel_account_fields
from tai42_e2e.media_references import MEDIA_REFERENCE
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.recording_proxy import TargetServer
from tai42_e2e.route_reply_texts import UNSUPPORTED_TEXT
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._slack_support import SLACK_NEEDS, asked, signing_secret
from ._vendor_accounts import assert_own_image_limit_counts

pytestmark = [
    pytest.mark.leg("mock", "slack"),
    pytest.mark.needs(
        *SLACK_NEEDS,
        "kind:identity",
        "kind:storage",
        "probe-tools",
        "store:redis",
        "setting:conversations:redis",
        "setting:seeded-access-control",
    ),
    pytest.mark.usefixtures("media_bridge_default_accounts"),
]

_COULD_NOT_RECEIVE = "That attachment could not be received."
_SHARED = [{"is_share": True, "text": "the shared message", "channel_id": "C0SHARED"}]

# What one turn carries: its words, the file's kind and name, and where the platform serves the file.
_TURN = (
    '{{key: "{probe}", value: ({{words: .message, kind: (.params.media_kind // ""), '
    'name: (.params.media_filename // ""), served: (.attachments[0].url // "")}} | tostring)}}'
)


@dataclass(frozen=True)
class _Door:
    """The Slack door of a workspace whose messages each become one turn, recorded and answered."""

    stack: TaiStack
    slack: FakeSlack
    probe: str
    reply: str

    async def share(self, channel: str, files: list[dict[str, Any]], event_id: str, **event: Any) -> httpx.Response:
        """Deliver one message with ``files`` as Slack does."""
        inbound = self.slack.build_inbound_files(
            signing_secret=signing_secret(self.stack), channel=channel, files=files, event_id=event_id, **event
        )
        return await post_inbound(self.stack, SLACK_INBOUND_PATH, inbound)

    async def turns(self, count: int) -> list[tuple[str, str, str, bool]]:
        """The ``count`` turns so far, each its words, its file's kind and name, and whether the file is served."""

        async def answered() -> bool:
            return len(self.slack.sends_matching(self.reply)) >= count

        await wait_for_async(answered, deadline=30.0, message=f"fewer than {count} turns were answered")
        records = decoded_records(self.stack, self.probe)
        assert len(records) == count, records
        seen = [json.loads(record["value"]) for record in records]
        return [
            (
                turn["words"],
                turn["kind"],
                turn["name"],
                MEDIA_REFERENCE.fullmatch(turn["served"]) is not None,
            )
            for turn in seen
        ]

    def picture(self, name: str, *, fail_times: int = 0, team: str = SLACK_TEAM) -> dict[str, Any]:
        """A picture the workspace ``team`` holds, its download failing ``fail_times`` first; its Slack file object."""
        ref = f"{uuid.uuid4().hex}/{name}"
        self.slack.media_teams[ref] = team
        self.slack.media[ref] = MediaBlob(body=TINY_PNG, content_type="image/png", fail_times=fail_times)
        return {
            "id": f"F{uuid.uuid4().hex[:10].upper()}",
            "name": name,
            "mimetype": "image/png",
            "size": len(TINY_PNG),
            # The page of the file, which serves no bytes; the download address stands beside it.
            "url_private": self.slack.download_url(f"page/{ref}"),
            "url_private_download": self.slack.download_url(ref),
        }

    def told(self, channel: str) -> list[str]:
        """The texts posted into ``channel``, the turns' answers left out."""
        return [
            post["text"] for post in self.slack.posts if post["channel"] == channel and self.reply not in post["text"]
        ]


@pytest.fixture
async def door(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> AsyncIterator[_Door]:
    stack, _root = media_bridge_stack
    async with _routed(stack, fake_slack, uniq) as routed:
        yield routed


@asynccontextmanager
async def _routed(
    stack: TaiStack, slack: FakeSlack, uniq: Callable[[str], str], *, team: str = SLACK_TEAM, answer: str = ""
) -> AsyncIterator[_Door]:
    """The door of the connected workspace ``team``, each turn answered with the door's reply and then ``answer``."""
    api = stack.api(port=stack.port_a)
    runs_as, _token = await mint_admin_key(api, uniq)
    routed = _Door(stack, slack, probe=uniq("slack-files"), reply=uniq("slack-files-reply"))
    async with recording_route(
        api,
        uniq("slack-files-route").replace("_", "-"),
        channel="slack",
        connection_id=await connected_account(api, "slack", team),
        target_kind="tool",
        target_name="e2e_record",
        runs_as=runs_as,
        start_expr={"content": _TURN.format(probe=routed.probe)},
        reply_expr={"content": json.dumps(routed.reply + answer)},
    ):
        yield routed


@asynccontextmanager
async def _second_workspace(api: ApiClient, slack: FakeSlack) -> AsyncIterator[tuple[str, str, str]]:
    """A workspace beside the default one, connected while the block runs: its id, its bot token and its connection."""
    mark = uuid.uuid4().hex[:10].upper()
    team = f"T0{mark}"
    token = channel_account_fields("slack", team)["bot_token"]
    slack.workspaces[token] = {"team_id": team, "team": f"Acme {mark}", "user_id": f"U0{mark}"}
    connection_id = await connected_account(api, "slack", team)
    try:
        yield team, token, connection_id
    finally:
        await api.delete(f"/api/connections/{connection_id}")


def _conversation() -> str:
    # A conversation of its own per test: an address holds few turns an hour.
    return f"C0{uuid.uuid4().hex[:10].upper()}"


def _event() -> str:
    return f"Ev{uuid.uuid4().hex}"


async def test_each_file_is_a_turn_and_only_the_workspaces_own_sees_the_token(
    door: _Door, target_server: TargetServer
) -> None:
    channel = _conversation()
    before = len(target_server.records)
    elsewhere = {
        "id": "F0ELSEWHERE",
        "name": "elsewhere.png",
        "mimetype": "image/png",
        "is_external": True,
        "url_private": f"{target_server.url}/picture.png",
    }
    shared = await door.share(channel, [door.picture("own.png"), elsewhere], _event(), text="two pictures")
    assert (shared.status_code, shared.json()) == (200, {"status": "accepted"})

    assert await door.turns(2) == [
        ("two pictures", "image", "own.png", True),
        ("[image]", "image", "elsewhere.png", True),
    ]
    (fetched,) = target_server.records[before:]
    assert "authorization" not in {name.lower() for name in fetched.headers}
    assert door.told(channel) == []


async def test_a_second_workspaces_file_and_reply_go_by_its_own_token(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    async with (
        _second_workspace(stack.api(port=stack.port_a), fake_slack) as (team, token, _connection_id),
        _routed(stack, fake_slack, uniq, team=team, answer=" R&D: https://example.com/b") as door,
    ):
        channel = _conversation()
        # A person of another workspace writes in a channel the two share.
        shared = await door.share(
            channel,
            [door.picture("own.png", team=team)],
            _event(),
            text="R&amp;D: <https://example.com/a|the page>",
            team_id=team,
            occurred_in=SLACK_TEAM,
        )
        assert (shared.status_code, shared.json()) == (200, {"status": "accepted"})
        assert await door.turns(1) == [("R&D: the page (https://example.com/a)", "image", "own.png", True)]
        (reply,) = fake_slack.sends_matching(door.reply)
        assert (reply["channel"], reply["token"]) == (channel, token)
        drawn = f"{door.reply} R&amp;D: <https://example.com/b>"
        assert [block["text"]["text"] for block in reply["blocks"]] == [drawn]


@pytest.mark.needs("setting:MEDIA_INGEST_MAX_IMAGE_BYTES=8192")
async def test_a_workspaces_own_limit_refuses_a_picture_the_installations_takes(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    channel = _conversation()

    async with (
        _second_workspace(api, fake_slack) as (team, _token, connection_id),
        _routed(stack, fake_slack, uniq, team=team) as door,
    ):

        async def post_picture() -> None:
            shared = await door.share(channel, [door.picture("own.png", team=team)], _event(), team_id=team)
            assert shared.status_code == 200, shared.text

        def said() -> list[str]:
            return [post["text"] for post in fake_slack.posts if post["channel"] == channel]

        await assert_own_image_limit_counts(api, connection_id, post_picture, said, answer=door.reply)


async def test_a_file_without_its_details_is_looked_up_and_one_slack_withholds_is_told(door: _Door) -> None:
    channel = _conversation()
    details = door.picture("later.png")
    door.slack.files[details["id"]] = details
    withheld = f"F{uuid.uuid4().hex[:10].upper()}"
    files = [{"id": file_id, "file_access": "check_file_info"} for file_id in (withheld, details["id"])]
    event_id = _event()
    for _delivery in range(2):
        assert (await door.share(channel, files, event_id, text="have a look")).status_code == 200

    # The words ride the file that arrived; the notice stands once.
    assert await door.turns(1) == [("have a look", "image", "later.png", True)]
    assert door.told(channel) == [_COULD_NOT_RECEIVE]
    token = channel_account_fields("slack")["bot_token"]
    assert [call.payload for call in door.slack.calls.named("files.info", token)] == [
        {"file": withheld},
        {"file": details["id"]},
    ]


async def test_in_a_questions_thread_the_words_answer_and_the_file_does_not(
    door: _Door, media_bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, root_token = media_bridge_stack
    question, answer = uniq("slack_file_q"), uniq("slack_file_a")
    async with asked(stack, door.slack, question, auth=root_token) as (task, post):
        ts = post["ts"]
        bare = await door.share(SLACK_DEFAULT_RECIPIENT, [door.picture("first.png")], _event(), thread_ts=ts)
        assert bare.json() == {"status": "accepted"}
        assert await door.turns(1) == [("[image]", "image", "first.png", True)]
        assert await is_pending(stack, stack.port_b, root_token, question)

        # The file goes first: a fault there leaves the question to Slack's redelivery, words and all.
        files, event_id = [door.picture("second.png", fail_times=1)], _event()
        spoken = {"thread_ts": ts, "text": f"{answer} R&amp;D", "attachments": _SHARED}
        failed = await door.share(SLACK_DEFAULT_RECIPIENT, files, event_id, **spoken)
        assert failed.status_code == 500, failed.text
        assert await is_pending(stack, stack.port_b, root_token, question)

        again = await door.share(SLACK_DEFAULT_RECIPIENT, files, event_id, **spoken)
        assert again.json() == {"status": "forwarded"}
        assert await asyncio.wait_for(task, timeout=15.0) == f"{answer} R&D"
        assert (await door.turns(2))[1] == ("[image]", "image", "second.png", True)
        assert door.told(SLACK_DEFAULT_RECIPIENT)[1:] == [UNSUPPORTED_TEXT]


async def test_a_passing_fault_leaves_the_message_to_slacks_redelivery(door: _Door) -> None:
    channel, event_id = _conversation(), _event()
    files = [door.picture("whole.png"), door.picture("late.png", fail_times=1)]
    failed = await door.share(channel, files, event_id, text="two pictures")
    assert failed.status_code == 500, failed.text

    again = await door.share(channel, files, event_id, text="two pictures")
    assert (again.status_code, again.json()) == (200, {"status": "accepted"})
    assert await door.turns(2) == [
        ("two pictures", "image", "whole.png", True),
        ("[image]", "image", "late.png", True),
    ]
    assert door.told(channel) == []


async def test_a_shared_message_is_told_and_the_words_beside_it_arrive(door: _Door) -> None:
    channel = _conversation()
    inbound = door.slack.build_inbound(
        signing_secret=signing_secret(door.stack),
        channel=channel,
        thread_ts="1700000000.000100",
        text="see R&amp;D on <https://example.com/a|the page>",
        event_id=_event(),
        attachments=_SHARED,
    )
    shared = await post_inbound(door.stack, SLACK_INBOUND_PATH, inbound)
    assert (shared.status_code, shared.json()) == (200, {"status": "accepted"})
    assert await door.turns(1) == [("see R&D on the page (https://example.com/a)", "", "", False)]
    assert door.told(channel) == [UNSUPPORTED_TEXT]


async def test_a_shared_message_is_told_and_the_file_beside_it_arrives(door: _Door) -> None:
    channel = _conversation()
    shared = await door.share(channel, [door.picture("beside.png")], _event(), text="and this", attachments=_SHARED)
    assert (shared.status_code, shared.json()) == (200, {"status": "accepted"})
    assert await door.turns(1) == [("and this", "image", "beside.png", True)]
    assert door.told(channel) == [UNSUPPORTED_TEXT]
