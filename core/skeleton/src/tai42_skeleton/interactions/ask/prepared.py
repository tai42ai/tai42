"""An ask made ready for its delivery: drafted — its id, deadline, callback ticket and format payload — then persisted.

Every ask takes these steps once its arguments are checked, whoever raises it; what follows — the delivery, then
the sync wait, the async park's sentinel or a session's wait — is its raiser's. A draft writes no state, so a raiser
may record the ask under its id before any answer can reach it.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Literal

from pydantic import BaseModel
from tai42_contract.channels import Channel, ChannelAddress, ChannelDelivery
from tai42_contract.interactions import AnswerFormat, AnswerMismatchPolicy, MediaItem
from tai42_kit.settings import require

from tai42_skeleton.conversations.send_media import SendClaim, open_send_claim
from tai42_skeleton.interactions.ask import delivery, persist, timing
from tai42_skeleton.interactions.ask import payload as payload_shaping
from tai42_skeleton.interactions.ask.delivery import DeliveryFrames
from tai42_skeleton.interactions.ask.park import AsyncParkBinding
from tai42_skeleton.interactions.ask.question_media import question_media
from tai42_skeleton.interactions.ask.validate import AskValidation
from tai42_skeleton.interactions.store import InteractionStore


@dataclass(frozen=True)
class AskShape:
    """What an ask asks and how: the question, its format's arguments and its display, as its raiser passed them.

    ``interaction_id`` is the id a raiser names for its ask where its link carries it; else the draft mints one.
    """

    question: str
    options: list[str] | None = None
    data: Any = None
    pages: Any = None
    reaction_tool: str | None = None
    reactions: Any = None
    wording: Any = None
    link: str | Callable[[str], Awaitable[str]] | None = None
    group_id: str | None = None
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY
    sensitive: bool = False
    media: list[MediaItem | dict[str, Any]] | None = None
    payload: dict[str, Any] | None = None
    interaction_id: str | None = None
    time_zone: str | None = None


@dataclass(frozen=True)
class PreparedAsk:
    """A persisted ask, with what its delivery and its wait read."""

    interaction_id: str
    group: str
    question: str
    fmt: AnswerFormat
    options: list[str] | None
    format_payload: dict[str, Any] | None
    stored_media: list[MediaItem] | None
    payload: dict[str, Any] | None
    on_mismatch: AnswerMismatchPolicy
    sensitive: bool
    channel: str | None
    recipient: str | None
    sender_identity: str | None
    route_name: str | None
    channel_obj: Channel | None
    window: timing.DeadlineWindow
    callback: timing.CallbackTicket | None
    store: InteractionStore
    reply_key: str
    media_claim: SendClaim | None = None
    time_zone: str | None = None

    def delivery_frame(self) -> ChannelDelivery:
        """The frame the ask's channel is sent: its rendered question, its callback link and its deadline."""
        if self.callback is None:
            raise AssertionError("a channel delivery carries its callback ticket")
        return delivery.build_delivery_frame(
            interaction_id=self.interaction_id,
            recipient=self.recipient,
            sender_identity=self.sender_identity,
            question=self.question,
            payload=self.payload,
            fmt=self.fmt,
            options=self.options,
            format_payload=self.format_payload,
            stored_media=self.stored_media,
            on_mismatch=self.on_mismatch,
            callback_url=self.callback.callback_url,
            timeout_at=self.window.timeout_at,
            time_zone=self.time_zone,
            sensitive=self.sensitive,
        )

    async def deliver_frames(self, frames: DeliveryFrames, *, session_id: str | None = None) -> None:
        """Send ``frames`` over the ask's channel within its one deadline; ``session_id`` names the asking session."""
        if self.channel is None or self.channel_obj is None:
            raise AssertionError("only an ask with a channel is delivered")
        await delivery.deliver_with_retry(
            self.channel_obj,
            frames,
            self.store,
            self.window,
            channel=self.channel,
            recipient=self.recipient,
            interaction_id=self.interaction_id,
            group=self.group,
            question=self.question,
            sensitive=self.sensitive,
            session_id=session_id,
            route_name=self.route_name,
            claim=self.media_claim,
        )

    async def leave_undelivered(self) -> None:
        """Report the ask's channel delivery over with nothing sent: an end logged before its persist closed it."""
        if self.media_claim is not None:
            await self.media_claim.release()
        if self.channel is None:
            return
        await delivery.report_left_undelivered(self.store, self.interaction_id, self.window)


@dataclass(frozen=True)
class AskDraft:
    """A checked ask before it is persisted: its id, its deadline, its callback ticket and its format payload."""

    validation: AskValidation
    shape: AskShape
    park_binding: AsyncParkBinding
    interaction_id: str
    group: str
    format_payload: dict[str, Any] | None
    window: timing.DeadlineWindow
    callback: timing.CallbackTicket | None
    store: InteractionStore
    channel: str | None
    recipient: str | None
    sender_identity: str | None
    route_name: str | None
    mode: Literal["sync", "async"]
    expiry_at: datetime | None
    to: Literal["user", "caller"]
    on_expiry: Literal["kill", "resume"]
    session: str | None

    async def persist(self) -> PreparedAsk:
        """Persist the question: from here on it may be read, answered and expired.

        The media the question names, its form's pictures among them, are taken first, for the record of its channel
        send: a pending upload of the acting principal is claimed, and refused on a question no such record is written
        for (one for the inbox or a caller, or on an address with no conversation route).
        """
        shape = self.shape
        media = None if shape.media is None else [MediaItem.model_validate(item) for item in shape.media]
        named = question_media(media, self.validation.fmt, self.format_payload)
        claim = await open_send_claim(named, channel=self.channel, resolve_address=self._address_resolver())
        try:
            stored_media = await self._persist_question(media)
        except BaseException:
            await claim.release()
            raise
        return PreparedAsk(
            interaction_id=self.interaction_id,
            group=self.group,
            question=shape.question,
            fmt=self.validation.fmt,
            options=shape.options,
            format_payload=self.format_payload,
            stored_media=stored_media,
            payload=shape.payload,
            on_mismatch=shape.on_mismatch,
            sensitive=shape.sensitive,
            channel=self.channel,
            recipient=self.recipient,
            sender_identity=self.sender_identity,
            route_name=self.route_name,
            channel_obj=self.validation.channel_obj,
            window=self.window,
            callback=self.callback,
            store=self.store,
            reply_key=self.store.reply_key(self.interaction_id),
            time_zone=shape.time_zone,
            media_claim=claim,
        )

    def _address_resolver(self) -> Callable[[], Awaitable[ChannelAddress]] | None:
        channel_obj = self.validation.channel_obj
        if channel_obj is None or self.to == "caller":
            return None
        return partial(channel_obj.resolve_address, self.recipient, self.sender_identity)

    async def _persist_question(self, media: list[MediaItem] | None) -> list[MediaItem] | None:
        shape = self.shape
        return await persist.persist_question(
            self.store,
            self.window,
            self.callback,
            self.park_binding,
            interaction_id=self.interaction_id,
            group=self.group,
            question=shape.question,
            fmt=self.validation.fmt,
            format_payload=self.format_payload,
            reaction_tool=shape.reaction_tool,
            on_mismatch=shape.on_mismatch,
            reply_to=self.store.reply_key(self.interaction_id),
            sensitive=shape.sensitive,
            channel=self.channel,
            recipient=self.recipient,
            sender_identity=self.sender_identity,
            route_name=self.route_name,
            addressee=self.validation.addressee,
            media=media,
            mode=self.mode,
            expiry_at=self.expiry_at,
            to=self.to,
            payload=shape.payload,
            on_expiry=self.on_expiry,
            session=self.session,
            time_zone=shape.time_zone,
        )


async def draft_ask(
    validation: AskValidation,
    shape: AskShape,
    park_binding: AsyncParkBinding,
    *,
    schema: type[BaseModel] | dict[str, Any] | None,
    verifier: Any,
    channel: str | None,
    recipient: str | None,
    sender_identity: str | None,
    route_name: str | None,
    mode: Literal["sync", "async"],
    timeout: float | None,
    expiry_at: datetime | None,
    to: Literal["user", "caller"],
    on_expiry: Literal["kill", "resume"],
    session: str | None,
) -> AskDraft:
    """Draft the checked ask: its id, its deadline window, its callback ticket and its format payload.

    The store's off gate is a loud, named raise before anything else. A ``to="caller"`` ask
    addresses a run, never a human, so it mints no callback ticket and runs no link builder; a set
    channel, which claims a reply by the ticket, or the external format, answered at the public
    callback route, forces the ticket for every format.
    """
    # The ask reads its settings through the helper's accessor at each use and keeps none across an
    # await: a configuration reload in the meantime retires the instance a held local would pin.
    from tai42_skeleton.interactions import helper

    require(
        helper.interactions_settings().redis.redis_url,
        "the interactions store",
        "INTERACTIONS_REDIS_URL",
        "TAI_DEFAULT_REDIS_URL",
    )
    fmt = validation.fmt
    window = timing.resolve_deadline(mode, timeout, expiry_at, helper.interactions_settings())
    caller_addressed = to == "caller"
    callback = (
        None
        if caller_addressed
        else timing.mint_callback_ticket(
            helper.interactions_settings(), window, mode, force=validation.is_external or channel is not None
        )
    )
    if validation.is_external and not caller_addressed:
        if callback is None:
            raise AssertionError
        if shape.link is None:
            # A channel-delivered external ask with no link of its own: the channel presents the
            # tappable URL and that URL IS the callback door — no link builder runs.
            final_url = callback.callback_url
        else:
            # Resolved BEFORE any persist so a failed builder leaves zero state.
            final_url = await payload_shaping.resolve_link(shape.link, callback.callback_url)
        format_payload = payload_shaping.build_payload(
            fmt, shape.options, schema, url=final_url, verifier=verifier, wording=shape.wording
        )
    else:
        format_payload = payload_shaping.build_payload(
            fmt,
            shape.options,
            schema,
            data=validation.data,
            pages=shape.pages,
            reactions=shape.reactions,
            wording=shape.wording,
        )
    return AskDraft(
        validation=validation,
        shape=shape,
        park_binding=park_binding,
        interaction_id=shape.interaction_id or str(uuid.uuid4()),
        group=shape.group_id or str(uuid.uuid4()),
        format_payload=format_payload,
        window=window,
        callback=callback,
        store=InteractionStore(helper.interactions_settings().key_prefix),
        channel=channel,
        recipient=recipient,
        sender_identity=sender_identity,
        route_name=route_name,
        mode=mode,
        expiry_at=expiry_at,
        to=to,
        on_expiry=on_expiry,
        session=session,
    )


__all__ = ["AskDraft", "AskShape", "PreparedAsk", "draft_ask"]
