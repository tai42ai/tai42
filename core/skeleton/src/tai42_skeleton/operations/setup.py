"""The one-shot setup operation — initialize a deployment behind the setup-token gate.

A fresh deployment with access control ON has no authenticated door to create its first
credential. ``POST /api/setup`` is that public, one-shot door: gated by a boot-time token
(see :mod:`tai42_skeleton.access_control.setup_gate`), it refuses once any added principal
exists, and it initializes the deployment atomically — it creates the OWNER principal
(``kind=human``, admin role), mints the owner's first key owned by the owner, and, when a
configured accounts provider can attach an interactive login, attaches the owner's login
from the request. The raw key is returned exactly once.

``authority_changing`` keeps it off the default MCP tool surface: an unauthenticated
deployment-initializing door is never an agent tool.
"""

from __future__ import annotations

import logging
from secrets import token_urlsafe

from tai42_contract.access_control import OWNER_USER_ID_CLAIM, UNIVERSAL_SCOPE
from tai42_contract.accounts import LoginAttachingProvider
from tai42_contract.accounts.errors import LoginAttachError, LoginConflictError
from tai42_contract.accounts.models import LoginAttachment, LoginCredential
from tai42_contract.setup import SetupRequest, SetupResult

from tai42_skeleton.access_control import api_key_lifecycle, policy_version, roles
from tai42_skeleton.access_control.management import is_minted_policy
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.roles import RESERVED_ADMIN_ROLE
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.setup_gate import (
    SetupContendedError,
    clear_setup_failures,
    record_setup_failure,
    setup_lock,
    setup_throttle_locked,
    setup_unserviceable_reason,
    verify_setup_token,
)
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL, ReservedPrincipalIdError
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotSupportedError,
    operation,
)
from tai42_skeleton.operations.accounts_providers import active_accounts_providers

logger = logging.getLogger(__name__)


def _active_login_attaching_provider() -> LoginAttachingProvider | None:
    """The first active accounts provider that can attach an interactive login, or ``None``.

    Reads the CURRENT epoch's live accounts-provider instances, name-sorted for a
    deterministic choice. A provider whose login lives at an external issuer (OIDC) does
    not implement :class:`LoginAttachingProvider`, so a keys-only or OIDC-only deployment
    yields ``None`` and the owner's login is reported as not attached.
    """
    return next(
        (provider for _name, provider in active_accounts_providers() if isinstance(provider, LoginAttachingProvider)),
        None,
    )


async def _clear_first_key(key_user_id: str) -> None:
    """Revoke what a failed setup left of the key ``key_user_id``; a key of the deployment's own principal is kept.

    While a setup runs, the only principals are the deployment's own and the owner it creates, so a key
    naming any other owner, or an identity record with no policy, is a failed setup's. With nothing left,
    nothing is done.
    """
    body = await access_control_store().get_policy_body(key_user_id)
    if body is not None and body["policy_data"].get(OWNER_USER_ID_CLAIM) == DEPLOYMENT_PRINCIPAL:
        return
    await api_key_lifecycle.revoke_api_key(key_user_id)


async def _compensate(owner_user_id: str, key_user_id: str) -> None:
    """Best-effort teardown after a setup step failed past the owner-principal create.

    Deletes the owner's policy row and principal row first, so a fault of a later step never leaves a
    deployment that reads as initialized, then clears the first key (:func:`_clear_first_key`): one a
    fault leaves here is cleared by the next setup naming it. A policy that is an api key's is not the
    owner's and stands. A teardown fault is logged loudly (the original failure is re-raised by the
    caller); it never masks the initializing error.
    """
    store = access_control_store()
    try:
        body = await store.get_policy_body(owner_user_id)
        if body is not None and not is_minted_policy(body):
            await store.delete_policy(owner_user_id, fingerprint=None)
        await store.delete_principal(owner_user_id)
        await _clear_first_key(key_user_id)
        await policy_version.bump_policy_version()
    except Exception:
        logger.exception(
            "setup: compensation could not fully tear down owner %s and its key %s; while the owner stands, setup "
            "answers 'Already initialized' and the deployment starts again on a fresh database",
            owner_user_id,
            key_user_id,
        )


def _first_ids(owner_user_id: str | None, key_user_id: str | None) -> tuple[str, str]:
    """The owner id and the first key's id, generated where not named; one id for both is refused."""
    owner_id = owner_user_id or f"usr-{token_urlsafe(8)}"
    key_id = key_user_id or f"{owner_id}-key"
    if key_id == owner_id:
        raise ConflictError(
            f"the owner id and the key id are both {owner_id!r}; they must differ, choose another key id"
        )
    return owner_id, key_id


@operation(
    summary="Initialize the deployment (owner + first key)",
    tags=["access-control"],
    authority_changing=True,
    errors=[BadRequestError, ForbiddenError, ConflictError, NotSupportedError],
    request_model=SetupRequest,
    response_model=SetupResult,
)
async def setup_deployment(
    setup_token: str = "",
    owner_user_id: str | None = None,
    owner_display_name: str = "",
    key_user_id: str | None = None,
    key_description: str = "owner key",
    login: LoginCredential | None = None,
    client_ip: str = "unknown",
) -> dict:
    """Initialize the deployment once behind the secure-by-default setup-token gate.

    Only meaningful on a serviceable access-controlled install: it refuses loudly with a
    501 when the door cannot initialize — access control off, no configured key-minting
    identity provider, or the access-control Redis unset. The per-IP backoff is consulted
    BEFORE the token, so a wrong-token flood escalates a lockout that turns further attempts away
    without ever comparing; a wrong/absent token is a generic 403 (no oracle for the
    initialized state), and one id named for both the owner and the key is a 409 before anything
    is written. Under one mint mutex: 409 "Already initialized" when any principal other
    than the deployment's own exists, 409 for an owner id that is the deployment's own or lies in
    the platform's reserved ``system:`` namespace, and 409 for a ``key_user_id`` in that namespace (the owner created
    before it is compensated); else the owner principal (``kind=human``) is created, granted the
    admin role, its first key (owned by the owner) is minted, recorded as version 1 of its policy
    history and returned ONCE, and — when a
    configured accounts provider can attach a login and the request carries one — the owner's
    login is attached (a password set now, or an invite whose one-time link is returned). A failure
    past the owner create is compensated, and what an earlier failed setup left of the key is
    cleared before the owner's policy is written, so setup stays retriable unless the owner's own
    delete fails too: the owner then stands, setup answers 409, and the deployment starts again on a
    fresh database. A correctable login credential is compensated then mapped to the caller (a
    too-short password → 400, a login/email collision → 409) rather than surfaced as a 500.
    """
    unserviceable = setup_unserviceable_reason(access_control_settings())
    if unserviceable is not None:
        raise NotSupportedError(unserviceable)

    if await setup_throttle_locked(client_ip):
        logger.warning("setup: throttled for ip=%s", client_ip)
        raise ForbiddenError("Forbidden")

    if not await verify_setup_token(setup_token):
        await record_setup_failure(client_ip)
        logger.warning("setup: token mismatch/absent from ip=%s", client_ip)
        raise ForbiddenError("Forbidden")

    owner_id, key_id = _first_ids(owner_user_id, key_user_id)

    try:
        async with setup_lock():
            owner = await access_control_store().create_first_principal(owner_id, "human", owner_display_name)
            if owner is None:
                # An added principal exists — the deployment is initialized. Generic text, no oracle.
                raise ConflictError("Already initialized")
            try:
                await _clear_first_key(key_id)
                await roles.apply_role(owner_id, RESERVED_ADMIN_ROLE)
                raw_key, body, key_fingerprint = await api_key_lifecycle.add_user_api_key(
                    key_id, key_description, [UNIVERSAL_SCOPE], owner_user_id=owner_id
                )
                await ac_policy_store().write(key_id, body)
                attachment = await _attach_owner_login(owner_id, login)
            except LoginConflictError as exc:
                # A login/email collision the operator can resolve: compensate so setup
                # stays retriable, then answer 409 (not a raw 500).
                await _compensate(owner_id, key_id)
                raise ConflictError(str(exc)) from exc
            except LoginAttachError as exc:
                # A correctable-input login failure (a too-short password): compensate,
                # then answer 400 so the caller can retry with a valid credential.
                await _compensate(owner_id, key_id)
                raise BadRequestError(str(exc)) from exc
            except Exception:
                await _compensate(owner_id, key_id)
                raise
    except SetupContendedError as exc:
        raise ConflictError("Already initialized") from exc
    except ReservedPrincipalIdError as exc:
        raise ConflictError(str(exc)) from exc

    await clear_setup_failures(client_ip)
    return {
        "owner_user_id": owner_id,
        "key_user_id": key_id,
        "api_key": raw_key,
        "key_fingerprint": key_fingerprint,
        "login_attached": attachment.attached,
        "invite_token": attachment.invite_token,
        "login_path": attachment.login_path,
    }


async def _attach_owner_login(owner_id: str, login: LoginCredential | None) -> LoginAttachment:
    """Attach the owner's login through the first active login-attaching provider, or report not-attached.

    Returns the provider's :class:`~tai42_contract.accounts.models.LoginAttachment` when a
    login is requested and a provider can attach it; otherwise a not-attached attachment
    (a keys-only or OIDC-only deployment, or a request with no ``login``).
    """
    if login is None:
        return LoginAttachment(attached=False)
    provider = _active_login_attaching_provider()
    if provider is None:
        return LoginAttachment(attached=False)
    return await provider.attach_login(owner_id, credential=login)
