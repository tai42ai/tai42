"""A deliver-and-notify channel that CAPTURES the form a ``notify_user`` send carries.

Registered SUT-side on import via a manifest ``channel_modules`` entry. It advertises
``supports_form_notifications`` so ``notify_user`` accepts a ``schema`` + ``data`` + ``pages``
send on it, and its ``notify`` RECORDS the delivered form (its prefilled values, pages, and the
caller-set ``wording`` catalogue) onto ``e2e:rec:notify_form:{recipient}`` — so a spec proves the
delivered form carries the values, pages and words the send named, without a real bot medium. A
send that fails validation (a bad prefill / a bad page) is refused before ``notify`` runs, so
nothing is recorded.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, ChannelNotification, SendOutcome

from tai42_e2e_fixtures.probe_record import push_probe_record
from tai42_e2e_fixtures.stub_addressing import StubAddressing

STUB_FORM_CHANNEL_NAME = "stub_form"


class _StubFormChannel(StubAddressing):
    """Satisfies the ``Channel`` protocol and captures a delivered form notification."""

    supports_form_notifications = True

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        return await self._outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        await push_probe_record(
            f"notify_form:{notification.recipient}",
            {
                "message": notification.message,
                "schema": notification.schema,
                "data": notification.data.model_dump(mode="json") if notification.data is not None else None,
                "pages": [p.model_dump(mode="json") for p in notification.pages] if notification.pages else None,
                "form_tag": notification.form_tag,
                # The caller-set per-send ``wording`` catalogue (the form's chrome, choice words and
                # status copy). Recorded verbatim so a spec proves the delivered notification carries
                # the sender's own words.
                "wording": (
                    notification.wording.model_dump(mode="json", exclude_none=True)
                    if notification.wording is not None
                    else None
                ),
            },
        )
        return await self._outcome(notification, ["stub-form-msg-1"])


tai42_app.channels.register(STUB_FORM_CHANNEL_NAME, _StubFormChannel())
