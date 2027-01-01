"""Operations for the access-control keys/scopes surface.

The authed doors the Studio's API-keys settings tab consumes, projected from one
declaration.

The operations of the access-control keys/scopes surface: the scope
catalog + CRUD, the route catalog, the public-route pins, the key CRUD (create /
edit / revoke), one-time claim-link creation, the mint-capability + role reads, the
caller's own capability projection (``get_me``), the fail-closed condition validator,
and the admin-only policy version-history + rollback. Most route their core work
through the access-control ``management`` module; ``create_claim_link`` delegates to
:mod:`~tai42_skeleton.access_control.claim_links` and ``get_me`` to
:mod:`~tai42_skeleton.access_control.projection`. Every one declares the
``access-control`` tag, so each one but ``get_me`` is tier-2 (default-excluded from the
MCP surface, includable by an explicit ``api_tools.include``) by the projection module's
feature-tag predicate — no ``authority_changing`` flag needed. ``get_me`` is
tier-1 (``caller_context=True``, NEVER projectable): its params are the caller's own
edge-derived identity, which an MCP caller could supply to spoof another principal.

**Owner-aware ownership rules.** The caller is resolved from the request-scoped
``user_id`` contextvar and classified admin/non-admin: admin iff a condition-free
``"*"`` policy that is not itself an owned key. A non-admin may create only self-owned
keys with scopes ⊆ its own; may edit/revoke only keys it owns; and sees only its own
keys in ``tokens-payload``. An owned key can mint nothing. A key's owner claim is
immutable through the edit surface (re-mint to change ownership). With the gate off the
caller is treated as admin (nothing to attenuate against).

Every mutation bumps the policy version so a running worker's policy cache re-reads
the edit instead of serving a stale copy. Each policy write is ordered enforced-store
first, the cache-buster bump inside the management writer, then the durable PG version
history written by the door — so enforcement is current the instant the authority
changes even if the audit write then fails.
"""

from importlib import import_module

# The access-control operations register at import.
import_module("tai42_skeleton.operations.api_keys.capabilities")
import_module("tai42_skeleton.operations.api_keys.conditions")
import_module("tai42_skeleton.operations.api_keys.keys")
import_module("tai42_skeleton.operations.api_keys.me")
import_module("tai42_skeleton.operations.api_keys.policy_history")
import_module("tai42_skeleton.operations.api_keys.routes")
import_module("tai42_skeleton.operations.api_keys.scopes")
