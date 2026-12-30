"""Channel-spec fixtures: the per-medium ``channel_case`` parametrization and a
per-spec stub reset. The adapters and helpers live in ``_support`` (imported here
and by the spec modules); the ``channel_stack`` / ``fake_*`` fixtures come from
the top-level ``tests/conftest.py``."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e.channel_stubs import FakeSlack, FakeTelegram, FakeTwilio, FakeWhatsApp
from tai42_e2e.channel_stubs.receipts import assert_receipts_accepted
from tai42_e2e.stack import TaiStack

from ._support import CASE_CLASSES, STUBBED_CHANNELS, ChannelCase


@pytest.fixture(autouse=True)
def _reset_channel_stubs(
    fake_telegram: FakeTelegram, fake_slack: FakeSlack, fake_twilio: FakeTwilio, fake_whatsapp: FakeWhatsApp
) -> Iterator[None]:
    """Clear every stub's records before each channel spec — combined with the
    per-spec ``uniq`` text filter, an assertion never leans on shared state — and fail on
    any twilio receipt the deployment refused, before the spec and after it."""
    assert_receipts_accepted(fake_twilio.receipts, when="before this spec")
    fake_telegram.reset()
    fake_slack.reset()
    fake_twilio.reset()
    fake_whatsapp.reset()
    yield
    assert_receipts_accepted(fake_twilio.receipts, when="during this spec")


@pytest.fixture(params=STUBBED_CHANNELS)
def channel_case(
    request: pytest.FixtureRequest,
    channel_stack: TaiStack,
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
) -> ChannelCase:
    stub = {"telegram": fake_telegram, "slack": fake_slack, "twilio": fake_twilio}[request.param]
    return CASE_CLASSES[request.param](channel_stack, stub)  # type: ignore[arg-type]
