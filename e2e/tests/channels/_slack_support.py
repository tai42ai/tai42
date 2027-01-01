"""A question asked on Slack, and a person's side of a Slack form: the message's open button, and the modal it opens.

:class:`SlackModal` is the modal as Slack shows it. A paint keeps an entry whose block and action ids stand and
draws any other block at its initial value, and every act carries the screen as it stands.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from typing import Any

import httpx
import redis as redis_lib
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import SLACK_INTERACTIVE_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_PARTICIPANT_USER, SLACK_TEAM, FakeSlack, VendorAnswer
from tai42_e2e.connections import connected_account
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import channel_account_fields
from tai42_e2e.pending_asks import find_pending
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.form_reaction_script import reaction_answers_key

from ._support import await_true

SLACK_NEEDS = (
    "kind:channels:slack",
    "topology:replicas",
    "helper:channel-fake:slack",
    "setting:CHANNEL_SLACK_SIGNING_SECRET",
    "setting:TAI_PUBLIC_BASE_URL",
)

_OPEN_ACTION = "tai42_form_open"
_BACK_ACTION = "tai42_form_back"

# The ``ts`` of a message put in a conversation of its own, which no other message shares.
_LANDED_TS = "1700000000.000700"

# Each element's entry in ``view.state.values``: its key, and the element's own key for its initial value.
_ENTRY_KEYS = {
    "plain_text_input": ("value", "initial_value"),
    "number_input": ("value", "initial_value"),
    "email_text_input": ("value", "initial_value"),
    "url_text_input": ("value", "initial_value"),
    "datepicker": ("selected_date", "initial_date"),
    "timepicker": ("selected_time", "initial_time"),
    "datetimepicker": ("selected_date_time", "initial_date_time"),
    "static_select": ("selected_option", "initial_option"),
    "radio_buttons": ("selected_option", "initial_option"),
    "multi_static_select": ("selected_options", "initial_options"),
    "checkboxes": ("selected_options", "initial_options"),
}


def signing_secret(stack: TaiStack) -> str:
    """The secret Slack signs every request to ``stack`` with."""
    return stack.config.env["CHANNEL_SLACK_SIGNING_SECRET"]


@contextmanager
def landing_in(slack: FakeSlack, conversation: str) -> Iterator[None]:
    """While the block runs, Slack posts every message into ``conversation``, whatever address it was sent to: a
    message sent to a person lands in a direct conversation only the answer names. Read one with :func:`landed`."""
    call = ("chat.postMessage", channel_account_fields("slack")["bot_token"])
    body = {"ok": True, "channel": conversation, "ts": _LANDED_TS}
    slack.calls.answers[call] = VendorAnswer(body)
    try:
        yield
    finally:
        del slack.calls.answers[call]


async def landed(slack: FakeSlack, question: str, conversation: str) -> dict[str, Any]:
    """The post carrying ``question`` that landed in ``conversation``."""

    async def sent() -> list[dict[str, Any]]:
        made = [call.payload for call in slack.calls.named("chat.postMessage")]
        return [payload for payload in made if question in payload["text"]]

    (payload,) = await wait_for_async(sent, deadline=12.0, message=f"no post carried {question!r}")
    return {**payload, "channel": conversation, "ts": _LANDED_TS}


@asynccontextmanager
async def asked(
    stack: TaiStack,
    slack: FakeSlack,
    question: str,
    *,
    auth: str | None = None,
    lands_in: str | None = None,
    call: Callable[..., Coroutine[Any, Any, object]] = ask_over,
    **arguments: Any,
) -> AsyncIterator[tuple[asyncio.Task[object], dict[str, Any]]]:
    """``question`` asked on slack under the key ``auth`` while the block runs: the task that resolves as ``call`` does,
    with its answer, and its post, which Slack puts in the conversation ``lands_in`` where one is given."""
    ask = {"question": question, "channel": "slack", **arguments}
    with nullcontext() if lands_in is None else landing_in(slack, lands_in):
        task = asyncio.create_task(call(stack.mcp(port=stack.port_a, auth=auth), ask))
        try:
            post = await (wait_one_send(slack, question) if lands_in is None else landed(slack, question, lands_in))
            await find_pending(stack, stack.port_b, auth, question)
            yield task, post
        finally:
            await cancel_and_wait(task)


@asynccontextmanager
async def worded_slack_route(
    stack: TaiStack, uniq: Callable[[str], str], reply_texts: dict[str, dict[str, str]]
) -> AsyncIterator[None]:
    """An English route on the workspace carrying ``reply_texts``, while the block runs."""
    api = stack.api(port=stack.port_a)
    runs_as, _token = await mint_admin_key(api, uniq)
    async with recording_route(
        api,
        uniq("slack-worded-route").replace("_", "-"),
        channel="slack",
        connection_id=await connected_account(api, "slack", SLACK_TEAM),
        target_kind="tool",
        target_name="e2e_record",
        runs_as=runs_as,
        start_expr={"content": '{key: "slack-worded-unused", value: .message}'},
        reply_texts=reply_texts,
        locale="en",
    ):
        yield


def open_button(post: dict[str, Any]) -> dict[str, Any]:
    """The open button of a posted form message."""
    buttons = [element for block in post["blocks"] or [] for element in block.get("elements", [])]
    (button,) = [element for element in buttons if element.get("action_id") == _OPEN_ACTION]
    return button


def asked_id(post: dict[str, Any]) -> str:
    """The interaction id of a posted form message."""
    return open_button(post)["value"]


def answer_reactions(stack: TaiStack, interaction_id: str, *answers: dict[str, Any] | None) -> None:
    """Leave ``answers`` for the scripted reaction of the form ``interaction_id``, one for each of its calls, one held
    now first: the form update to answer, or ``None`` for a call that raises."""
    with redis_lib.Redis.from_url(stack.resources.probe_redis_url) as store:
        store.rpush(reaction_answers_key(interaction_id), *(json.dumps(answer) for answer in answers))


async def interact(stack: TaiStack, slack: FakeSlack, payload: dict[str, Any]) -> httpx.Response:
    """Send one interactivity ``payload`` as Slack does; the door's response, a 200."""
    signed = slack.build_interactive(signing_secret=signing_secret(stack), payload=payload)
    response = await post_inbound(stack, SLACK_INTERACTIVE_PATH, signed)
    assert response.status_code == 200, response.text
    return response


async def tap(
    stack: TaiStack, slack: FakeSlack, post: dict[str, Any], button: dict[str, Any], *, user: str
) -> dict[str, Any]:
    """Tap ``button`` of the posted message ``post`` as ``user``; the door's answer."""
    response = await interact(
        stack,
        slack,
        {
            "type": "block_actions",
            "trigger_id": f"trigger-{post['ts']}-{user}",
            "user": {"id": user},
            "container": {"type": "message", "channel_id": post["channel"], "message_ts": post["ts"]},
            "actions": [{"action_id": button["action_id"], "value": button["value"], "action_ts": post["ts"]}],
        },
    )
    return response.json()


class SlackModal:
    """One person's open form."""

    def __init__(self, stack: TaiStack, slack: FakeSlack, view: dict[str, Any], user: str) -> None:
        self.stack = stack
        self.slack = slack
        self.user = user
        self.view_id: str = view["id"]
        self.view: dict[str, Any] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.closed = False
        self._paints = 0
        self._show(view)

    @classmethod
    async def open(
        cls, stack: TaiStack, slack: FakeSlack, post: dict[str, Any], *, user: str = SLACK_PARTICIPANT_USER
    ) -> SlackModal:
        """Open the form of the message ``post`` as ``user``."""
        before = len(slack.views)
        assert await tap(stack, slack, post, open_button(post), user=user) == {"status": "opened"}
        (view,) = slack.views[before:]
        return cls(stack, slack, view, user)

    def _show(self, view: dict[str, Any]) -> None:
        drawn = {block["block_id"]: block["element"] for block in view["blocks"] if block["type"] == "input"}
        self.entries = {
            block_id: self.entries.get(block_id) or _initial(element) for block_id, element in drawn.items()
        }
        self.view = view

    def _carried(self) -> dict[str, Any]:
        actions = {
            block["block_id"]: block["element"]["action_id"]
            for block in self.view["blocks"]
            if block["type"] == "input"
        }
        values = {block_id: {actions[block_id]: entry} for block_id, entry in self.entries.items()}
        return {**self.view, "id": self.view_id, "state": {"values": values}}

    async def _act(self, action: dict[str, Any]) -> None:
        payload = {"type": "block_actions", "user": {"id": self.user}, "view": self._carried(), "actions": [action]}
        assert (await interact(self.stack, self.slack, payload)).json() == {"status": "accepted"}

    # What the person does.

    def enter(self, name: str, value: Any) -> None:
        """Type or pick ``value`` in the field ``name``; a pick is one its list on screen offers."""
        element = self.element(name)
        key, _ = _ENTRY_KEYS[element["type"]]
        if key.startswith("selected_option"):
            offered = {option["value"]: option for option in element["options"]}
            value = [offered[pick] for pick in value] if key == "selected_options" else offered[value]
        self.entries[self.block(name)["block_id"]] = {"type": element["type"], key: value}

    async def change(self, name: str, value: Any) -> None:
        """Enter ``value`` in the field ``name``, which tells of its changes; the door only acknowledges it."""
        self.enter(name, value)
        block = self.block(name)
        assert block["dispatch_action"] is True, block
        await self._act({"action_id": block["element"]["action_id"], "block_id": block["block_id"]})

    async def back(self) -> None:
        """Press the review page's Back button; the door only acknowledges it."""
        assert _BACK_ACTION in json.dumps(self.view["blocks"])
        await self._act({"action_id": _BACK_ACTION, "block_id": "back"})

    async def submit(self) -> None:
        """Press Submit, and see what the door answers it with: the next screen, or the closed form."""
        assert "submit" in self.view, self.view
        payload = {"type": "view_submission", "user": {"id": self.user}, "view": self._carried()}
        response = await interact(self.stack, self.slack, payload)
        if response.content == b"":
            self.closed = True
            return
        answer = response.json()
        assert answer["response_action"] == "update", answer
        self._show(answer["view"])

    async def settled(self) -> None:
        """Wait until every act of this form is done; the screen stays as it was."""
        turns = f"channel:slack:view-turns:{self.view_id}"
        with redis_lib.Redis.from_url(self.stack.resources.redis_url) as store:
            await await_true(
                lambda: not store.exists(turns), deadline=15.0, message=f"an act of the form {self.view_id} never ended"
            )

    async def painted(self) -> list[list[str]]:
        """Wait until every act of this form is done, and show what they painted, at least one view; what each view
        drew, in order."""
        await self.settled()
        paints = [update["view"] for update in self.slack.view_updates if update["view_id"] == self.view_id]
        assert len(paints) > self._paints, f"the form {self.view_id} was not painted"
        seen = []
        for view in paints[self._paints :]:
            self._show(view)
            seen.append(self.drawn)
        self._paints = len(paints)
        return seen

    # What the screen shows.

    def block(self, name: str) -> dict[str, Any]:
        """The input block of the field ``name``."""
        (block,) = [
            block
            for block in self.view["blocks"]
            if block["type"] == "input" and block["block_id"].rpartition("/")[0] == name
        ]
        return block

    def element(self, name: str) -> dict[str, Any]:
        """The control the field ``name`` is drawn as."""
        return self.block(name)["element"]

    @property
    def fields(self) -> list[str]:
        """The block id of every field on the screen, in order."""
        return [block["block_id"] for block in self.view["blocks"] if block["type"] == "input"]

    @property
    def drawn(self) -> list[str]:
        """Every field by its block id and every other block by its text, in order."""
        return [_words(block) if block["type"] != "input" else block["block_id"] for block in self.view["blocks"]]

    def under(self, name: str) -> str | None:
        """The text of the block right after the field ``name``; ``None`` where a field or nothing follows."""
        blocks = self.view["blocks"]
        after = blocks[blocks.index(self.block(name)) + 1 :]
        return None if not after or after[0]["type"] == "input" else _words(after[0])

    def entry(self, name: str) -> Any:
        """What the field ``name`` shows: its text, or the value of its pick or picks."""
        element = self.element(name)
        shown = self.entries[self.block(name)["block_id"]][_ENTRY_KEYS[element["type"]][0]]
        if isinstance(shown, dict):
            return shown["value"]
        return [pick["value"] for pick in shown] if isinstance(shown, list) else shown


def _initial(element: dict[str, Any]) -> dict[str, Any]:
    key, initial = _ENTRY_KEYS[element["type"]]
    return {"type": element["type"], key: element.get(initial, [] if key == "selected_options" else None)}


def _words(block: dict[str, Any]) -> str:
    parts = [block["text"]] if "text" in block else [element["text"] for element in block["elements"]]
    return " ".join(part["text"] if isinstance(part, dict) else part for part in parts)


async def wait_ephemeral(slack: FakeSlack, *, channel: str, user: str) -> dict[str, Any]:
    """The one message shown to ``user`` alone in ``channel``, once it is there."""

    async def shown() -> list[dict[str, Any]]:
        return [line for line in slack.ephemerals if (line["channel"], line["user"]) == (channel, user)]

    lines = await wait_for_async(shown, deadline=12.0, message=f"nothing was shown to {user} alone in {channel}")
    assert len(lines) == 1, lines
    return lines[0]
