"""The app's channels facet — the ``app.channels`` namespace, in its own module like ``app.clients``.

Forwards to the app's :class:`~tai42_skeleton.channels.registry.ChannelRegistry`.
A channel plugin registers a named deliverer here via an import-only
``channel_modules`` manifest entry; the ``ask`` helper resolves it by name
at ask time, and the channels catalog route lists the registered names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.channels import Channel, CorrelationStore, InboundAnswerResult, InboundBridge
from tai42_contract.conversations import DeliveryReceipt, channel_door
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.app.mount_map import packaged_spec_for_module

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


class ChannelsFacet:
    """``app.channels`` — channel registration + lookup + the inbound-answer ladder (``AppChannels``)."""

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
