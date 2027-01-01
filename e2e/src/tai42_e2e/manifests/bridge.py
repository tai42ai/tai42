"""The bridge stack profile and its per-medium env."""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tai42_e2e.manifests.agent_templates import agent_kind_row
from tai42_e2e.manifests.channels import (
    _CALLBACK_DOOR_ENV,
    CHANNELS_PROBE_INTERVAL_SECONDS,
    _require_stub,
    _slack_channel_env,
    _telegram_channel_env,
    _twilio_channel_env,
    _web_channel_env,
)
from tai42_e2e.manifests.connectors import _connector_rows, connector_keys_env, packaged_installed_connector
from tai42_e2e.manifests.feature_env import (
    PUBLIC_HOST,
    STUB_CHANNEL_MODULE,
    _base_env,
    _memory_checkpoint_env,
    _switch,
)
from tai42_e2e.manifests.neutral_accounts import with_accounts_sign_in
from tai42_e2e.manifests.sessions import SANDBOX_FAKE_MODULE
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _MEDIA_CONVERSION_TOOL_ENTRIES,
    _PROJECTED_API_TOOLS,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology
from tai42_e2e_kinds.names import FAKE_KIND_MODULE

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# Twilio deployment numbers (a connection's account = the number we are texted
# at). A and B are two numbers under the one fake account — the multi-identity leg.
BRIDGE_TWILIO_FROM = "+15550100001"


BRIDGE_TWILIO_FROM_B = "+15550100002"


# The human on the far end of a twilio conversation (the ``client_address``). Doubles as the
# ask default recipient so a pending ask and a bridge turn share one number pair.
BRIDGE_TWILIO_CLIENT = "+15559001111"


BRIDGE_TWILIO_CLIENT_B = "+15559002222"


# Two more WhatsApp phone_number_ids beside the default account's.
BRIDGE_WHATSAPP_PHONE_ID_B = "222000222000222"


BRIDGE_WHATSAPP_PHONE_ID_C = "333000333000333"


# The human wa_id on the far end (the ``client_address``); allowlisted so an ask over
# whatsapp can deliver to it.
BRIDGE_WHATSAPP_CLIENT = "15559003333"


# A person the bare WhatsApp profile's recipient list admits, and the list's entry for them as an operator types it.
BRIDGE_WHATSAPP_LISTED_CLIENT = "16505550147"


BRIDGE_WHATSAPP_LISTED_ENTRY = "+1 (650) 555-0147"


# Cost-cap bounds: max concurrent turns per worker; max turns per client_address per hour.
BRIDGE_MAX_CONCURRENT_TURNS = 4


BRIDGE_PER_ADDRESS_TURNS_PER_HOUR = 5


# Live-caller sync-door acquire bound, pinned LOW: a bounded door contending for a thread an
# in-flight turn on the sibling worker still holds refuses with a fast, deterministic
# ThreadBusyError (503) instead of waiting out the 30s default. Only fires under contention —
# an uncontended door acquires immediately regardless of this value.
BRIDGE_SYNC_DOOR_WAIT_SECONDS = 2


# The states outbox drain bound, pinned BELOW the twilio send timeout so a turn waiting on a reply
# whose send the stub holds open times out on the drain, not after the held send has failed.
BRIDGE_STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS = 8


# Media-ingest bounds for the inbound-media suites, pinned SMALL so the over-cap image case uses a
# small body (a few KB over the cap) instead of multi-MB fixtures, while a tiny valid PNG/PDF
# clears it. The reaper interval is pinned LOW so a retention-reaper pass lands within a test.
BRIDGE_MEDIA_INGEST_MAX_IMAGE_BYTES = 8192


BRIDGE_MEDIA_INGEST_REAPER_INTERVAL_SECONDS = 1


# Media-ingest bounds for the WEB upload suite. The image cap is pinned SMALL (so a slightly-over PNG
# is a few KB, not multi-MB), and the other kinds are pinned so ``max_cap`` — which the web upload
# door declares as its request-body bound — is small enough that a body a few KB larger is refused by
# the body-limit backstop BEFORE it reaches the door, while an over-image-cap PNG UNDER that bound
# still reaches the ingest seam and is refused there.
WEB_MEDIA_INGEST_MAX_IMAGE_BYTES = 8192


WEB_MEDIA_INGEST_MAX_OTHER_BYTES = 16384


# Seconds an unreferenced upload is held PENDING before its horizon lapses (bind refuses, the reaper
# reclaims it), pinned SHORT on the EXPIRY stack only so that leg lands within a test; the reaper
# cadence pinned LOW there so its reclamation does too. Every other web-media leg keeps the operator
# default, so an upload followed by a send never races the reaper.
WEB_MEDIA_EXPIRY_PENDING_TTL_SECONDS = 3


WEB_MEDIA_EXPIRY_REAPER_INTERVAL_SECONDS = 1


# The working-signal profile's hard ceiling on ONE stretch of the refresh loop, pinned LOW on
# the CAPPED leg so the ceiling ends the stretch after a couple of refreshes even on a long-held
# turn: the indicator is cleared and the loop waits dormant until the turn ends — the observable
# a low ``CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS`` produces.
WORKING_SIGNAL_CAPPED_MAX_SECONDS = 1.2

# The vendor-indicator lifetime the ``stub_working`` channel advertises on a working-signal
# profile (carried to the SUT as ``E2E_WORKING_SIGNAL_EXPIRY_SECONDS``), in seconds — short so a
# few-second turn crosses several refresh intervals.
WORKING_SIGNAL_STUB_EXPIRY_SECONDS = 2.0


# Every channel a working-signal profile can deliver a bridged answer on needs a split cap, or
# the send fails as a config error. The vendor mediums keep their platform defaults; the two
# stub channels are added so the loop's counting stub delivers its turn's answer.
_WORKING_SIGNAL_MAX_MESSAGE_CHARS = {
    "twilio": 1600,
    "telegram": 4096,
    "slack": 40000,
    "whatsapp": 4096,
    "web": 8000,
    "stub_working": 8000,
    "stub_working_off": 8000,
}


def _bridge_whatsapp_env(res: StackResources, *, real: bool) -> dict[str, str]:
    if real:
        # HARNESS-MAP: TEST_TO is the allowlisted wa_id; the VERIFY_TOKEN is operator-set
        # (shared with Meta's dashboard subscription). No API_BASE_URL (plugin default =
        # real graph.facebook.com).
        return {
            "CHANNEL_WHATSAPP_APP_SECRET": os.environ["CHANNEL_WHATSAPP_APP_SECRET"],
            "CHANNEL_WHATSAPP_VERIFY_TOKEN": os.environ["CHANNEL_WHATSAPP_VERIFY_TOKEN"],
            "CHANNEL_WHATSAPP_REDIS_URL": res.redis_url,
            "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS": os.environ["CHANNEL_WHATSAPP_TEST_TO"],
        }
    return {
        "CHANNEL_WHATSAPP_APP_SECRET": secrets.token_hex(16),
        "CHANNEL_WHATSAPP_VERIFY_TOKEN": secrets.token_hex(16),
        # The connector offers its sign-up way only where the app and its sign-up configuration are named.
        "CHANNEL_WHATSAPP_APP_ID": "900000000000001",
        "CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID": "900000000000002",
        "CHANNEL_WHATSAPP_API_BASE_URL": _require_stub(res.whatsapp_api_base_url, "whatsapp"),
        "CHANNEL_WHATSAPP_REDIS_URL": res.redis_url,
        "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS": BRIDGE_WHATSAPP_CLIENT,
        # The business key pair, fresh per stack, an endpoint-driven form (a reacting or
        # shape-checked one) publishes and is served with: a number's connect registers its
        # public half, and the legs encrypt their data-endpoint requests to it.
        "CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY": _fresh_flow_private_key(),
    }


def _fresh_flow_private_key() -> str:
    """A new RSA-2048 private key as unencrypted PKCS#8 PEM."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _bridge_channel_env(res: StackResources) -> dict[str, str]:
    """The twilio + whatsapp + web ``CHANNEL_*`` env for the bridge profile: whatsapp's random
    per-stack inbound secret, the API base URL pointed at that medium's recording stub, the
    correlation store on this stack's Redis DB, and the ask recipient policy (a default twilio
    recipient; an allowlisted whatsapp wa_id). No account stands in it: each is connected after boot.

    twilio / whatsapp are independently mock-or-real (``TAI_E2E_REAL``): a real medium
    drops its stub base URL (plugin default = live vendor) and reads its test recipient from
    the operator template. web has no vendor at all, so it is always real."""
    switch = _switch()
    env = _twilio_channel_env(
        res,
        real=switch.is_real("twilio"),
        default_recipient=BRIDGE_TWILIO_CLIENT,
        allowed_recipients=(BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_CLIENT_B),
    )
    env.update(_bridge_whatsapp_env(res, real=switch.is_real("whatsapp")))
    env.update(_web_channel_env(res))
    return env


def build_bridge_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + backend + metrics, access control ON — the messaging-bridge home.

    Carries the redis conversations backend (``CONVERSATIONS_REDIS_URL``), the memory
    checkpoint provider (conversation continuity lives in the serve worker that ran the
    turn, so a spec pins its inbound fires to one replica), the twilio + whatsapp + web
    channel plugins (twilio/whatsapp outbound pointed at their in-process stubs; web has no
    vendor — its public chat page, message route and SSE stream ARE the medium), and the twilio and
    whatsapp connectors with the routers their accounts are connected through. Access control is ON so
    the API door resolves a caller principal and the turn runs AS a route's bound execution
    key; the ``bridge_stack`` fixture seeds the root key + the public-channel-route
    table before boot. The backup router is mounted so a suite on this stack can read what the
    platform stored through a backup export: the ``versioned_documents`` section a preset save
    leaves (exported and restored), and the ``storage`` section the media ingest writes. The principals
    door is mounted so a suite on this stack makes an owner other than the root's, and the accounts
    provider is installed so a person signs in. The agents and
    sessions families are mounted with the fake kind over the fake sandbox provider, so a route whose
    ``agent`` target names a template of the fake kind opens a session per address, whose turn answers
    its input's text back; the media door is mounted so an api door message names the uploads its
    attachments carry, and the media formats' door with the platform's reader and the fixture tools that
    convert, so a file is converted on its way."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "channel_modules": [
            "tai42_channel_twilio.register",
            "tai42_channel_whatsapp.register",
            "tai42_channel_web.register",
        ],
        "connectors": _connector_rows(
            [
                packaged_installed_connector("tai42_channel_twilio"),
                packaged_installed_connector("tai42_channel_whatsapp"),
            ]
        ),
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
            "tai42_skeleton.routers.conversations",
            "tai42_skeleton.routers.channels",
            "tai42_skeleton.routers.checkpoints",
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.principals",
            "tai42_skeleton.routers.notifications",
            "tai42_skeleton.routers.backup",
            "tai42_skeleton.routers.agents",
            "tai42_skeleton.routers.sessions",
            "tai42_skeleton.routers.media",
            "tai42_skeleton.routers.media_formats",
        ],
        "agents": [agent_kind_row(FAKE_KIND_MODULE)],
        "sandbox_module": SANDBOX_FAKE_MODULE,
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=True),
            *_builtin_entries(),
            # The pairing-code mint builtin, opted in as a tool[].module row exactly as a
            # deployment does: the bridge suite drives it as a tool-target route to prove the
            # {code, expires_at} contract end to end.
            {"title": "builtin-pairing", "module": "tai42_skeleton.tools.builtin.get_pairing_code"},
            # A run states its conversation's language.
            {"title": "builtin-language", "module": "tai42_skeleton.tools.builtin.conversation_language"},
            # A run shows or stops its conversation's working-on-it indicator.
            {"title": "builtin-working-signal", "module": "tai42_skeleton.tools.builtin.working_signal"},
            # The in-process conversation door tools (send_conversation_message / _event): a run
            # posts to a route or an existing thread under the deployment's own identity.
            {"title": "builtin-doors", "module": "tai42_skeleton.tools.builtin.doors"},
            *_MEDIA_CONVERSION_TOOL_ENTRIES,
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        # notify_user projects via ``api_tools``: the bridge suite drives it for the whatsapp
        # media/template and recipient-policy legs.
        "user_tools": ["ask", "notify_user", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env["CONVERSATIONS_REDIS_URL"] = res.redis_url
    env["CONVERSATIONS_PREFIX"] = f"{res.bus_namespace}:conversations"
    env.update(_memory_checkpoint_env())
    env.update(connector_keys_env(res))
    env.update(_bridge_channel_env(res))
    # Small delivery ceiling + backoff so an undeliverable answer reaches terminal ``failed`` fast.
    env["CONVERSATIONS_DELIVERY_MAX_ATTEMPTS"] = "2"
    env["CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS"] = "1"
    env["CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS"] = "1"
    # Cost caps pinned low: global in-flight-turn ceiling and per-address per-hour turn rate.
    env["CONVERSATIONS_MAX_CONCURRENT_TURNS"] = str(BRIDGE_MAX_CONCURRENT_TURNS)
    env["CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR"] = str(BRIDGE_PER_ADDRESS_TURNS_PER_HOUR)
    # Sync-door acquire bound pinned low so a cross-worker contended door refuses fast.
    env["CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS"] = str(BRIDGE_SYNC_DOOR_WAIT_SECONDS)
    env["STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS"] = str(BRIDGE_STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS)
    env.update(_CALLBACK_DOOR_ENV)
    switch = _switch()
    # A real inbound channel (twilio/whatsapp) mints the ask callback into its
    # outbound over the public origin instead of replica-B loopback; empty on all-mock.
    bridge_public_keys = ["TAI_PUBLIC_BASE_URL"] if any(switch.is_real(s) for s in ("twilio", "whatsapp")) else []
    config = StackConfig(
        name="bridge",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=True,
        replica_b_origin_env_keys=["TAI_PUBLIC_BASE_URL"],
        public_base_url_env_keys=bridge_public_keys,
        public_base_url=switch.public_base_url,
        # A sign-up way's flow signs the deployment origin and validates it against this list fail-closed.
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )
    return with_accounts_sign_in(config)


def build_bridge_publishing_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile that publishes: the publications router over the publish domain ``PUBLIC_HOST``, its own
    public address being an IP address, and the limits router, whose door gives a person the grant to publish without
    going live."""
    base = build_bridge_stack(res, variants)
    manifest = {
        **base.manifest,
        "routers_modules": [
            *base.manifest["routers_modules"],
            "tai42_skeleton.routers.publications",
            "tai42_skeleton.routers.limits",
        ],
    }
    env = {**base.env, "TAI_PUBLICATIONS_DOMAIN": PUBLIC_HOST}
    return dataclasses.replace(base, name="bridge-publishing", manifest=manifest, env=env)


def build_whatsapp_bare_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile as a deployment that set no forms key runs it: a number connects without one, and a form
    that needs the data endpoint cannot be drawn. Its recipient list holds an entry typed with marks, and each
    account's credential is probed every ``CHANNELS_PROBE_INTERVAL_SECONDS``."""
    base = build_bridge_stack(res, variants)
    env = {
        **base.env,
        "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS": BRIDGE_WHATSAPP_LISTED_ENTRY,
        "CHANNELS_PROBE_INTERVAL_SECONDS": str(CHANNELS_PROBE_INTERVAL_SECONDS),
    }
    del env["CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY"]
    return dataclasses.replace(base, name="whatsapp-bare", env=env)


def build_route_park_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile with its web route doors parking caller asks in-process.

    - only the ``web`` channel: its public chat page + SSE stream ARE the medium a route's notice is
      read back on;
    - NO backend worker and NO metrics process: the turn engine, the delivery machine and the expiry
      reaper are plain ``asyncio`` tasks and the probe tools are entered with no backend branches, so
      the module that drives it is ``backendless``.

    Access control stays ON, as on the bridge profile, so the turn runs AS the route's runs_as key."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "channel_modules": ["tai42_channel_web.register"],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.conversations",
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.agents",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env["CONVERSATIONS_REDIS_URL"] = res.redis_url
    env["CONVERSATIONS_PREFIX"] = f"{res.bus_namespace}:conversations"
    env.update(_memory_checkpoint_env())
    env.update(_web_channel_env(res))
    # Pin the expiry reaper cadence low so a park killed on expiry resolves in seconds rather than
    # on the 30s default; a live park with a far deadline is unaffected.
    env["INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS"] = "1"
    # Small delivery ceiling + backoff so an undeliverable answer reaches terminal fast.
    env["CONVERSATIONS_DELIVERY_MAX_ATTEMPTS"] = "2"
    env["CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS"] = "1"
    env["CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS"] = "1"
    return StackConfig(
        name="route-park",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=False,
        auth=True,
        replica_b_origin_env_keys=["TAI_PUBLIC_BASE_URL"],
    )


# The Twilio number tools, each a module of its own.
_NUMBER_TOOLS = ("list_twilio_numbers", "get_twilio_number_webhook", "set_twilio_number_webhook")

# The WhatsApp template tools and the one that subscribes the app, each a module of its own.
_WHATSAPP_TOOLS = (
    "register_whatsapp_template",
    "list_whatsapp_templates",
    "delete_whatsapp_template",
    "subscribe_whatsapp_app",
)


def build_media_bridge_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile carrying ALL FOUR vendor channels — telegram + slack alongside
    twilio + whatsapp (and web) — for the inbound-media bridge and unsupported-inbound suites.

    Identical to :func:`build_bridge_stack` (backend + metrics + the redis conversations backend +
    the hooks manager an unsupported event is observed through) with the telegram + slack channel
    plugins and their connectors added, the Twilio number tools and the WhatsApp template tools, so one stack
    bridges a media inbound to a turn AND replies + emits the platform rejection event on every channel. A connected
    bot's ``setWebhook`` builds its inbound-door URL from ``TAI_PUBLIC_BASE_URL``, which the base stack already
    fills with replica B's origin; the shared ``^/api/channels/.*$`` public route already covers the
    telegram + slack inbound doors."""
    base = build_bridge_stack(res, variants)
    switch = _switch()
    manifest = {
        **base.manifest,
        "channel_modules": [
            *base.manifest["channel_modules"],
            "tai42_channel_telegram.register",
            "tai42_channel_slack.register",
        ],
        "connectors": [
            *base.manifest["connectors"],
            *_connector_rows(
                [
                    packaged_installed_connector("tai42_channel_telegram"),
                    packaged_installed_connector("tai42_channel_slack"),
                ]
            ),
        ],
        "tools": [
            *base.manifest["tools"],
            *(
                {"title": name, "module": f"tai42_tools_twilio.tools.{name}", "connector": "twilio"}
                for name in _NUMBER_TOOLS
            ),
            *(
                {"title": name, "module": f"tai42_tools_whatsapp.tools.{name}", "connector": "whatsapp"}
                for name in _WHATSAPP_TOOLS
            ),
        ],
    }
    # The blob provider the ingest chokepoint writes through is already live on the base stack (its
    # ``storage_module`` = ``variants.storage.module`` registers ``tai42_storage_local``, rooted at
    # ``STORAGE_LOCAL_ROOT_PATH`` from ``_base_env``); this profile only pins the ingest caps + the
    # reaper cadence the media suites need.
    env = {
        **base.env,
        **_telegram_channel_env(res, real=switch.is_real("telegram")),
        **_slack_channel_env(res, real=switch.is_real("slack")),
        "MEDIA_INGEST_MAX_IMAGE_BYTES": str(BRIDGE_MEDIA_INGEST_MAX_IMAGE_BYTES),
        "MEDIA_INGEST_REAPER_INTERVAL_SECONDS": str(BRIDGE_MEDIA_INGEST_REAPER_INTERVAL_SECONDS),
    }
    return dataclasses.replace(
        base,
        name="media-bridge",
        manifest=manifest,
        env=env,
    )


def build_media_bridge_no_store_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The media-bridge profile with NO blob provider registered — the store-unavailable leg.

    Identical to :func:`build_media_bridge_stack` but with the ``storage_module`` dropped from the
    manifest, so the storage registry stays dead by default and the ingest chokepoint raises
    ``MediaStoreUnavailableError`` — the channel then rejects the media with the
    ``could_not_receive`` notice + event. Every other seam (channels, conversations backend, hooks)
    is unchanged, so only the missing provider drives the outcome."""
    base = build_media_bridge_stack(res, variants)
    manifest = {key: value for key, value in base.manifest.items() if key != "storage_module"}
    return dataclasses.replace(base, name="media-bridge-nostore", manifest=manifest)


def build_web_media_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile tuned for the WEB inbound-media (upload door + attachment bridging) suite.

    Identical to :func:`build_bridge_stack` (the web channel + its public chat routes, the redis
    conversations backend a bridged turn accepts into, and the ``storage_module`` blob provider the
    ingest chokepoint writes through — already live on the base stack) with only the ``MEDIA_INGEST_*``
    byte caps pinned: every per-kind cap is small so the upload door's declared body bound
    (``max_cap``) is small. The pending-upload TTL and the reaper cadence stay at the operator
    defaults, so an upload followed by a send never races the reaper; the expiry leg runs on
    :func:`build_web_media_expiry_stack`."""
    base = build_bridge_stack(res, variants)
    env = {
        **base.env,
        "MEDIA_INGEST_MAX_IMAGE_BYTES": str(WEB_MEDIA_INGEST_MAX_IMAGE_BYTES),
        "MEDIA_INGEST_MAX_AUDIO_BYTES": str(WEB_MEDIA_INGEST_MAX_OTHER_BYTES),
        "MEDIA_INGEST_MAX_VIDEO_BYTES": str(WEB_MEDIA_INGEST_MAX_OTHER_BYTES),
        "MEDIA_INGEST_MAX_DOCUMENT_BYTES": str(WEB_MEDIA_INGEST_MAX_OTHER_BYTES),
        # The upload door charges its own ``channels_web_uploads`` limiter family; its stock 20/min +
        # 5 burst is below the many uploads the suite's specs make against the shared 127.0.0.1
        # bucket, so pin its windows high exactly as ``_web_channel_env`` pins ``channels_web`` — the
        # limiter stays ON, no leg's determinism rests on the operator defaults.
        "TAI_RATE_LIMIT_FAMILIES__CHANNELS_WEB_UPLOADS__LIMIT": "100000",
        "TAI_RATE_LIMIT_FAMILIES__CHANNELS_WEB_UPLOADS__BURST": "100000",
    }
    return dataclasses.replace(base, name="web-media", env=env)


def build_web_media_expiry_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The web-media profile with a SHORT pending-upload TTL — the unreferenced-upload expiry leg.

    Identical to :func:`build_web_media_stack` with the pending TTL pinned short so an unreferenced
    upload's horizon lapses within a test, and the reaper cadence pinned low so its reclamation does
    too. Kept apart from the shared profile because a short TTL races every upload-then-send leg
    against the reaper."""
    base = build_web_media_stack(res, variants)
    env = {
        **base.env,
        "MEDIA_INGEST_PENDING_TTL_SECONDS": str(WEB_MEDIA_EXPIRY_PENDING_TTL_SECONDS),
        "MEDIA_INGEST_REAPER_INTERVAL_SECONDS": str(WEB_MEDIA_EXPIRY_REAPER_INTERVAL_SECONDS),
    }
    return dataclasses.replace(base, name="web-media-expiry", env=env)


def build_working_signal_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile carrying the working-signal counting stub channels.

    Identical to :func:`build_bridge_stack` (access control ON, the redis conversations backend a
    bridged turn accepts into, the probe tools whose ``e2e_channel_inbound`` drives a stub inbound
    and whose ``e2e_overlap_probe`` holds a turn open) with the ``tai42_e2e_fixtures.stub_channel``
    module added, which registers ``stub_working`` (a vendor indicator the loop refreshes, its
    lifetime :data:`WORKING_SIGNAL_STUB_EXPIRY_SECONDS` passed as
    ``E2E_WORKING_SIGNAL_EXPIRY_SECONDS``) and ``stub_working_off`` (no indicator — the loop never
    starts). The two stub channels are added to ``CONVERSATIONS_MAX_MESSAGE_CHARS`` so a bridged
    answer on them delivers. The working-signal
    ceiling stays at the operator default, so the loop stops at the first outbound send, not the
    ceiling — the leg that proves the refresh-then-stop behaviour."""
    base = build_bridge_stack(res, variants)
    manifest = {
        **base.manifest,
        "channel_modules": [*base.manifest["channel_modules"], STUB_CHANNEL_MODULE],
    }
    env = {
        **base.env,
        "CONVERSATIONS_MAX_MESSAGE_CHARS": json.dumps(_WORKING_SIGNAL_MAX_MESSAGE_CHARS),
        "E2E_WORKING_SIGNAL_EXPIRY_SECONDS": str(WORKING_SIGNAL_STUB_EXPIRY_SECONDS),
    }
    return dataclasses.replace(base, name="working-signal", manifest=manifest, env=env)


def build_working_signal_capped_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The working-signal profile with a LOW refresh ceiling — the ceiling-caps-the-count leg.

    Identical to :func:`build_working_signal_stack` with ``CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS``
    pinned low, so the ceiling ends the stretch after a couple of refreshes even while the turn is
    still held open (the indicator is cleared and the loop waits dormant) — the count a long turn
    would otherwise keep growing is capped. Kept apart from
    the default-ceiling profile because a low ceiling would pre-empt that profile's stop-at-send
    leg."""
    base = build_working_signal_stack(res, variants)
    env = {
        **base.env,
        "CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS": str(WORKING_SIGNAL_CAPPED_MAX_SECONDS),
    }
    return dataclasses.replace(base, name="working-signal-capped", env=env)


def build_web_media_no_store_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The web-media profile with NO blob provider registered — the upload store-unavailable leg.

    Identical to :func:`build_web_media_stack` but with the ``storage_module`` dropped from the
    manifest, so the storage registry stays dead and the ingest chokepoint raises
    ``MediaStoreUnavailableError`` — the upload door then answers 503 ``media_store_unavailable``.
    Only the missing provider drives the outcome."""
    base = build_web_media_stack(res, variants)
    manifest = {key: value for key, value in base.manifest.items() if key != "storage_module"}
    return dataclasses.replace(base, name="web-media-nostore", manifest=manifest)
