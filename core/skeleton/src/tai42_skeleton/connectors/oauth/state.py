"""OAuth ``state`` for the Connectors flow.

Two parts:

- An HMAC-signed envelope carrying the single-use ``flow_id`` AND the originating
  deployment origin. The signature is the CSRF guard: the callback re-derives the
  HMAC and rejects a tampered or forged ``state``. Wire format::

      base64url(json({"f": flow_id, "o": origin})) + "." + hex(hmac_sha256(payload_b64, key))

  The HMAC is over the base64url payload string (not the decoded JSON) so the
  verifier never re-serialises JSON; :func:`decode` re-verifies it.

- A redis-backed transient store for the in-flight flow record (TTL 600s), an ``oauth``
  way's sign-in or an ``external`` way's, whose field values are sealed in it.
  Single-use: :func:`get_and_delete` removes the key on the call that returns
  it, so a replayed callback produces no second token write.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
from collections.abc import Mapping
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, TypeAdapter
from tai42_contract.connectors.service import FlowOperation
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.settings import connector_store_settings

logger = logging.getLogger(__name__)

_TTL_SECONDS = 600


# -- State envelope ----------------------------------------------------------


class StateInvalidError(ValueError):
    """The ``state`` envelope is malformed or tampered.

    Reported to clients as a generic mismatch; the reason is logged only.
    """


class DecodedState(BaseModel):
    """The verified contents of an OAuth ``state`` envelope.

    The single-use ``flow_id`` and the originating deployment ``origin`` the
    code came from.
    """

    flow_id: str
    origin: str


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def encode(*, flow_id: str, origin: str) -> str:
    """Encode ``flow_id`` + originating deployment ``origin`` into a signed envelope.

    Fails loudly if either is empty; a missing or malformed ``CONNECTORS_STATE_HMAC_KEY``
    raises :class:`~tai42_skeleton.connectors.oauth.crypto.ConnectorStateKeyConfigError`.
    """
    if not flow_id:
        raise ValueError("flow_id must be non-empty")
    if not origin:
        raise ValueError("origin must be non-empty")
    key = crypto.ensure_state_hmac_key()
    payload_json = json.dumps(
        {"f": flow_id, "o": origin},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    payload_b64 = _b64url_encode(payload_json)
    tag = hmac.new(key, payload_b64.encode("ascii"), sha256).hexdigest()
    return f"{payload_b64}.{tag}"


def decode(state: str) -> DecodedState:
    """Return the verified :class:`DecodedState` after HMAC verification.

    Raises :class:`StateInvalidError` on every failure of the envelope, logging a short reason
    code; the key's own failure raises as in :func:`encode`.
    """
    if not isinstance(state, str) or not state:
        raise StateInvalidError("state must be a non-empty string")

    parts = state.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        logger.warning("connectors: state rejected (bad_shape)")
        raise StateInvalidError("state envelope has wrong shape")
    payload_b64, tag_hex = parts

    key = crypto.ensure_state_hmac_key()
    expected = hmac.new(key, payload_b64.encode("ascii"), sha256).hexdigest()
    if not hmac.compare_digest(expected, tag_hex):
        logger.warning("connectors: state rejected (bad_hmac)")
        raise StateInvalidError("state HMAC mismatch")

    try:
        obj = json.loads(_b64url_decode(payload_b64))
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("connectors: state rejected (bad_payload)")
        raise StateInvalidError("state payload is not decodable") from exc
    if not isinstance(obj, dict):
        logger.warning("connectors: state rejected (non_object)")
        raise StateInvalidError("state payload is not a JSON object")

    flow_id = obj.get("f")
    if not isinstance(flow_id, str) or not flow_id:
        logger.warning("connectors: state rejected (missing_flow_id)")
        raise StateInvalidError("state payload missing flow_id")
    origin = obj.get("o")
    if not isinstance(origin, str) or not origin:
        logger.warning("connectors: state rejected (missing_origin)")
        raise StateInvalidError("state payload missing origin")
    return DecodedState(flow_id=flow_id, origin=origin)


# -- Flow state store --------------------------------------------------------


class _FlowState(BaseModel):
    """What every in-flight connect flow holds in redis until its callback, whatever its way's kind."""

    flow_id: str
    connector_id: str
    # The principal the connection is made for, and the way it is made under.
    owner: str
    way: str
    enabled_sub_services: list[str]
    return_url: str
    operation: FlowOperation
    reconnect_connection_id: str | None = None
    # The session's connect ask the flow's completion answers; None where the start named none.
    ask: str | None = None


class OAuthFlowState(_FlowState):
    """The in-flight sign-in of an ``oauth`` way."""

    kind: Literal["oauth"] = "oauth"
    requested_scopes: list[str]
    pkce_verifier: str
    # The provider redirect URI validated at authorize-start. Stored so the token
    # exchange re-sends it byte-identically (RFC 6749) instead of recomputing it
    # from the completion request's Origin header.
    redirect_uri: str
    # The issuer the login was started with, the protected resource it asks for (a discovered
    # sign-in only), the client it uses, and whether the server said it sends ``iss`` on the redirect.
    issuer: str
    resource: str | None = None
    client_id: str
    iss_required: bool = False


class ExternalFlowState(_FlowState):
    """The in-flight flow of an ``external`` way, on the page its connector's plugin serves."""

    kind: Literal["external"] = "external"
    # The values the person filled the way's fields with, as :func:`seal_fields` seals them to this flow.
    sealed_fields: str

    def fields(self) -> dict[str, SecretStr]:
        """The way's field values, opened."""
        plaintext = crypto.decrypt(base64.b64decode(self.sealed_fields, validate=True), aad=_fields_aad(self.flow_id))
        return {key: SecretStr(value) for key, value in json.loads(plaintext).items()}


FlowState = OAuthFlowState | ExternalFlowState

_FLOW_STATE: TypeAdapter[FlowState] = TypeAdapter(Annotated[FlowState, Field(discriminator="kind")])


def _fields_aad(flow_id: str) -> str:
    return f"connect-flow:{flow_id}"


def seal_fields(flow_id: str, fields: Mapping[str, SecretStr]) -> str:
    """Seal an ``external`` way's field values to the flow ``flow_id``, for :attr:`ExternalFlowState.sealed_fields`."""
    plaintext = json.dumps({key: value.get_secret_value() for key, value in fields.items()})
    return base64.b64encode(crypto.encrypt(plaintext.encode("utf-8"), aad=_fields_aad(flow_id))).decode("ascii")


def _key(flow_id: str) -> str:
    return f"{connector_store_settings().key_prefix}flow:{flow_id}"


async def put(state: FlowState) -> None:
    """Write a flow record with the standard TTL.

    ``flow_id`` is a fresh uuid4, so the key is always new.
    """
    async with client_ctx(RedisClient, connector_store_settings().redis) as redis:
        await redis.set(_key(state.flow_id), state.model_dump_json(), ex=_TTL_SECONDS)


async def get_and_delete(flow_id: str) -> FlowState | None:
    """Pop the flow record (single-use). Returns ``None`` if expired or absent."""
    async with client_ctx(RedisClient, connector_store_settings().redis) as redis:
        pipe = redis.pipeline()
        pipe.get(_key(flow_id))
        pipe.delete(_key(flow_id))
        raw, _ = await pipe.execute()
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return _FLOW_STATE.validate_json(raw)
