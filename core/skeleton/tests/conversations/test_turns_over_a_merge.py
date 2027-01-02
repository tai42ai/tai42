"""The turns under way while their participant is linked or unlinked: a run that waits over it or starts to wait after
it, a message queued behind a running one, and what a run sends and states after it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import reset_resume_continuation_tool, set_resume_continuation_tool
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import language as language_module
from tai42_skeleton.conversations import run_identity as run_identity_module
from tai42_skeleton.conversations.run_identity import ConversationSender, conversation_sender_identity
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_frame, parked_runs, visit
from tai42_skeleton.interactions import delivery_ladder as ladder_module
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools.builtin.conversation_language import state_conversation_language

from .._fakes.caller_identity import bound_caller_identity
from .._interactions_store import configure_interactions_store
from ..interactions._continuation_support import await_continuation_tasks, bind_no_identity, make_wired
from .conftest import FakeChannel, FakeManager, _settle, _store, _wire, _wire_tool
from .pairing_harness import LINK_CODE_RE, pairing_channel_route, seed_target_config

_US = "+15550001111"
_FIRST, _SECOND, _OTHER = "+15550002222", "+15550003333", "+15550004444"
_NUMBERS = count()

pytestmark = pytest.mark.usefixtures("process_app_bound")

_LINKS = pytest.mark.parametrize(
    ("linked_before", "other_is_older"),
    [(False, False), (False, True), (True, False), (True, True)],
    ids=["first-link-survives", "first-link-absorbed", "later-link-survives", "later-link-absorbed"],
)
_BY_ADDRESS = {"channel": "twilio", "recipient": _FIRST}
_NAMED = pytest.mark.parametrize("named", [{}, _BY_ADDRESS], ids=["current", "by-address"])


async def _accept(address: str, text: str) -> None:
    await intake_module.accept(
        "twilio",
        _US,
        address,
        address,
        text,
        f"P{next(_NUMBERS)}",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


async def _say(address: str, text: str) -> None:
    await _accept(address, text)
    await _settle()


async def _link_code(channel: FakeChannel, minting: str) -> str:
    channel.sends.clear()
    await _say(minting, "/link")
    return next(found.group(0) for sent in channel.sends if (found := LINK_CODE_RE.search(sent.message)))


async def _link(channel: FakeChannel, minting: str, redeeming: str) -> None:
    await _say(redeeming, await _link_code(channel, minting))


def _serve(conversations_env, monkeypatch, run: Callable[[dict[str, Any]], Awaitable[str]]) -> FakeChannel:
    """Serve ``run`` as the tool of a multichannel route; its channel."""
    conversations_env.seed_route("line-a")
    seed_target_config(conversations_env)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(pairing_channel_route()), channel)
    monkeypatch.setattr(run_identity_module, "resolve_channel", lambda name: channel)
    _wire_tool(monkeypatch, run)
    return channel


class _HeldRun:
    """A run held from its start until it is let go."""

    def __init__(self) -> None:
        self.started, self.release = asyncio.Event(), asyncio.Event()

    async def hold(self) -> None:
        self.started.set()
        await park_until(self.release)


async def _link_during_a_run(
    channel: FakeChannel, run: _HeldRun, *texts: str, linked_before: bool = True, other_is_older: bool = True
) -> None:
    """Link ``_FIRST`` and ``_OTHER`` while the run of the first of ``texts``, all from ``_FIRST``, is held.

    The older person of the two survives. ``linked_before`` links ``_FIRST`` and ``_SECOND`` before the run. The
    other ``texts`` are queued behind it. The run is then let go and every turn ends.
    """
    await _say(_OTHER if other_is_older else _FIRST, "hello")
    if linked_before:
        await _link(channel, _FIRST, _SECOND)
    code = await _link_code(channel, _FIRST)
    channel.sends.clear()
    await _accept(_FIRST, texts[0])
    await wait_reached(run.started, "the held run")
    for text in texts[1:]:
        await _accept(_FIRST, text)
    await _accept(_OTHER, code)
    await poll_until(lambda: any(sent.recipient == _OTHER for sent in channel.sends))
    run.release.set()
    await _settle()


class _AskingTool:
    """A tool whose run of ``park`` asks and waits for the answer, then acts; every other message fails."""

    def __init__(self, held: _HeldRun | None = None, *, resumed: Callable[[], Awaitable[object]] | None = None) -> None:
        self._held = held
        self._resumed = resumed
        self.interaction_id = ""
        self.resumed_on: str | None = None
        self.threads: dict[str, str | None] = {}
        self.locales: dict[str, tuple[str, ...]] = {}

    async def run(self, kwargs: dict[str, Any]) -> Any:
        self.threads[kwargs["message"]] = _acting_on()
        self.locales[kwargs["message"]] = _acting_in()
        if kwargs["message"] != "park":
            raise RuntimeError("no answer")
        if self._held is not None:
            await self._held.hold()
        resume_tool = set_resume_continuation_tool("resume")
        identity = set_execution_identity(CallerIdentity(user_id="svc", key_fingerprint="fp-1"))
        try:
            parked: Any = await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
            self.interaction_id = parked.interaction_id
            return parked
        finally:
            reset_execution_identity(identity)
            reset_resume_continuation_tool(resume_tool)

    async def run_tool(self, name: str, arguments: dict[str, Any], **_: object) -> object:
        if name != "resume":
            return await completion_delivery_module.deliver_tool_completion(**arguments)
        self.resumed_on = _acting_on()
        if self._resumed is not None:
            await self._resumed()
        return "done"

    async def answer(self) -> None:
        with bound_caller_identity("op", is_admin=True):
            await ops.answer_interaction(self.interaction_id, "go")
        await await_continuation_tasks()
        await _settle()


def _acting_on() -> str | None:
    context = current_state_context()
    assert context is not None
    return context.thread


def _acting_in() -> tuple[str, ...]:
    context = current_state_context()
    assert context is not None
    assert context.candidates is not None
    return context.candidates.locales


@pytest.fixture
def asking(conversations_env, monkeypatch, fake_redis, fake_client_ctx):
    """Serve an :class:`_AskingTool` on a route whose reply names its thread and the last line unseen on it."""

    def serve(tool: _AskingTool) -> FakeChannel:
        conversations_env.seed_route("line-a")
        seed_target_config(conversations_env)
        configure_interactions_store(monkeypatch)
        wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
        for module in (parked_runs, visit):
            monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
            monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
        monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
        channel = FakeChannel()
        reply_expr = '"\\(.) on \\($turn.subject.thread) after \\($turn.unseen.entries[-1].inbound.text)"'
        route = pairing_channel_route().model_copy(update={"reply_expr": TemplatedText(content=reply_expr)})
        _wire(monkeypatch, FakeManager(route), channel)
        tools = SimpleNamespace(tools=SimpleNamespace(run_tool=tool.run_tool))
        monkeypatch.setattr(continuation_module, "tai42_app", tools)
        monkeypatch.setattr(ladder_module, "tai42_app", tools)
        monkeypatch.setattr(instance.app, "_manifest", None, raising=False)
        _wire_tool(monkeypatch, tool.run)
        return channel

    return serve


@_LINKS
async def test_the_reply_of_a_run_that_waited_over_a_merge_reaches_its_participant(
    asking, linked_before, other_is_older
):
    tool = _AskingTool()
    channel = asking(tool)
    await _say(_OTHER if other_is_older else _FIRST, "hello")
    if linked_before:
        await _link(channel, _FIRST, _SECOND)
    await _say(_FIRST, "park")
    await _link(channel, _FIRST, _OTHER)
    await _say(_FIRST, "still here")
    channel.sends.clear()

    await tool.answer()

    thread = tool.threads["still here"]
    assert (thread != tool.threads["park"]) is (other_is_older or not linked_before)
    assert (tool.resumed_on == thread) is linked_before
    assert [(sent.recipient, sent.message) for sent in channel.sends] == [
        (_FIRST, f"done on {thread} after still here")
    ]


@_LINKS
async def test_the_reply_of_a_run_that_asked_after_a_merge_reaches_its_participant(
    asking, linked_before, other_is_older
):
    held = _HeldRun()
    tool = _AskingTool(held)
    channel = asking(tool)
    await _link_during_a_run(channel, held, "park", linked_before=linked_before, other_is_older=other_is_older)
    await _say(_FIRST, "still here")
    channel.sends.clear()

    await tool.answer()

    thread = tool.threads["still here"]
    assert thread is not None
    assert (thread != tool.threads["park"]) is (other_is_older or not linked_before)
    reply = f"done on {thread} after still here"
    assert [(sent.recipient, sent.message) for sent in channel.sends] == [(_FIRST, reply)]
    walk = _store().iter_thread_records(["line-a"], thread)
    newest = await anext(record async for record in walk if record.origin != "send")
    assert newest.answer == reply


async def test_the_reply_of_a_run_whose_participant_s_other_address_unlinked_reaches_its_participant(asking):
    tool = _AskingTool()
    channel = asking(tool)
    await _link(channel, _FIRST, _SECOND)
    await _say(_FIRST, "park")
    await _say(_SECOND, "/unlink")
    await _say(_FIRST, "still here")
    channel.sends.clear()

    await tool.answer()

    reply = f"done on {tool.threads['still here']} after still here"
    assert [(sent.recipient, sent.message) for sent in channel.sends] == [(_FIRST, reply)]


async def test_the_reply_of_a_run_whose_participant_unlinked_reaches_them_when_the_person_wrote_since(asking):
    tool = _AskingTool()
    channel = asking(tool)
    await _link(channel, _FIRST, _SECOND)
    await _link(channel, _FIRST, _OTHER)
    await _say(_FIRST, "park")
    await _say(_FIRST, "/unlink")
    await _say(_OTHER, "someone else's line")
    await _say(_FIRST, "still here")
    channel.sends.clear()

    await tool.answer()

    assert tool.threads["someone else's line"] == tool.threads["park"]
    reply = f"done on {tool.threads['still here']} after still here"
    assert [(sent.recipient, sent.message) for sent in channel.sends] == [(_FIRST, reply)]


async def test_a_message_queued_behind_a_running_turn_is_answered_after_a_merge(conversations_env, monkeypatch):
    held = _HeldRun()
    ran: list[str] = []

    async def run(kwargs: dict[str, Any]) -> str:
        ran.append(kwargs["message"])
        if kwargs["message"] == "slow":
            await held.hold()
        return f"echo {kwargs['message']}"

    channel = _serve(conversations_env, monkeypatch, run)
    await _link_during_a_run(channel, held, "slow", "queued behind")

    assert ran == ["hello", "slow", "queued behind"]
    assert [sent.message for sent in channel.sends if sent.recipient == _FIRST] == ["echo slow", "echo queued behind"]


@_LINKS
async def test_a_run_s_send_into_its_conversation_goes_from_the_route_s_identity_after_a_merge(
    conversations_env, monkeypatch, linked_before, other_is_older
):
    held = _HeldRun()
    senders: dict[str, ConversationSender | None] = {}

    async def run(kwargs: dict[str, Any]) -> str:
        if kwargs["message"] == "slow":
            await held.hold()
        if kwargs["message"] != "hello":
            senders[kwargs["message"]] = await conversation_sender_identity("twilio", _FIRST)
        return "ok"

    channel = _serve(conversations_env, monkeypatch, run)
    await _link_during_a_run(
        channel, held, "slow", "queued behind", linked_before=linked_before, other_is_older=other_is_older
    )

    sender = ConversationSender("line-a", _US)
    assert senders == {"slow": sender, "queued behind": sender}


@_NAMED
@_LINKS
async def test_a_language_stated_after_a_merge_is_the_next_turn_s(
    conversations_env, monkeypatch, linked_before, other_is_older, named
):
    held = _HeldRun()
    locales: dict[str, tuple[str, ...]] = {}

    async def run(kwargs: dict[str, Any]) -> str:
        locales[kwargs["message"]] = _acting_in()
        if kwargs["message"] == "slow":
            await held.hold()
            await state_conversation_language("fr", **named)
        return "ok"

    channel = _serve(conversations_env, monkeypatch, run)
    monkeypatch.setattr(language_module, "resolve_channel", lambda name: channel)
    await _link_during_a_run(channel, held, "slow", linked_before=linked_before, other_is_older=other_is_older)
    await _say(_FIRST, "next")

    assert locales["next"][:1] == ("fr",)


@pytest.mark.parametrize(
    ("move", "named"),
    [
        ("first-link", {}),
        ("first-link", _BY_ADDRESS),
        ("unlinks", {}),
        ("unlinks", _BY_ADDRESS),
        ("other-address-unlinks", {}),
        ("other-address-unlinks", _BY_ADDRESS),
    ],
    ids=[
        "first-link-current",
        "first-link-by-address",
        "unlinks-current",
        "unlinks-by-address",
        "other-address-unlinks-current",
        "other-address-unlinks-by-address",
    ],
)
async def test_a_language_a_resumed_run_states_is_the_next_turn_s(asking, monkeypatch, move, named):
    tool = _AskingTool(resumed=lambda: state_conversation_language("fr", **named))
    channel = asking(tool)
    for module in (language_module, run_identity_module):
        monkeypatch.setattr(module, "resolve_channel", lambda name: channel)
    if move != "first-link":
        await _link(channel, _FIRST, _SECOND)
    await _say(_FIRST, "park")
    if move == "first-link":
        await _link(channel, _FIRST, _OTHER)
    else:
        await _say(_FIRST if move == "unlinks" else _SECOND, "/unlink")
    await _say(_FIRST, "still here")

    await tool.answer()
    await _say(_FIRST, "next")

    assert tool.threads["next"] != tool.threads["park"]
    assert tool.locales["next"][:1] == ("fr",)
