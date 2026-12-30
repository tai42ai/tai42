"""One person's open form as Slack shows it: the screen their acts are read from and every paint lands on.

A paint keeps an entry whose block and action ids stand, and draws any other block at its initial value, as
Slack does.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from starlette.responses import Response
from tai42_contract.channels import Correlation
from tai42_contract.interactions.models import Wording
from tai42_kit.clients.impl.http import HttpxClient

from tai42_channel_slack.correlation import QuestionRecord, ViewRecord, get_view, open_view, reserve_question
from tai42_channel_slack.form_answer import split_block_id
from tai42_channel_slack.forms import BACK_ACTION_ID, fields_view, start_view
from tai42_channel_slack.inbound.form_acts import back_pressed, field_changed
from tai42_channel_slack.inbound.form_submit import form_submitted

from .conftest import TEST_WORKSPACE_ID, make_bot

INTERACTION_ID = "int-77"
CONVERSATION = "C0CONVERSATION"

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


def make_question(properties: dict[str, Any], **parts: Any) -> QuestionRecord:
    """A posted form question over ``properties``; ``parts`` replaces any of its other fields, ``required`` too."""
    schema = {"type": "object", "properties": properties, "required": parts.pop("required", [])}
    fields: dict[str, Any] = {
        "interaction_id": INTERACTION_ID,
        "question": "Give us your details",
        "schema": schema,
        "pages": None,
        "reactions": None,
        "wording": None,
        "values": {},
        "options": {},
        "display": {},
        "time_zone": None,
        "timeout_at": datetime.now(UTC) + timedelta(minutes=10),
        "conversation": CONVERSATION,
        "thread_key": f"{TEST_WORKSPACE_ID}:{CONVERSATION}:1.1",
    }
    return QuestionRecord(**{**fields, **parts})


async def post_question(question: QuestionRecord) -> None:
    """Hold ``question`` as its post does."""
    wording = Wording.model_validate(question.wording) if question.wording else None
    await reserve_question(
        question,
        Correlation(
            callback_url="http://gateway/api/interactions/callback/ticket-form",
            interaction_id=question.interaction_id,
            ttl_deadline=question.timeout_at,
            wording=wording,
        ),
    )


class SlackViews:
    """Slack's side of ``views.update``: each paint lands on the modal its id names.

    ``refusal`` is Slack's error word for the next paints, ``None`` where they land; ``meanwhile`` is done once
    while the next paint is on its way.
    """

    def __init__(self) -> None:
        self.modals: dict[str, OpenModal] = {}
        self.painted: list[dict[str, Any]] = []
        self.refusal: str | None = None
        self.meanwhile: Callable[[], Awaitable[None]] | None = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/views.update")
        payload = json.loads(request.content)
        assert set(payload) == {"view_id", "view"}
        meanwhile, self.meanwhile = self.meanwhile, None
        if meanwhile is not None:
            await meanwhile()
        if self.refusal is not None:
            return httpx.Response(200, json={"ok": False, "error": self.refusal})
        self.painted.append(payload["view"])
        self.modals[payload["view_id"]].show(payload["view"])
        return httpx.Response(200, json={"ok": True})


@asynccontextmanager
async def slack_views(stub_app: Any) -> AsyncIterator[SlackViews]:
    """A :class:`SlackViews` that answers the plugin's calls."""
    views = SlackViews()
    async with httpx.AsyncClient(transport=httpx.MockTransport(views.handler)) as client:
        stub_app.clients.by_class[HttpxClient] = client
        try:
            yield views
        finally:
            stub_app.clients.by_class.pop(HttpxClient, None)


class OpenModal:
    """A person's modal on ``question``, opened with ``open``."""

    def __init__(self, view_id: str) -> None:
        self.view_id = view_id
        self.view: dict[str, Any] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.closed = False

    @classmethod
    async def open(
        cls, slack: SlackViews, question: QuestionRecord, *, view_id: str = "V1", time_zone: str | None = None
    ) -> OpenModal:
        """Open the form as its button does."""
        record = start_view(question, view_id=view_id, workspace_id=TEST_WORKSPACE_ID, time_zone=time_zone)
        modal = cls(view_id)
        modal.show(fields_view(question, record))
        await open_view(record)
        slack.modals[view_id] = modal
        return modal

    def show(self, view: dict[str, Any]) -> None:
        """Paint ``view``, keeping the entries of the blocks whose ids stand."""
        drawn = {block["block_id"]: block for block in view["blocks"] if block["type"] == "input"}
        self.entries = {
            block_id: self.entries.get(block_id) or _initial(block["element"]) for block_id, block in drawn.items()
        }
        self.view = view

    # -- what the person does ---------------------------------------------------

    def enter(self, name: str, value: Any) -> None:
        """Type or pick ``value`` in the field ``name``; a pick is one its list on screen offers."""
        element = self.block(name)["element"]
        key, _ = _ENTRY_KEYS[element["type"]]
        if key.startswith("selected_option"):
            offered = {option["value"]: option for option in element["options"]}
            value = [offered[pick] for pick in value] if key == "selected_options" else offered[value]
        self.entries[self.block(name)["block_id"]] = {"type": element["type"], key: value}

    def change(self, name: str) -> dict[str, Any]:
        """The payload of a change of the field ``name``, as the screen stands."""
        action = {"action_id": self.block(name)["element"]["action_id"], "block_id": self.block(name)["block_id"]}
        return {"type": "block_actions", "view": self._carried(), "actions": [action]}

    def submit(self) -> dict[str, Any]:
        """The payload of the Submit button, as the screen stands."""
        assert "submit" in self.view
        return {"type": "view_submission", "view": self._carried(), "user": {"id": "U1"}}

    def back(self) -> dict[str, Any]:
        """The payload of the review page's Back button."""
        assert BACK_ACTION_ID in json.dumps(self.view["blocks"])
        action = {"action_id": BACK_ACTION_ID, "block_id": "zQ/3x"}
        return {"type": "block_actions", "view": self._carried(), "actions": [action]}

    def _carried(self) -> dict[str, Any]:
        state = {block_id: {_action_id(self.view, block_id): entry} for block_id, entry in self.entries.items()}
        return json.loads(json.dumps({**self.view, "id": self.view_id, "state": {"values": state}}))

    # -- what the screen shows --------------------------------------------------

    def block(self, name: str) -> dict[str, Any]:
        """The input block the field ``name`` is drawn in."""
        return next(
            block
            for block in self.view["blocks"]
            if block["type"] == "input" and split_block_id(block["block_id"])[0] == name
        )

    @property
    def fields(self) -> list[str]:
        """The fields on the screen, each by its block id, in order."""
        return [block["block_id"] for block in self.view["blocks"] if block["type"] == "input"]

    def entry(self, name: str) -> Any:
        """What the field ``name`` shows: its text, or the value of its pick or picks."""
        held = self.entries[self.block(name)["block_id"]]
        shown = next((value for key, value in held.items() if key != "type"), None)
        if isinstance(shown, dict):
            return shown["value"]
        return [pick["value"] for pick in shown] if isinstance(shown, list) else shown

    @property
    def texts(self) -> list[str]:
        """The text of every block that is no input, in order."""
        texts = []
        for block in self.view["blocks"]:
            parts = [block.get("text"), *block.get("elements", [])]
            texts += [part["text"] for part in parts if part and isinstance(part.get("text"), str)]
        return texts

    def under(self, name: str) -> list[str]:
        """The texts drawn between the field ``name`` and the next field."""
        blocks = self.view["blocks"]
        start = blocks.index(self.block(name)) + 1
        texts = []
        for block in blocks[start:]:
            if block["type"] == "input":
                break
            parts = [block.get("text"), *block.get("elements", [])]
            texts += [part["text"] for part in parts if part]
        return texts


def _initial(element: dict[str, Any]) -> dict[str, Any]:
    key, initial = _ENTRY_KEYS[element["type"]]
    empty: Any = [] if key == "selected_options" else None
    return {"type": element["type"], key: element.get(initial, empty)}


def _action_id(view: dict[str, Any], block_id: str) -> str:
    return next(block["element"]["action_id"] for block in view["blocks"] if block.get("block_id") == block_id)


async def work(response: Response) -> None:
    """Do what the response left for after itself."""
    if response.background is not None:
        await response.background()


async def change(modal: OpenModal, name: str, value: Any) -> None:
    """Enter ``value`` in the field ``name`` and let the change's work end."""
    modal.enter(name, value)
    await work(await field_changed(make_bot(), modal.change(name)))


async def press_back(modal: OpenModal) -> None:
    """Press the Back button and let its work end."""
    await work(await back_pressed(make_bot(), modal.back()))


async def press_submit(modal: OpenModal) -> Response:
    """Press Submit and draw Slack's answer to it; the work it left is the response's still."""
    response = await form_submitted(make_bot(), modal.submit())
    assert response.status_code == 200
    if response.body == b"":
        modal.closed = True
    else:
        answered = json.loads(bytes(response.body))
        assert answered["response_action"] == "update"
        modal.show(answered["view"])
    return response


async def held_view(modal: OpenModal) -> ViewRecord:
    """The view record, which must stand."""
    record = await get_view(modal.view_id)
    assert record is not None
    return record
