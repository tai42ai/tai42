"""The media a send names, taken before anything of the send is written or sent.

A pending upload is claimed for the send's record and settled once that record is written, so the channel that fetches
it is served it. A send that writes no record (no route for its address, the in-app feed, no conversations store) has
nothing to own an upload, so it names only a media the platform holds. An id the rule refuses raises the write's
refusal, with nothing of the send written.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from tai42_contract.channels import Channel, ChannelAddress
from tai42_contract.interactions import MediaItem

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.settings import conversations_settings

if TYPE_CHECKING:
    from tai42_contract.conversations import ConversationRoute

    from tai42_skeleton.interactions.record_media_claims import RecordClaims


@dataclass(slots=True)
class SendClaim:
    """The claims a send holds for its record ``message_id``, standing until the record is written or the send ends.

    ``route`` is the route the claims were made on, ``None`` where the send claimed nothing.
    """

    message_id: str
    route: ConversationRoute | None = None
    standing: RecordClaims | None = None

    async def settle(self) -> None:
        """Settle the claims: the send's record is written."""
        from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
        from tai42_skeleton.interactions.record_media_claims import settle_record_claims

        claims, self.standing = self.standing, None
        if claims is not None:
            await settle_record_claims(ROUTE_RECORD_MEDIA_KIND, self.message_id, claims)

    async def release(self) -> None:
        """Drop the claims still standing: the send ended before its record was written."""
        from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
        from tai42_skeleton.interactions.record_media_claims import drop_record_claims

        claims, self.standing = self.standing, None
        if claims is not None:
            await drop_record_claims(ROUTE_RECORD_MEDIA_KIND, self.message_id, claims)


def pre_send_address(
    channel_obj: Channel, *, recipient: str | None, sender_identity: str | None
) -> ChannelAddress | None:
    """The address a send goes to, ``None`` where the channel refuses its target: such a send writes no record."""
    try:
        return channel_obj.resolve_address(recipient, sender_identity)
    except Exception:
        # The send resolves its address again and raises the channel's own refusal.
        return None


async def send_route(channel: str, our_identity: str) -> ConversationRoute | None:
    """The route a send from ``our_identity`` on ``channel`` is recorded on, ``None`` where none is bound to it."""
    from tai42_skeleton.conversations.turn.errors import ConversationRouteResolutionError
    from tai42_skeleton.conversations.turn.routing import _resolve_channel_route

    try:
        return await _resolve_channel_route(channel, canonical_address(our_identity))
    except ConversationRouteResolutionError:
        return None


async def open_send_claim(
    media: Sequence[MediaItem], *, channel: str | None, address: ChannelAddress | None
) -> SendClaim:
    """Take the media a send to ``address`` on ``channel`` names, as the principal acting; the claim of its record.

    ``channel`` and ``address`` are ``None`` for a send no channel carries to an address. The caller hands the claim to
    the send's recorder and releases it where the send ends first.
    """
    from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND, named_media_ids
    from tai42_skeleton.interactions.held_media import admit_held_media
    from tai42_skeleton.interactions.record_media_claims import claim_record_media

    claim = SendClaim(message_id=str(uuid4()))
    media_ids = named_media_ids(media)
    if not media_ids:
        return claim
    principal = acting_principal()
    route = None
    if channel is not None and address is not None and not conversations_settings().in_memory:
        route = await send_route(channel, address.our_identity)
    if route is None:
        for media_id in media_ids:
            await admit_held_media(media_id, principal=principal)
        return claim
    claim.route = route
    claim.standing = await claim_record_media(ROUTE_RECORD_MEDIA_KIND, claim.message_id, media_ids, principal=principal)
    return claim


__all__ = ["SendClaim", "open_send_claim", "pre_send_address", "send_route"]
