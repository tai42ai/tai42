"""A minimal deliver-only channel registered SUT-side on import.

Imported via a manifest ``channel_modules`` entry; on import it runs
``tai42_app.channels.register(...)`` exactly as a real channel plugin does, so a
stack can drive a channel-delivered ``ask`` without loading a real medium
plugin. Delivery is a no-op success that reports the send's own address and no
message id: the question is persisted
and its callback ticket minted before ``deliver`` is called, and the test bridges
the human's reply back by POSTing that ticket to the public callback route itself —
so the stub never has to reach an external medium. Like a real channel plugin it
reads the deployment's public address at startup and refuses to start without it.

Registering channels and a startup check but NO route keeps the fixture
additive: it never touches the ``/api/*`` route table other stacks' gates
enumerate.

Beside the deliver-only stub, two working-signal stubs prove the skeleton's
"working-on-it" refresh loop, shown while a reply is owed, end to end: ``stub_working`` advertises the
short vendor-indicator lifetime the stack's ``E2E_WORKING_SIGNAL_EXPIRY_SECONDS``
names (registered only when it is set) so the loop refreshes it repeatedly over a
long turn, and ``stub_working_off`` advertises none so the loop never starts. Both
record every ``signal_working`` call onto a harness probe list a test reads back,
mirroring how :mod:`stub_form_channel` records a delivered form. Both also correlate the
asks they deliver (:mod:`stub_correlation`), so a reply over their medium can answer one.
"""

from __future__ import annotations

import os
import time
from uuid import uuid4

from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, ChannelNotification, Correlation, SendOutcome
from tai42_kit.settings import require

from tai42_e2e_fixtures.probe_record import push_probe_record
from tai42_e2e_fixtures.stub_addressing import StubAddressing
from tai42_e2e_fixtures.stub_correlation import record_asked, stub_correlation_store

STUB_CHANNEL_NAME = "stub"

# The two working-signal stub channels: one with a vendor indicator (the loop
# refreshes it), one without (the loop never starts).
WORKING_SIGNAL_STUB_CHANNEL_NAME = "stub_working"
WORKING_SIGNAL_OFF_STUB_CHANNEL_NAME = "stub_working_off"

# The env var carrying the vendor-indicator lifetime ``stub_working`` advertises, in seconds.
# The harness's working-signal stack profiles set it, so the value a spec derives its refresh
# bounds from is the one the SUT runs with; a stack that sets none registers no ``stub_working``.
WORKING_SIGNAL_STUB_EXPIRY_ENV = "E2E_WORKING_SIGNAL_EXPIRY_SECONDS"


class _StubChannel(StubAddressing):
    """Satisfies the full ``Channel`` protocol. ``deliver`` succeeds without
    contacting any medium; ``notify`` raises, exactly as the contract prescribes
    for a channel without a notify capability.

    Advertises ``supports_form_delivery`` so a channel-delivered ``form`` ask (with
    per-send ``data``/``pages``) is accepted and its callback form page minted — the
    generic vehicle a core e2e uses to drive the form surface without a real medium
    plugin. It renders nothing itself: the human answers on the callback form page."""

    supports_form_delivery = True

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        return await self._outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise NotImplementedError


def _working_signal_record_key(recipient: str) -> str:
    """The probe key a ``signal_working`` call is recorded under, keyed by the recipient.

    A test addresses a fresh participant, so it reads every call shown to that participant off
    one list."""
    return f"working_signal:{recipient}"


class _CountingWorkingSignalChannel(StubAddressing):
    """A channel that delivers a bridged answer and COUNTS every working-signal refresh.

    ``notify`` accepts the answer (a no-op success reporting one opaque outbound id) so a
    bridged turn reaches ``provisional`` and the loop's first-send cancel fires; ``deliver``
    reserves the ask's correlation under its interaction id and RPUSHes ``{interaction_id,
    recipient}`` onto the recipient's ask list, so a reply over the medium can answer it.
    ``signal_working`` RPUSHes ``{active, recipient, medium_message_id, sender_identity, pid, at}``
    (``at`` the call's wall-clock seconds) onto the harness probe list so a spec proves the loop
    refreshed the indicator over the turn and stopped once the answer sent.

    ``working_signal_expiry_seconds`` is an instance attribute (``getattr`` reads it exactly as
    it reads the ``ClassVar`` a real channel declares), so one class serves both the
    vendor-indicator stub (a float lifetime) and the opt-out stub (``None`` — the loop never
    starts, and its ``signal_working`` is never called)."""

    def __init__(self, *, working_signal_expiry_seconds: float | None) -> None:
        self.working_signal_expiry_seconds = working_signal_expiry_seconds

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        outcome = await self._outcome(delivery, [])
        entry = Correlation(
            callback_url=delivery.callback_url,
            interaction_id=delivery.interaction_id,
            ttl_deadline=delivery.timeout_at,
            on_mismatch=delivery.on_mismatch,
            wording=delivery.wording,
        )
        await stub_correlation_store.reserve(delivery.interaction_id, entry)
        await record_asked(outcome.address, {"interaction_id": delivery.interaction_id, "recipient": outcome.address})
        return outcome

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        return await self._outcome(notification, [uuid4().hex])

    async def signal_working(
        self,
        *,
        recipient: str,
        sender_identity: str | None = None,
        medium_message_id: str | None = None,
        active: bool = True,
    ) -> None:
        await push_probe_record(
            _working_signal_record_key(recipient),
            {
                "active": active,
                "recipient": recipient,
                "medium_message_id": medium_message_id,
                "sender_identity": sender_identity,
                "pid": os.getpid(),
                "at": time.time(),
            },
        )


tai42_app.channels.register(STUB_CHANNEL_NAME, _StubChannel())
_working_signal_expiry = os.environ.get(WORKING_SIGNAL_STUB_EXPIRY_ENV)
if _working_signal_expiry is not None:
    tai42_app.channels.register(
        WORKING_SIGNAL_STUB_CHANNEL_NAME,
        _CountingWorkingSignalChannel(working_signal_expiry_seconds=float(_working_signal_expiry)),
    )
tai42_app.channels.register(
    WORKING_SIGNAL_OFF_STUB_CHANNEL_NAME,
    _CountingWorkingSignalChannel(working_signal_expiry_seconds=None),
)


@tai42_app.lifecycle.on_startup
async def _require_public_base_url() -> None:
    """Abort startup when the deployment declares no public address."""
    require(tai42_app.http.public_base_url(), f"the {STUB_CHANNEL_NAME} channel", "TAI_PUBLIC_BASE_URL")
