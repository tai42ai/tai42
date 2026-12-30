"""The check of a record's pointer at a sandbox profile, made where the record is saved."""

from __future__ import annotations

from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile


async def refuse_sandbox_profile(name: str, owner: str) -> None:
    """Refuse a record of ``owner`` naming a sandbox profile ``name`` it may not use, with the member as ``field``."""
    try:
        await resolve_sandbox_profile(name, owner=owner)
    except (RecordOutOfReachError, HeldNameGoneError) as exc:
        text = f"sandbox_profile {name} is not yours or does not exist"
        raise BadRequestError(text, extra={"field": "sandbox_profile"}) from exc
    except RecordDisabledError as exc:
        raise BadRequestError(str(exc), extra={"field": "sandbox_profile"}) from exc


__all__ = ["refuse_sandbox_profile"]
