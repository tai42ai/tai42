"""The app's channels facet — the ``app.channels`` namespace, in its own module like ``app.clients``.

Forwards to the app's :class:`~tai42_skeleton.channels.registry.ChannelRegistry`.
A channel plugin registers a named deliverer here via an import-only
``channel_modules`` manifest entry; the ``ask`` helper resolves it by name
at ask time, and the channels catalog route lists the registered names.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from tai42_contract.channels import (
    AnswerClaim,
    AnswerClaimOutcome,
    Channel,
    CorrelationStore,
    InboundAnswerResult,
    InboundBridge,
    ReactionClaim,
)
from tai42_contract.conversations import DeliveryReceipt, channel_door
from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions import FormReactionClosedError, FormReactionHandlerError, FormReactionRequestError
from tai42_kit.doors import register_door

from tai42_skeleton.app.mount_map import packaged_spec_for_module

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)


class ChannelsFacet:
    """``app.channels`` — channel registration, lookup and the claims of inbound answers (``AppChannels``)."""

    __slots__ = ("_app",)

    def __init__(self, app: TaiMCP) -> None:
        """Bind the facet to ``app``."""
        self._app = app

    def register(self, name: str, channel: Channel) -> None:
        """Register ``channel`` under ``name`` and declare its door, ``channel:<name>`` (:meth:`declare_door`)."""
        self.declare_door(name, type(channel).__module__)
        return self._app._channel_registry.register(name, channel)

    def declare_door(self, name: str, module: str) -> None:
        """Declare channel ``name``'s door — the one declaration every channel's door takes.

        A message on a channel route is a record door's fire, its turn writing an input or
        dispatching a tool. The owner is the plugin whose ``tai-plugin.yml`` is packaged beside
        ``module``, else the top-level package of ``module``, so every module of one channel plugin
        declares the same door.
        """
        spec = packaged_spec_for_module(module)
        register_door(
            DoorDeclaration(
                name=channel_door(name),
                identity="record",
                thread="session",
                may_start=("tool-run", "model-call"),
                studio_page="conversations",
                owner=spec.ref if spec is not None else module.partition(".")[0],
            )
        )

    def get(self, name: str) -> Channel:
        """Return the channel registered under ``name``."""
        return self._app._channel_registry.get(name)

    def names(self) -> list[str]:
        """Return the registered channel names."""
        return self._app._channel_registry.names()

    async def handle_inbound_answer(
        self,
        *,
        channel_id: str,
        correlation_key: str,
        answer: Any,
        store: CorrelationStore,
        bridge: InboundBridge,
    ) -> InboundAnswerResult:
        """The ONE shared inbound-answer ladder (see :meth:`AppChannels.handle_inbound_answer`).

        The policy lives in :mod:`tai42_skeleton.channels.inbound`; this facet is the
        contract-level seam channel plugins reach it through (a channel never imports
        the skeleton). Imported locally so the facet's load-time surface stays the
        registry — the ladder pulls the hooks manager and settings.
        """
        from tai42_skeleton.channels.inbound import handle_inbound_answer

        return await handle_inbound_answer(
            channel_id=channel_id,
            correlation_key=correlation_key,
            answer=answer,
            store=store,
            bridge=bridge,
        )

    async def claim_answer(
        self,
        callback_url: str,
        answer: Any,
        *,
        medium_message_id: str | None,
        params: dict[str, str] | None,
        locale: str | None,
    ) -> AnswerClaim:
        """Claim an answer for the question ``callback_url`` names (see :meth:`AppChannels.claim_answer`)."""
        from tai42_skeleton.conversations.drawn_replies import question_replies
        from tai42_skeleton.interactions.callback_claim import claim_typed_answer, resolve_claim, ticket_of

        ticket = ticket_of(callback_url)
        resolved = await resolve_claim(ticket)
        if resolved is None:
            return AnswerClaim(AnswerClaimOutcome.GONE)
        interaction_id, state = resolved
        return await claim_typed_answer(
            interaction_id,
            state,
            answer,
            ticket=ticket,
            params=params,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=None,
            replies=question_replies(interaction_id, state, inbound_locale=locale),
        )

    async def react(self, callback_url: str, event: Any, values: Any, *, locale: str | None) -> ReactionClaim:
        """Run an open form's reaction (see :meth:`AppChannels.react`)."""
        from tai42_skeleton.conversations.drawn_replies import question_replies
        from tai42_skeleton.interactions.callback_claim import resolve_claim, ticket_of
        from tai42_skeleton.interactions.reaction import react

        resolved = await resolve_claim(ticket_of(callback_url))
        if resolved is None:
            return ReactionClaim(gone=True)
        interaction_id, state = resolved
        try:
            update = await react(interaction_id, event, values, log_invalid_update=True, locale=locale)
            return ReactionClaim(update=update)
        except FormReactionClosedError:
            return ReactionClaim(gone=True)
        except FormReactionRequestError as exc:
            return ReactionClaim(refused=exc.reason)
        except FormReactionHandlerError:
            logger.exception("reaction: handler failed for interaction %s", interaction_id)
            replies = question_replies(interaction_id, state, inbound_locale=locale)
            return ReactionClaim(failed=await replies.text("form_update_failed", reason=""))

    def probe_interval_seconds(self) -> int:
        """The deployment's one probe interval (see :meth:`AppChannels.probe_interval_seconds`)."""
        from tai42_skeleton.channels.settings import channels_settings

        return channels_settings().probe_interval_seconds

    async def record_send_receipt(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> bool:
        """Post a ``notify_user`` send's out-of-band delivery receipt back onto its originating trace.

        See :meth:`AppChannels.record_send_receipt`.
        The tier-2 send-outcome path lives in :mod:`tai42_skeleton.channels.send_receipts`;
        this facet is the contract-level seam the channel delivery-status webhooks reach it
        through (a channel never imports the skeleton). Imported locally so the facet's
        load-time surface stays the registry.
        """
        from tai42_skeleton.channels.send_receipts import record_send_receipt

        return await record_send_receipt(channel, provider_message_id, status, errors=errors)
