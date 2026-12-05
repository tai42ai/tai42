"""The ``Stripe-Signature`` header value a Stripe webhook delivery carries."""

from __future__ import annotations

import hashlib
import hmac


def stripe_signature(secret: bytes, body: bytes, *, timestamp: int) -> str:
    """The ``Stripe-Signature`` value over ``"<timestamp>.<body>"``, as Stripe's verifier recomputes it."""
    digest = hmac.new(secret, f"{timestamp}".encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


__all__ = ["stripe_signature"]
