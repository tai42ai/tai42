"""The route entry gate: the explicit flag, hashed multi-use entry codes, and the per-client count of wrong codes."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

from tai42_kit.clients.impl.redis import glob_escape, queue_window_count, scan_iter
from tai42_kit.conversations.pending_reply import seconds_until

from tai42_channel_web.settings import web_settings
from tai42_channel_web.store.connection import _as_str, _now_iso, _redis

_GATE_PREFIX = "channel:web:entry_gate:"
_CODE_PREFIX = "channel:web:entry_code:"
_GATE_ON = "1"
# ``secrets.token_urlsafe(16)`` -> a 22-character urlsafe code (128 bits). The raw
# code exists only in flight (mint response, visitor URL); at rest it is its hash.
_ENTRY_CODE_BYTES = 16


@dataclass(frozen=True)
class EntryCode:
    """One minted entry code as the management door lists it.

    ``code_id`` is the sha256 hex the code is stored under — the raw code is never at rest.
    """

    code_id: str
    label: str | None
    created_at: str
    expires_at: str | None


@dataclass(frozen=True)
class RouteGate:
    """One web route's gate: the explicit flag and its codes, oldest first."""

    enabled: bool
    codes: list[EntryCode]


def _entry_gate_key(identity: str) -> str:
    return f"{_GATE_PREFIX}{identity}"


def _entry_code_key(identity: str, code_id: str) -> str:
    return f"{_CODE_PREFIX}{identity}:{code_id}"


def _entry_throttle_key(client_bucket: str) -> str:
    return f"channel:web:entry_throttle:{client_bucket}"


def _code_id(raw_code: str) -> str:
    return hashlib.sha256(raw_code.encode()).hexdigest()


def _entry_code_ttl(expires_at: datetime) -> int:
    """Whole seconds until ``expires_at``, refusing a past deadline — an already-dead code is never minted."""
    seconds = seconds_until(expires_at)
    if seconds <= 0:
        raise ValueError(f"entry code expires_at {expires_at.isoformat()} is not in the future")
    return seconds


def _encode_entry_code(code: EntryCode) -> str:
    return json.dumps({"label": code.label, "created_at": code.created_at, "expires_at": code.expires_at})


def _decode_entry_code(code_id: str, raw: str | bytes) -> EntryCode:
    data = json.loads(raw)
    return EntryCode(code_id=code_id, label=data["label"], created_at=data["created_at"], expires_at=data["expires_at"])


async def is_gate_enabled(identity: str) -> bool:
    """Whether ``identity``'s route is gated.

    The flag is EXPLICIT: an expired or revoked code never silently reopens a route.
    """
    async with _redis() as redis:
        return await redis.get(_entry_gate_key(identity)) == _GATE_ON


async def set_gate(identity: str, enabled: bool) -> None:
    """Turn the gate on (explicit flag) or off (delete the flag)."""
    async with _redis() as redis:
        if enabled:
            await redis.set(_entry_gate_key(identity), _GATE_ON)
        else:
            await redis.delete(_entry_gate_key(identity))


async def mint_entry_code(identity: str, label: str | None, expires_at: datetime | None) -> tuple[str, str]:
    """Mint a multi-use entry code for a gated route and return ``(raw_code, code_id)``.

    Only the hash is stored; the Redis TTL is set iff ``expires_at`` (expiry IS the TTL). A past
    ``expires_at`` raises ``ValueError`` — a dead code is never minted.
    """
    ttl = _entry_code_ttl(expires_at) if expires_at is not None else None
    raw_code = secrets.token_urlsafe(_ENTRY_CODE_BYTES)
    code_id = _code_id(raw_code)
    code = EntryCode(
        code_id=code_id,
        label=label,
        created_at=_now_iso(),
        expires_at=expires_at.astimezone(UTC).isoformat() if expires_at is not None else None,
    )
    async with _redis() as redis:
        await redis.set(_entry_code_key(identity, code_id), _encode_entry_code(code), ex=ttl)
    return raw_code, code_id


async def get_entry_code(identity: str, code_id: str) -> EntryCode | None:
    """The stored record for one code id, or ``None`` when it is unknown or expired."""
    async with _redis() as redis:
        raw = await redis.get(_entry_code_key(identity, code_id))
    if raw is None:
        return None
    return _decode_entry_code(code_id, raw)


async def _scan_records(pattern: str, prefix: str) -> AsyncIterator[tuple[str, str]]:
    """Each stored record under ``pattern``: its key after ``prefix``, and its value.

    A record gone between the SCAN and the GET is skipped.
    """
    async with _redis() as redis:
        async for key in scan_iter(redis, pattern):
            key_str = _as_str(key)
            raw = await redis.get(key_str)
            if raw is not None:
                yield key_str[len(prefix) :], _as_str(raw)


def _oldest_first(codes: list[EntryCode]) -> list[EntryCode]:
    return sorted(codes, key=lambda code: (code.created_at, code.code_id))


async def list_entry_codes(identity: str) -> list[EntryCode]:
    """Every live code for a route, oldest first.

    The identity is glob-escaped, so the ``MATCH`` cannot reach a sibling identity's keys.
    """
    records = _scan_records(f"{_CODE_PREFIX}{glob_escape(identity)}:*", f"{_CODE_PREFIX}{identity}:")
    return _oldest_first([_decode_entry_code(code_id, raw) async for code_id, raw in records])


async def list_gates() -> dict[str, RouteGate]:
    """Every web route with the gate flag set or a live code, keyed by identity."""
    enabled = {identity async for identity, raw in _scan_records(f"{_GATE_PREFIX}*", _GATE_PREFIX) if raw == _GATE_ON}
    codes: dict[str, list[EntryCode]] = {identity: [] for identity in enabled}
    async for key, raw in _scan_records(f"{_CODE_PREFIX}*", _CODE_PREFIX):
        # An identity carries no ':', so the first one ends it.
        identity, _, code_id = key.partition(":")
        codes.setdefault(identity, []).append(_decode_entry_code(code_id, raw))
    return {
        identity: RouteGate(enabled=identity in enabled, codes=_oldest_first(found))
        for identity, found in codes.items()
    }


async def replace_gate(identity: str, gate: RouteGate, stored: RouteGate | None) -> int:
    """Write ``gate`` as ``identity``'s whole gate in place of ``stored``; the number of its codes already expired.

    An expired code is not written; every other one ends at its own ``expires_at``. The write is one
    transaction, so a failure never leaves the route without the gate it had.
    """
    expired = 0
    async with _redis() as redis, redis.pipeline(transaction=True) as pipe:
        for code in stored.codes if stored is not None else []:
            pipe.delete(_entry_code_key(identity, code.code_id))
        if gate.enabled:
            pipe.set(_entry_gate_key(identity), _GATE_ON)
        else:
            pipe.delete(_entry_gate_key(identity))
        for code in gate.codes:
            ttl = seconds_until(datetime.fromisoformat(code.expires_at)) if code.expires_at is not None else None
            if ttl is not None and ttl <= 0:
                expired += 1
                continue
            pipe.set(_entry_code_key(identity, code.code_id), _encode_entry_code(code), ex=ttl)
        await pipe.execute()
    return expired


async def revoke_entry_code(identity: str, code_id: str) -> bool:
    """Delete a code; ``True`` when one existed (the management door 404s otherwise)."""
    async with _redis() as redis:
        return await redis.delete(_entry_code_key(identity, code_id)) > 0


async def check_entry_code(identity: str, raw_code: str) -> bool:
    """Whether the presented code is live for ``identity``.

    Lookup is BY HASH, so a constant-time compare buys nothing: no secret is byte-compared, and presence
    of the key is liveness (expiry is the TTL).
    """
    async with _redis() as redis:
        return await redis.get(_entry_code_key(identity, _code_id(raw_code))) is not None


async def entry_attempts_spent(client_bucket: str) -> bool:
    """Whether ``client_bucket`` has presented the window's cap of wrong codes."""
    async with _redis() as redis:
        count = await redis.get(_entry_throttle_key(client_bucket))
    return count is not None and int(count) >= web_settings().entry_attempts_per_window


async def count_wrong_entry(client_bucket: str) -> None:
    """Count one wrong code against ``client_bucket``; the first of a window fixes its end.

    The count and the counter's end are written in one transaction, so no counter is left without
    an end.
    """
    async with _redis() as redis, redis.pipeline(transaction=True) as pipe:
        queue_window_count(pipe, _entry_throttle_key(client_bucket), web_settings().entry_throttle_window_seconds)
        await pipe.execute()
