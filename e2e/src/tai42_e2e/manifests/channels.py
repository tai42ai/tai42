"""The channel stack profiles, their per-medium env and the vendor accounts the harness connects."""

from __future__ import annotations

import os
import secrets
from typing import TYPE_CHECKING

from tai42_e2e.channel_stubs import SLACK_TEAM
from tai42_e2e.manifests.connectors import (
    _connector_rows,
    connector_keys_env,
    fake_item_connector,
    packaged_installed_connector,
)
from tai42_e2e.manifests.feature_env import _base_env, _memory_checkpoint_env, _switch
from tai42_e2e.manifests.neutral_accounts import with_accounts_sign_in
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _INTERACTIONS_ENTRY,
    _PROJECTED_API_TOOLS,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.topology import StackConfig, StackResources, Topology
from tai42_e2e_kinds.names import (
    LINE_CHANNEL,
    LINE_CHANNEL_MODULE,
    LINE_CONNECTOR,
    LINE_USER_MODULE,
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_MODULE,
)

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# The channel profile's per-medium recipient policy. In every medium the default
# recipient is deliberately absent from the allowlist: the allowlist gates only
# caller-supplied recipients, never the operator default, so a default-recipient send
# passing is itself the trusted-default proof.
TELEGRAM_DEFAULT_RECIPIENT = "910001"


TELEGRAM_ALLOWED_RECIPIENTS = ("910002", "910003")


# An ``@username`` recipient on the stub allowlist: Telegram resolves a send to it to a numeric chat.
TELEGRAM_ALLOWED_HANDLE = "@e2e_handle"


TELEGRAM_UNLISTED_RECIPIENT = "990009"


SLACK_DEFAULT_RECIPIENT = "C0DEFAULT0"


SLACK_ALLOWED_RECIPIENTS = ("C0ALLOWED1", "C0ALLOWED2")


SLACK_UNLISTED_RECIPIENT = "C0UNLISTED"


TWILIO_FROM = "+15559999999"


TWILIO_DEFAULT_RECIPIENT = "+15550000100"


TWILIO_ALLOWED_RECIPIENTS = ("+15550000200", "+15550000300")


TWILIO_UNLISTED_RECIPIENT = "+15559990009"


# The WhatsApp number the harness connects where a case names none (a ``phone_number_id``), and the messaging account a
# number belongs to where a case names none.
BRIDGE_WHATSAPP_PHONE_ID = "111000111000111"


BRIDGE_WHATSAPP_WABA_ID = "waba000111000111"


# The numeric id of the bot the harness connects where a case names none: the bot's account.
TELEGRAM_BOT_ID = "9900000000"


# The auth token that signs what the fake Twilio account posts: one per process, read by the connect and by the
# signer alike.
_TWILIO_AUTH_TOKEN = secrets.token_hex(16)


# How often every connection's credential is probed on the channel stacks, so a case reads a refusal within seconds.
CHANNELS_PROBE_INTERVAL_SECONDS = 1


# The web channel carries NO recipient policy of its own: it has no operator default and
# no allowlist, because a web "recipient" is not an operator-chosen address but the
# visitor's own session — a delivery names ``"<web route identity>:<visitor session id>"``
# and the cookie holding that id is the only credential that can read or answer it.
WEB_IDENTITY = "e2e-web-site"


# Concurrent SSE streams one visitor may hold on a web stack, pinned into the profile env
# so the stream-cap leg drives a number the harness owns rather than the plugin's default.
WEB_MAX_STREAMS_PER_VISITOR = 4


# How many times a visitor may re-answer ONE web question whose forward was refused or
# failed. No leg drives a lost forward, so this only has to stay clear of an accidental re-answer;
# pinned rather than inherited so the number the suite runs on is the harness's.
WEB_MAX_ANSWER_RETRIES = 50


# Bytes read from a web POST body before the door refuses with 413, pinned for the same
# reason: the body-cap leg reads this back instead of restating the plugin's default.
WEB_MAX_BODY_BYTES = 65536


# The channel seams whose real leg swaps the recording stub for the live vendor:
# each drops its ``CHANNEL_<X>_API_BASE_URL`` (the plugin default is the real vendor
# host), reads its test recipient from the operator template and connects the operator's account.
_CHANNEL_SEAMS = ("telegram", "slack", "twilio")


def channel_account_fields(channel: str, account: str | None = None) -> dict[str, str]:
    """The fields of ``channel``'s ``paste`` way that connect ``account``.

    MOCK: the harness's own values, the same through the process; ``None`` names the channel's one default account.
    A Slack token carries ``account``, and its workspace is the one the stub is told of that token.
    REAL: the operator's one account, whatever ``account`` names."""
    if _switch().is_real(channel):
        return {field: os.environ[name] for field, name in _OPERATOR_ACCOUNT_FIELDS[channel].items()}
    mock = {
        "whatsapp": {
            "phone_number_id": account or BRIDGE_WHATSAPP_PHONE_ID,
            "waba_id": BRIDGE_WHATSAPP_WABA_ID,
            "access_token": "e2e-whatsapp-access-token",
            "pin": "123456",
        },
        "telegram": {"bot_token": f"{account or TELEGRAM_BOT_ID}:e2e-telegram-bot-token"},
        "slack": {"bot_token": f"xoxb-{account or SLACK_TEAM}-e2e-slack-token"},
        "twilio": {
            "account_sid": "ACe2e00000000000000000000000000000",
            "auth_token": _TWILIO_AUTH_TOKEN,
            "from_number": account or TWILIO_FROM,
        },
    }
    return mock[channel]


# The operator's variable each field of a real account is read from.
_OPERATOR_ACCOUNT_FIELDS = {
    "whatsapp": {
        "phone_number_id": "CHANNEL_WHATSAPP_PHONE_NUMBER_ID",
        "waba_id": "CHANNEL_WHATSAPP_WABA_ID",
        "access_token": "CHANNEL_WHATSAPP_ACCESS_TOKEN",
        "pin": "CHANNEL_WHATSAPP_PIN",
    },
    "telegram": {"bot_token": "CHANNEL_TELEGRAM_BOT_TOKEN"},
    "slack": {"bot_token": "CHANNEL_SLACK_BOT_TOKEN"},
    "twilio": {
        "account_sid": "CHANNEL_TWILIO_ACCOUNT_SID",
        "auth_token": "CHANNEL_TWILIO_AUTH_TOKEN",
        "from_number": "CHANNEL_TWILIO_FROM",
    },
}


def _telegram_channel_env(res: StackResources, *, real: bool) -> dict[str, str]:
    if real:
        # HARNESS-MAP: TEST_CHAT_ID -> default + sole allowlisted recipient. No
        # API_BASE_URL (plugin default = real api.telegram.org); the webhook secret
        # is harness-minted (Telegram echoes whatever we register with setWebhook).
        chat = os.environ["CHANNEL_TELEGRAM_TEST_CHAT_ID"]
        return {
            "CHANNEL_TELEGRAM_WEBHOOK_SECRET": secrets.token_hex(16),
            "CHANNEL_TELEGRAM_REDIS_URL": res.redis_url,
            "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT": chat,
            "CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS": chat,
        }
    return {
        "CHANNEL_TELEGRAM_WEBHOOK_SECRET": secrets.token_hex(16),
        # The connector offers its sign-up way only where a manager bot is set.
        "CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN": "9900000001:e2e-telegram-manager-bot-token",
        "CHANNEL_TELEGRAM_API_BASE_URL": _require_stub(res.telegram_api_base_url, "telegram"),
        "CHANNEL_TELEGRAM_REDIS_URL": res.redis_url,
        "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT": TELEGRAM_DEFAULT_RECIPIENT,
        "CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS": ",".join((*TELEGRAM_ALLOWED_RECIPIENTS, TELEGRAM_ALLOWED_HANDLE)),
    }


def _slack_channel_env(res: StackResources, *, real: bool) -> dict[str, str]:
    if real:
        # HARNESS-MAP: TEST_CHANNEL_ID -> default + sole allowlisted recipient.
        # No API_BASE_URL (default = real slack.com).
        channel = os.environ["CHANNEL_SLACK_TEST_CHANNEL_ID"]
        return {
            "CHANNEL_SLACK_SIGNING_SECRET": os.environ["CHANNEL_SLACK_SIGNING_SECRET"],
            "CHANNEL_SLACK_REDIS_URL": res.redis_url,
            "CHANNEL_SLACK_DEFAULT_RECIPIENT": channel,
            "CHANNEL_SLACK_ALLOWED_RECIPIENTS": channel,
        }
    return {
        "CHANNEL_SLACK_SIGNING_SECRET": secrets.token_hex(16),
        "CHANNEL_SLACK_API_BASE_URL": _require_stub(res.slack_api_base_url, "slack"),
        "CHANNEL_SLACK_REDIS_URL": res.redis_url,
        "CHANNEL_SLACK_DEFAULT_RECIPIENT": SLACK_DEFAULT_RECIPIENT,
        "CHANNEL_SLACK_ALLOWED_RECIPIENTS": ",".join(SLACK_ALLOWED_RECIPIENTS),
    }


def _twilio_channel_env(
    res: StackResources,
    *,
    real: bool,
    default_recipient: str = TWILIO_DEFAULT_RECIPIENT,
    allowed_recipients: tuple[str, ...] = TWILIO_ALLOWED_RECIPIENTS,
) -> dict[str, str]:
    if real:
        # HARNESS-MAP: TEST_TO -> default + sole allowlisted recipient. No API_BASE_URL
        # (default = real api.twilio.com).
        to = os.environ["CHANNEL_TWILIO_TEST_TO"]
        return {
            "CHANNEL_TWILIO_REDIS_URL": res.redis_url,
            "CHANNEL_TWILIO_DEFAULT_RECIPIENT": to,
            "CHANNEL_TWILIO_ALLOWED_RECIPIENTS": to,
        }
    return {
        "CHANNEL_TWILIO_API_BASE_URL": _require_stub(res.twilio_api_base_url, "twilio"),
        "CHANNEL_TWILIO_REDIS_URL": res.redis_url,
        "CHANNEL_TWILIO_DEFAULT_RECIPIENT": default_recipient,
        "CHANNEL_TWILIO_ALLOWED_RECIPIENTS": ",".join(allowed_recipients),
    }


def _web_channel_env(res: StackResources) -> dict[str, str]:
    """The web channel's env — the same on every leg: it has no vendor, so there is no
    stub base URL to point at and no real/mock split. Its own store, the
    plain-http cookie relaxation (the harness serves the chat page over ``http``, and a
    ``Secure`` cookie is never stored there — every visitor would get a fresh session),
    and the limiter windows for its own public route family.

    ``/api/channels/web/*`` is a rate-limited PUBLIC family whose per-IP bucket collapses
    every harness client into one 127.0.0.1 entry, and one visitor action is several
    requests: a page load is the shell plus each bundle file it links, the stream-cap leg
    opens the per-visitor maximum at once, and the specs sharing one stack land in one
    window. The stock 120/min + 30/10s are not comfortably above that, so the windows are
    pinned high exactly as the interactions-callback family's are — the limiter stays ON,
    and no leg's determinism rests on the operator defaults. The per-visitor stream cap, the
    answer-retry cap and the POST body cap are pinned so their legs read them back off this
    env instead of restating the plugin's defaults."""
    return {
        "CHANNEL_WEB_REDIS_URL": res.redis_url,
        "CHANNEL_WEB_SESSION_COOKIE_SECURE": "false",
        "CHANNEL_WEB_MAX_STREAMS_PER_VISITOR": str(WEB_MAX_STREAMS_PER_VISITOR),
        "CHANNEL_WEB_MAX_ANSWER_RETRIES": str(WEB_MAX_ANSWER_RETRIES),
        "CHANNEL_WEB_MAX_BODY_BYTES": str(WEB_MAX_BODY_BYTES),
        "TAI_RATE_LIMIT_FAMILIES__CHANNELS_WEB__LIMIT": "100000",
        "TAI_RATE_LIMIT_FAMILIES__CHANNELS_WEB__BURST": "100000",
    }


def _require_stub(url: str | None, medium: str) -> str:
    """A MOCK medium needs its recording-stub base URL on resources (a REAL medium
    talks to the live vendor and needs none). A mock medium missing its stub is a
    mis-wired fixture, caught here rather than at boot."""
    if url is None:
        raise RuntimeError(f"a stack whose {medium} is mocked requires the {medium} stub base URL on resources")
    return url


def _channel_env(res: StackResources, variants: Variants) -> dict[str, str]:
    """The ``CHANNEL_*`` env for the channel profile: a random per-stack inbound secret, the API
    base URL pointed at that medium's recording stub, the correlation store on this stack's Redis
    DB, and the disjoint default/allowlist recipient policy. No account stands in it: each is
    connected after boot (:func:`channel_account_fields`). The public base URL is filled at boot
    with replica B's origin (see ``replica_b_origin_env_keys``).

    Each of telegram / slack / twilio is independently mock-or-real (``TAI_E2E_REAL``):
    a real medium drops its stub base URL (plugin default = live vendor) and reads its
    test recipient from the operator template. web has no vendor at all, so it is always real."""
    switch = _switch()
    env = _base_env(res, variants)
    env.update(connector_keys_env(res))
    env["CHANNELS_PROBE_INTERVAL_SECONDS"] = str(CHANNELS_PROBE_INTERVAL_SECONDS)
    env.update(_telegram_channel_env(res, real=switch.is_real("telegram")))
    env.update(_slack_channel_env(res, real=switch.is_real("slack")))
    env.update(_twilio_channel_env(res, real=switch.is_real("twilio")))
    env.update(_web_channel_env(res))
    env.update(_CALLBACK_DOOR_ENV)
    return env


# A web answer and an opened answer link post to the interactions callback door, whose per-IP
# rate limiter buckets all loopback traffic together. Its windows are pinned high so the
# shared 127.0.0.1 bucket never trips on test volume (the limiter stays ON).
_CALLBACK_DOOR_ENV = {
    "TAI_RATE_LIMIT_FAMILIES__INTERACTIONS_CALLBACK__LIMIT": "100000",
    "TAI_RATE_LIMIT_FAMILIES__INTERACTIONS_CALLBACK__BURST": "100000",
}


def _channel_public_keys(switch: HarnessSettings) -> list[str]:
    """The public-base-URL env keys the channel stack routes to ``E2E_PUBLIC_BASE_URL``
    when a channel is real inbound: the deployment's one public address
    (``TAI_PUBLIC_BASE_URL``), which carries telegram's setWebhook origin and the
    ask callback origin minted into a real medium's outbound. Empty on the all-mock
    default, so the loopback replica-B fill is unchanged.

    In a mixed run (one channel real, another mock) the one key carries the public
    origin for the whole stack, so the callback URL minted for a mock medium is
    public too; the mock door's signed origin is independent of the routed key."""
    if any(switch.is_real(seam) for seam in _CHANNEL_SEAMS):
        return ["TAI_PUBLIC_BASE_URL"]
    return []


def build_channel_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS, NO backend worker — the channel-plugin cross-worker loop home.

    Loads four channel plugins so one stack exercises telegram + slack + twilio + web:
    the first three each register a channel, a signed inbound door and the steps of their
    connector, installed here so their accounts are connected after boot; web registers its
    channel and its PUBLIC chat routes, whose credential is the visitor's session cookie.
    Two replicas give the deterministic act-on-A / inbound-on-B addressing the loop needs;
    ``run_backend=False`` makes the module honestly ``backendless``, so it runs on the default
    backend leg only. Auth off. Carries ``ask`` and ``notify_user`` plus the interactions
    callback door, the notifications read router and the connections and connectors routers.

    No conversations backend here, so web's message door (which bridges through
    ``conversations.accept``) has nothing to accept into: the web round trip through that
    door is the bridge suite's, and this stack carries web's ask/answer half only."""
    manifest = {
        "default_routers": "none",
        "channel_modules": [
            "tai42_channel_telegram.register",
            "tai42_channel_slack.register",
            "tai42_channel_twilio.register",
            "tai42_channel_web.register",
            # A deliver-and-notify channel that captures the form a notify_user send carries — the
            # fake path proving a delivered form's prefilled values and pages without a bot medium.
            "tai42_e2e_fixtures.stub_form_channel",
        ],
        "connectors": _connector_rows(
            [packaged_installed_connector(f"tai42_channel_{channel}") for channel in ("telegram", "slack", "twilio")]
        ),
        "routers_modules": [
            "tai42_skeleton.routers.health",
            "tai42_skeleton.routers.tools",
            "tai42_skeleton.routers.config",
            "tai42_skeleton.routers.interactions",
            "tai42_skeleton.routers.notifications",
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
        ],
        # A receipt that names no conversation's message is an event on the trace of its send.
        "monitoring_module": "tai42_e2e_fixtures.monitor_backend",
        # reload_config + notify_user project via ``api_tools``; ask loads as a builtin
        # module. So tools[] carries only the interactions entry.
        "tools": [_INTERACTIONS_ENTRY],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "notify_user", "reload_config"],
    }
    switch = _switch()
    return StackConfig(
        name="channel",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=_channel_env(res, variants),
        run_backend=False,
        run_metrics=False,
        auth=False,
        # Filled at boot with replica B's origin: the ask minted on A carries a callback
        # URL that resolves on B, and a connected bot's webhook points at B. Known only
        # once ports bind. A real inbound channel overrides its key to the public origin
        # (see ``public_base_url_env_keys``), so the vendor reaches it.
        replica_b_origin_env_keys=["TAI_PUBLIC_BASE_URL"],
        public_base_url_env_keys=_channel_public_keys(switch),
        public_base_url=switch.public_base_url,
        # A sign-up way's flow signs the deployment origin and validates it against this list fail-closed.
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )


def build_channel_accounts_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS, NO backend worker, access control ON with people signing in: the home of a channel's accounts.

    Loads the two fixture channels, each with its own connector installed, and the fake tool item that uses the
    line channel's connector. The connections, connectors, conversations and channels routers serve an account's
    connect, share and end and the routes that name it; the notifications router what an owner is told. Every
    account's credential is probed every ``CHANNELS_PROBE_INTERVAL_SECONDS``."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "channel_modules": [LINE_CHANNEL_MODULE, TWO_WAY_CHANNEL_MODULE],
        "extensions_modules": _EXTENSION_MODULES,
        "connectors": _connector_rows([fake_item_connector(LINE_CHANNEL), fake_item_connector(TWO_WAY_CHANNEL)]),
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.notifications",
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
            "tai42_skeleton.routers.conversations",
            "tai42_skeleton.routers.channels",
        ],
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            {"title": LINE_USER_MODULE, "module": LINE_USER_MODULE, "connector": LINE_CONNECTOR},
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "notify_user", "reload_config"],
    }
    env = {
        **_base_env(res, variants),
        **variants.identity.auth_provider_env(),
        **connector_keys_env(res),
        **_memory_checkpoint_env(),
        **_CALLBACK_DOOR_ENV,
        "ACCESS_CONTROL_ENABLE": "true",
        "CHANNELS_PROBE_INTERVAL_SECONDS": str(CHANNELS_PROBE_INTERVAL_SECONDS),
        "CONVERSATIONS_REDIS_URL": res.redis_url,
        "CONVERSATIONS_PREFIX": f"{res.bus_namespace}:conversations",
        # Small delivery ceiling + backoff so an undeliverable answer reaches terminal ``failed`` fast.
        "CONVERSATIONS_DELIVERY_MAX_ATTEMPTS": "2",
        "CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS": "1",
        "CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS": "1",
    }
    config = StackConfig(
        name="channel-accounts",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=False,
        auth=True,
        replica_b_origin_env_keys=["TAI_PUBLIC_BASE_URL"],
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )
    return with_accounts_sign_in(config)
