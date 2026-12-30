"""The calls made to a fake vendor, and the answers a test sets for them in place of the vendor's own."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


@dataclass(frozen=True)
class VendorCall:
    """One call made to a fake vendor: its name, the credential it carried and what it asked."""

    name: str
    credential: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class VendorAnswer:
    """The JSON ``body`` and HTTP ``status`` a test has a fake vendor answer with."""

    body: dict[str, Any]
    status: int = 200


class VendorCalls:
    """Every call one fake vendor took, answered or refused, and the answers a test set.

    ``answers`` is keyed by the call's name and the credential it carries, so an answer set for one
    account reaches no other account of a shared stack; it stands until it is deleted or reset."""

    def __init__(self) -> None:
        self.made: list[VendorCall] = []
        self.answers: dict[tuple[str, str], VendorAnswer] = {}

    def reset(self) -> None:
        self.made.clear()
        self.answers.clear()

    def named(self, name: str, credential: str | None = None) -> list[VendorCall]:
        """The calls of ``name`` in order, those carrying ``credential`` alone where it is given."""
        return [call for call in self.made if call.name == name and credential in (None, call.credential)]

    def take(self, name: str, credential: str, payload: dict[str, Any]) -> JSONResponse | None:
        """Record one call; the answer a test set for it, or ``None`` where the vendor answers itself."""
        self.made.append(VendorCall(name=name, credential=credential, payload=payload))
        answer = self.answers.get((name, credential))
        return None if answer is None else JSONResponse(answer.body, status_code=answer.status)


def bearer_token(request: Request) -> str:
    """The Bearer token ``request`` carries, empty where it carries none."""
    return request.headers.get("authorization", "").removeprefix("Bearer ")
