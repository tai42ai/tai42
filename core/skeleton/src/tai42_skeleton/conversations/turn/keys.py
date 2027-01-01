"""Deterministic address, rate-bucket and throttle-source key derivation.

Pure string functions: every conversation key a door computes is derived here, so the
rate bucket and the redeem-throttle scope stay one canonical shape. Thread ids are built
in :mod:`tai42_skeleton.conversations.thread_ids`.
"""

from __future__ import annotations

import json
from urllib.parse import quote, unquote

from tai42_contract.conversations import ConversationDoor, conversation_door_kind


def _api_client_address(caller_principal: str, address: str) -> str:
    """The API door's address slot: its acting principal joined to the caller-supplied end-user id.

    The principal is percent-encoded, so it holds no ``/`` and the join is
    unambiguous for any pair; two principals naming one end user get two addresses.
    """
    return f"{quote(caller_principal, safe='')}/{address}"


def _api_address_principal(client_address: str) -> str | None:
    """The principal an API door's address slot names, the inverse of :func:`_api_client_address`; ``None`` for none."""
    principal, joined, _ = client_address.partition("/")
    return unquote(principal) if joined else None


def _channel_bucket_key(route_name: str, cap_key: str) -> str:
    """The channel door's rate-bucket key.

    ``cap_key`` is the party the door named as accountable — a provider-attested
    address, or a self-minting door's network client bucket — and the route scopes it
    so two routes never share a budget.
    """
    return f"{route_name}|{cap_key}"


def _api_bucket_key(route_name: str, caller_principal: str) -> str:
    """The API door's rate-bucket key.

    It is the acting PRINCIPAL, not the composed address, whose cardinality the
    caller still chooses.
    """
    return f"{route_name}|caller:{caller_principal}"


def _reaction_bucket_key(route_name: str, cap_key: str) -> str:
    """The rate-bucket key of the message reactions of ``cap_key``, the party :func:`_channel_bucket_key` takes.

    A route name holds no ``:``, so it never meets a door's ``<route>|…`` key.
    """
    return f"reaction:{route_name}|{cap_key}"


def _deferred_bucket_key(thread_id: str) -> str:
    """The rate-bucket key of the conversation a deferred call's turn enters, whatever its route and door.

    A route name holds no ``:``, so it never meets a door's ``<route>|…`` key.
    """
    return f"thread:{thread_id}"


def _throttle_source_key(door: ConversationDoor, accountable: str) -> str:
    """The redeem-throttle SOURCE scope: the DOOR-QUALIFIED accountable party.

    Never the conversation address (whose cardinality the caller freely chooses).
    Same accountability model the rate caps use — the api door keys on its
    acting ``caller_principal`` (:func:`_api_bucket_key`), the channel door on
    the provider-attested ``cap_key`` (:func:`_channel_bucket_key``). A deterministic
    JSON array (no delimiter joining) whose leading door-kind element keeps an api
    principal string and a channel value from ever colliding, and whose accountable
    part an attacker cannot rotate per attempt — so the lock actually arms against a
    brute-force run.
    """
    return json.dumps([conversation_door_kind(door), accountable], separators=(",", ":"))
