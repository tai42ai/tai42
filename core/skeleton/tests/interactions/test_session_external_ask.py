"""A session's external ask on its route's channel: its own link and verifier are read as a channel-less ask's."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.interactions import AnswerFormat, AnswerMismatchPolicy
from tai42_contract.webhooks import ReplayDefense

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.ask.delivery import build_delivery_frame
from tai42_skeleton.interactions.ask.validate import validate_ask_arguments

from .._fakes.addressing_channels import AddressingChannel

_LINK = "https://ext.example/consent?return={callback_url}"
_BINDING = {"verifier": "prov", "config": {"secret_env": "WH"}}


class _Channel(AddressingChannel):
    """A neutral channel; nothing is sent through it here."""

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:  # pragma: no cover - not reached
        return self.outcome(delivery, [])

    async def notify(self, notification: Any) -> SendOutcome:  # pragma: no cover - not reached
        return self.outcome(notification, [])


class _Verifier:
    """A neutral body-signature verifier; nothing is verified through it here."""

    post_only = True

    async def verify(
        self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]
    ) -> None:  # pragma: no cover - not reached
        return None

    def replay_defense(
        self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]
    ) -> ReplayDefense:  # pragma: no cover - not reached
        raise AssertionError("no delivery is verified here")


@pytest.fixture
def registered() -> Iterator[None]:
    app._channel_registry.reset()
    with tai42_app.bound(app):
        tai42_app.channels.register("plain", _Channel())
        app._webhook_verifier_registry.register("prov", _Verifier())
        yield
    app._webhook_verifier_registry.reset()
    app._channel_registry.reset()


async def _validate(*, link: Any, verifier: Any, session: str | None) -> Any:
    return await validate_ask_arguments(
        "Connect your account",
        answer_format="external",
        options=None,
        schema=None,
        data=None,
        pages=None,
        timeout=None,
        link=link,
        verifier=verifier,
        channel="plain",
        recipient="r-1",
        audience=None,
        mode="async",
        expiry_at=datetime.now(UTC) + timedelta(minutes=5),
        to="user",
        payload=None,
        session=session,
    )


@pytest.mark.usefixtures("registered")
async def test_a_session_s_external_ask_keeps_its_link_and_verifier_on_its_route_s_channel() -> None:
    validation = await _validate(link=_LINK, verifier=_BINDING, session="s-1")
    assert validation.channel_obj is not None
    assert validation.verifier is not None
    assert validation.verifier.verifier == "prov"


@pytest.mark.usefixtures("registered")
async def test_a_session_s_external_ask_with_no_link_is_refused_whatever_its_channel() -> None:
    with pytest.raises(
        ValueError,
        match=r"^answer_format 'external' in a session requires a link: pass link, the session's channel stands in "
        r"for none$",
    ):
        await _validate(link=None, verifier=None, session="s-1")


@pytest.mark.usefixtures("registered")
async def test_an_ask_of_a_run_that_is_no_session_keeps_the_channel_s_refusal_of_a_link() -> None:
    with pytest.raises(ValueError, match="link is forbidden when a channel is set"):
        await _validate(link=_LINK, verifier=None, session=None)


def test_an_external_ask_s_frame_carries_the_link_its_person_visits() -> None:
    frame = build_delivery_frame(
        interaction_id="i-1",
        recipient="r-1",
        question="Connect your account",
        payload=None,
        fmt=AnswerFormat.EXTERNAL,
        options=None,
        format_payload={"url": "https://ext.example/consent?return=cb"},
        stored_media=None,
        on_mismatch=AnswerMismatchPolicy.RETRY,
        callback_url="https://deploy.example/api/interactions/callback/tk",
        timeout_at=datetime.now(UTC) + timedelta(minutes=5),
        sensitive=False,
    )
    assert frame.callback_url == "https://ext.example/consent?return=cb"
