"""Redis value coercion and the stored request and answer JSON.

The bytes/str normalizer, the request and answer JSON every write path stores, and the
state-hash-to-model reader shared by every read path.
"""

from __future__ import annotations

from typing import Literal, cast, overload

from pydantic import BaseModel
from pydantic_core import from_json
from tai42_contract.interactions import InteractionRequest, InteractionResponse, InteractionState

from tai42_skeleton.utils.finite_json import UnstorableJsonError, finite_model_json


@overload
def as_str(value: None) -> None: ...
@overload
def as_str(value: str | bytes | bytearray) -> str: ...
def as_str(value: str | bytes | bytearray | None) -> str | None:
    """Normalize a redis value to ``str`` whether the client decodes or not."""
    if value is None:
        return None
    return value.decode() if isinstance(value, (bytes, bytearray)) else value


def _readable_json(model: BaseModel, subject: str) -> str:
    """``model`` as its stored JSON; ``UnstorableJsonError`` naming ``subject`` where the store's reads cannot parse it.

    A non-finite float in it raises that error's own ``NonFiniteNumberError``.
    """
    try:
        stored = finite_model_json(model, subject)
        from_json(stored)
    except UnstorableJsonError:
        raise
    except ValueError as exc:
        raise UnstorableJsonError(f"{subject} cannot be stored and read back: {exc}") from exc
    return stored


def request_json(request: InteractionRequest) -> str:
    """``request`` as its stored JSON; one the store cannot hold and read back raises ``UnstorableJsonError``."""
    return _readable_json(request, f"the request of interaction {request.interaction_id!r}")


def response_json(response: InteractionResponse) -> str:
    """``response`` as its stored JSON; one the store cannot hold and read back raises ``UnstorableJsonError``."""
    return _readable_json(response, f"the answer of interaction {response.interaction_id!r}")


def state_from_raw(raw: dict[str | bytes, str | bytes]) -> InteractionState | None:
    """Build an ``InteractionState`` from a raw state-hash mapping.

    Reads the mapping ``HGETALL`` returns, or ``None`` when the hash is empty
    (missing/expired).
    """
    if not raw:
        return None
    fields = {as_str(k): as_str(v) for k, v in raw.items()}
    request = InteractionRequest.model_validate_json(fields["request"])
    response_json = fields.get("response")
    response = InteractionResponse.model_validate_json(response_json) if response_json else None
    return InteractionState(
        # Pydantic validates the stored status against the Literal at runtime.
        status=cast("Literal['pending', 'answered', 'withdrawn']", fields["status"]),
        group_id=fields["group_id"],
        request=request,
        response=response,
        withdrawn_cause=fields.get("withdrawn_cause"),
    )
