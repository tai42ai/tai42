"""GitHub webhook-signature verifier.

Authenticates an inbound delivery's ``X-Hub-Signature-256`` HMAC-SHA256 (over the
exact raw body, keyed by the shared secret). The secret is named by
``config["secret_env"]`` and read from the environment at verify time; a missing or
empty secret raises loudly so the door fails CLOSED. Standard-library only
(``hmac`` / ``hashlib``).
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any, override

from tai42_contract.webhooks import (
    ReplayDefense,
    SeenSetClaim,
    WebhookVerificationError,
    WebhookVerifier,
    header_value,
    positive_int_from_config,
    secret_from_config,
)

# A well-formed value is ``sha256=`` followed by 64 hex chars.
_SIGNATURE_HEADER = "X-Hub-Signature-256"
_SIGNATURE_PREFIX = "sha256="
_HEX_DIGEST_LEN = hashlib.sha256().digest_size * 2  # 64

# GitHub stamps each delivery with a stable UUID (identical across a manual
# redelivery of the same event), sends no timestamp, so replay is defended by a
# seen-set on this id.
_DELIVERY_HEADER = "X-GitHub-Delivery"
# How long a delivery id is remembered. GitHub carries no signed timestamp, so the
# seen-set is the ONLY replay defense — a longer window defends longer, bounded by
# the id storage it costs. One day by default; ``replay_window_seconds`` overrides.
_DEFAULT_REPLAY_WINDOW_SECONDS = 86400


class GitHubWebhookVerifier(WebhookVerifier):
    """Verifies a GitHub webhook delivery's ``X-Hub-Signature-256`` HMAC.

    Registered under the name ``"github"`` on the app handle's
    ``webhook_verifiers`` facet.
    """

    post_only = True

    async def verify(self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]) -> None:
        """Check ``X-Hub-Signature-256``: ``sha256=`` and the hex HMAC-SHA256 of the raw body under the secret."""
        secret = secret_from_config(config)

        signature = header_value(headers, _SIGNATURE_HEADER)
        if signature is None:
            raise WebhookVerificationError(f"missing {_SIGNATURE_HEADER} header")

        if not signature.startswith(_SIGNATURE_PREFIX):
            raise WebhookVerificationError(f"{_SIGNATURE_HEADER} is not prefixed {_SIGNATURE_PREFIX!r}")

        provided_hex = signature[len(_SIGNATURE_PREFIX) :]
        if len(provided_hex) != _HEX_DIGEST_LEN:
            raise WebhookVerificationError(f"{_SIGNATURE_HEADER} digest is not {_HEX_DIGEST_LEN} hex characters")
        # Reject a non-hex digest as an ordinary verification failure, not an unhandled parse error.
        try:
            provided_digest = bytes.fromhex(provided_hex)
        except ValueError as exc:
            raise WebhookVerificationError(f"{_SIGNATURE_HEADER} digest is not valid hex") from exc

        expected_digest = hmac.new(secret, body, hashlib.sha256).digest()

        # Constant-time compare so a mismatch position cannot be timed.
        if not hmac.compare_digest(provided_digest, expected_digest):
            raise WebhookVerificationError(f"{_SIGNATURE_HEADER} digest mismatch")

    @override
    def replay_defense(self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]) -> ReplayDefense:
        """Defend replay by a seen-set on the delivery's ``X-GitHub-Delivery`` UUID.

        GitHub sends no timestamp, so a captured validly-signed delivery would replay
        indefinitely; the delivery id is stable per event (and identical across a manual
        redelivery, which is the correct idempotent no-op). Fails CLOSED: a delivery with
        a valid signature but no delivery-id header cannot be deduped, so it is refused
        (:class:`WebhookVerificationError`) rather than dispatched undefended.
        """
        delivery_id = header_value(headers, _DELIVERY_HEADER)
        if not delivery_id:
            raise WebhookVerificationError(f"missing {_DELIVERY_HEADER} header")
        window = positive_int_from_config(config, "replay_window_seconds", _DEFAULT_REPLAY_WINDOW_SECONDS)
        return SeenSetClaim(key=f"github:{delivery_id}", ttl_seconds=window)


__all__ = ["GitHubWebhookVerifier"]
