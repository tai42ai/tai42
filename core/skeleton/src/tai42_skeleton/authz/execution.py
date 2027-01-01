"""Authorization for a fire that runs as a bound key.

Everything here is tokenless — a background fire presents no credential, so every fact is
read through the version-keyed policy cache with the version read live at the moment of the
fire; every policy writer bumps that version, so any authority reduction on the key or its
owner lands on the very next fire.

* :func:`build_execution_identity` / :func:`rebuild_execution_identity` /
  :func:`assert_identity_carries_authority` — the tokenless analogue of the HTTP auth backend's
  standing stage (the same :func:`~tai42_skeleton.access_control.standing.resolve_standing`),
  with the owner taken from the key's stored ``policy_data`` and no credential to compare it
  against; with access control off they build the deployment's own identity.
* :func:`execution_identity_scope` — the set/``finally``-reset of the contextvar, with the
  secret-read capability and the acting value rebound: the one place an identity is bound,
  which :func:`bind_execution_identity` (a door's
  ``runs_as``), :func:`bind_job_identity` (the identity a worker job carries),
  :func:`bind_internal_identity` (the platform acting for itself),
  :func:`deployment_identity_scope` (the deployment's own, in both modes),
  :func:`gate_off_deployment_identity_scope` (the deployment's own, with access control off) and
  the HTTP guard bind through.
* :func:`runs_as_to_bind` — the ``runs_as`` write rule both write doors of a fire-later
  record apply first: required with access control on, refused with it off.
* :class:`RunsAsScan` — batches the record-level bind gate (the write rule, then authority
  plus the token-free-evaluable rule of :mod:`tai42_skeleton.authz.execution_evaluability`)
  over a batch of records, reading each distinct key once.
* :func:`authorize_bound_dispatch` — the bound identity's decision on one dispatch, asked at the dispatch
  seam and in a preset's body, through :func:`authorize_execution_tool_call`, the per-call decision.

Granularity mirrors the MCP edge: an OPERATION tool takes the full per-call decision
(:func:`~tai42_skeleton.authz.check.check`, whose LEVEL pass fences a ``fenced``/``secret``
operation to an admin), a capability tool takes only the liveness question.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.access_control import (
    KEY_FINGERPRINT_CLAIM,
    OWNER_USER_ID_CLAIM,
    reset_acting_identity,
    reset_acting_principal,
    reset_request_secret_capability,
    set_acting_identity,
    set_acting_principal,
    set_request_secret_capability,
)
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind

from tai42_skeleton.access_control.policy import PolicyEnforcer, policy_enforcer, policy_is_empty
from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_PREFIX
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.standing import (
    Standing,
    StandingDenied,
    StandingDenyReason,
    _fingerprint_matches,
    account_anchor,
    resolve_standing,
)
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.authz.check import check, external_caller_id
from tai42_skeleton.authz.execution_evaluability import ExecutionConditionError, assert_runs_as_evaluable
from tai42_skeleton.authz.execution_identity import (
    get_execution_identity,
    reset_execution_identity,
    set_execution_identity,
)
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, INTERNAL_PRINCIPAL, CallerIdentity, acting_account
from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError, resolve_dispatch
from tai42_skeleton.operations.errors import BadRequestError, PermissionDeniedError

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


async def build_execution_identity(key: str, *, bound_fingerprint: str, version: int | None = None) -> CallerIdentity:
    """The identity a fire bound to ``key`` runs as, built from that key's current stored grants.

    ``version`` is the policy version a caller's own reads of the same decision were made at;
    the current one is read when none is given.

    ``bound_fingerprint`` is the record's captured per-mint key identity; the live key must
    still carry it, and it is carried onto the built identity so a mid-turn re-read asserts
    the same equality. ``claims`` carries the owner reference alone — omitted entirely for
    an ownerless key, so the owner second-pass is skipped as for a real ownerless
    credential. No ``effective_scopes`` is carried: the check re-derives the owner
    attenuation live at every dispatch, which is what makes a mid-fire de-scope land.

    Raises :class:`IdentityAuthorityError` when the bound identity, a key or an account, cannot
    carry authority at all (no stored policy, disabled, disabled/policy-less owner, fingerprint
    mismatch) — refusing here, rather than returning an authority-less identity, is what stops a
    capability-tool fire from running under an identity that no longer exists. The identity's principal is the owner
    the key's stored policy names, or the key itself when it names none.

    With access control disabled the deployment's own identity is built, whatever key is
    given: the one principal there is.
    """
    settings = access_control_settings()
    if not settings.enable:
        return DEPLOYMENT_IDENTITY

    standing = await assert_identity_carries_authority(
        policy_enforcer(settings), key, bound_fingerprint=bound_fingerprint, version=version
    )
    claims = {} if standing.owner is None else {OWNER_USER_ID_CLAIM: standing.owner}
    # The admin verdict for the KEY the fire runs AS, read live from its own (owner-capped)
    # grants — the SAME discriminator the HTTP edge stamps, so a fire and an authenticated
    # request classify a key identically. It is also the fire's secret-read capability: a
    # NON-admin key reads ``False`` even when an admin triggered the fire (the
    # escalation guard). The isolation seam reads the principal's role beside it.
    return CallerIdentity(
        user_id=key,
        principal=acting_account(key, standing.owner),
        claims=claims,
        is_admin=standing.is_admin,
        principal_is_admin=standing.principal_is_admin,
        key_fingerprint=bound_fingerprint,
    )


class IdentityAuthorityError(PermissionDeniedError):
    """A bound identity, a key or an account, cannot carry authority AT ALL.

    The refusal :func:`assert_identity_carries_authority` raises. A door composes its own refusal
    from three facts: ``principal``, whose defect it is (the key or account, or its owner);
    ``defect``, the phrase naming it ("is disabled"); and ``noun``, what the bound identity is, a
    minted ``key`` or an account's ``principal``, the word the message names it by.
    ``defect`` and ``noun`` carry NO principal id, so a door answering an untrusted caller can
    compose a refusal naming only the party that caller may read.
    """

    def __init__(self, message: str, *, principal: str, defect: str, noun: str) -> None:
        """Build the refusal with ``message``, the offending ``principal``, the ``defect`` phrase and the ``noun``."""
        super().__init__(message)
        self.principal = principal
        self.defect = defect
        self.noun = noun


class IdentityBindError(PermissionDeniedError):
    """A door's identity cannot be bound: the run does not start.

    The one text every door refuses with, ``the <door> door's identity cannot be bound:
    <cause>``; each door answers it in its own form. ``cause`` names the defect by its party's
    role (the key or the account principal, its owner), never by an id, so a door may hand the
    text to an untrusted caller.
    """

    def __init__(self, *, door: str, cause: str) -> None:
        """Build the refusal of ``door``'s bind for ``cause``."""
        super().__init__(f"the {door} door's identity cannot be bound: {cause}")
        self.door = door
        self.cause = cause


class MissingJobIdentityError(RuntimeError):
    """A worker job reached its door's bind carrying no identity with access control on.

    An internal error, never a refusal of the job's identity: every enqueue captures the
    submitter's identity onto the job, so one carrying none marks a code path that bypassed it.
    """

    __tai_error_kind__ = ErrorKind.UNKNOWN

    def __init__(self, *, door: str) -> None:
        """Name the door whose job carries no identity."""
        super().__init__(
            f"a {door} door's job carries no identity with access control on: "
            "its code path bypassed the enqueue that captures one"
        )
        self.door = door


def _bound_noun(bound_fingerprint: str) -> str:
    """What a binding to ``bound_fingerprint`` names: a minted key, or an account, which binds its anchor or ``""``."""
    return "principal" if not bound_fingerprint or bound_fingerprint.startswith(ACCOUNT_ANCHOR_PREFIX) else "key"


def _bind_refusal(door: str, key: str, refusal: IdentityAuthorityError) -> IdentityBindError:
    """The refusal of ``door``'s bind of ``key``, whose authority ``refusal`` denied."""
    party = f"its {refusal.noun}" if refusal.principal == key else f"its {refusal.noun}'s owner"
    return IdentityBindError(door=door, cause=f"{party} {refusal.defect}")


def _authority_refusal(key: str, principal: str, defect: str, *, noun: str) -> IdentityAuthorityError:
    subject = f"{noun} {key!r}" if principal == key else f"owner {principal!r} of {noun} {key!r}"
    return IdentityAuthorityError(f"access denied: {subject} {defect}", principal=principal, defect=defect, noun=noun)


# The defect phrase each standing refusal names, on the principal it is about.
_STANDING_DEFECTS = {
    StandingDenyReason.NO_POLICY: "has no policy",
    StandingDenyReason.DISABLED: "is disabled",
    StandingDenyReason.FINGERPRINT_MISMATCH: "no longer matches the bound identity",
    StandingDenyReason.OWNER_MISMATCH: "does not carry the owner its credential claims",
    StandingDenyReason.OWNER_DISABLED: "is disabled",
    StandingDenyReason.OWNER_NO_POLICY: "has no policy",
}


def identity_authority_refusal(key: str, denied: StandingDenied, *, bound_fingerprint: str) -> IdentityAuthorityError:
    """The :class:`IdentityAuthorityError` a standing refusal of ``key`` bound to ``bound_fingerprint`` answers."""
    return _authority_refusal(
        key, denied.subject, _STANDING_DEFECTS[denied.reason], noun=_bound_noun(bound_fingerprint)
    )


def assert_policy_matches_fingerprint(policy: AccessPolicy, key: str, *, bound_fingerprint: str) -> None:
    """Assert the LIVE ``policy`` of ``key`` still carries the per-mint fingerprint the binding anchored to.

    Raises :class:`IdentityAuthorityError` otherwise. The equality is
    :func:`~tai42_skeleton.access_control.standing.resolve_standing`'s, the one every door
    reads a fire's bound key identity through.
    """
    if not _fingerprint_matches(policy, bound_fingerprint):
        raise _authority_refusal(
            key, key, _STANDING_DEFECTS[StandingDenyReason.FINGERPRINT_MISMATCH], noun=_bound_noun(bound_fingerprint)
        )


async def assert_identity_carries_authority(
    enforcer: PolicyEnforcer, key: str, *, bound_fingerprint: str, version: int | None = None
) -> Standing:
    """Assert the bound identity ``key``, a minted key or an account, can carry authority at all; answer its standing.

    Also asserts it is still the SAME identity the binding named: ``bound_fingerprint`` is a minted
    key's per-mint fingerprint or an account's anchor (``""`` for one with none). Raises
    :class:`IdentityAuthorityError` for an identity with no stored policy, a disabled one, an owner
    that is disabled or has no policy, or a live fingerprint that is not ``bound_fingerprint``. The
    ONE spelling of that refusal set: write doors run it so no record names an identity every fire
    would refuse, and a capability-tool dispatch runs it to re-assert liveness the per-call decision
    never re-reads.

    Identity and owner grants are read against ONE store version, ``version`` where the caller
    read it, so both answer from the same cache generation; the owner is the one the identity's
    STORED policy names.
    """
    if version is None:
        version = await enforcer.current_policy_version()
    try:
        return await resolve_standing(
            enforcer, key, version=version, verified_claims=None, bound_fingerprint=bound_fingerprint
        )
    except StandingDenied as denied:
        raise identity_authority_refusal(key, denied, bound_fingerprint=bound_fingerprint) from denied


@contextmanager
def execution_identity_scope[Identity: CallerIdentity | None](identity: Identity) -> Iterator[Identity]:
    """Bind ``identity`` as the current run's execution identity for the ``with`` body; ``None`` binds none.

    The secret-read capability (the ``action=secret`` admin fence) is rebound with it, NEVER
    carried across the switch: it is the bound identity's own admin verdict, so a non-admin
    key's run is refused a host-secret-exposing primitive even when an admin triggered it.
    The values a plugin reads through ``acting_identity`` and ``acting_principal`` are rebound with it
    too. ``None`` closes the capability and leaves both values ``None``. All are restored in a
    ``finally``, so the binding never outlives the body.

    Contextvar semantics matter here: opening this block INSIDE each concurrently-run task
    gives every task its own identity with no cross-talk, and a task DETACHED inside the body
    (the tool-run supervisor) inherits the identity for its own lifetime, past the release —
    which is what keeps an async submit's later inner dispatch bound.
    """
    token = set_execution_identity(identity)
    secret_capability_token = set_request_secret_capability(identity is not None and identity.is_admin)
    acting_token = set_acting_identity(None if identity is None else identity.acting_value)
    principal_token = set_acting_principal(None if identity is None else identity.principal)
    try:
        yield identity
    finally:
        reset_acting_principal(principal_token)
        reset_acting_identity(acting_token)
        reset_request_secret_capability(secret_capability_token)
        reset_execution_identity(token)


@contextmanager
def _deployment_caller_id_scope() -> Iterator[None]:
    token = set_request_user_id(DEPLOYMENT_PRINCIPAL)
    try:
        yield
    finally:
        reset_request_user_id(token)


@asynccontextmanager
async def deployment_identity_scope(door: str) -> AsyncIterator[CallerIdentity]:
    """Bind the deployment's own identity, as the caller id and the execution identity, for ``door``'s body.

    Entered by the stdio transport, in both modes. With access control on the identity is the one
    built from the deployment's own live grant, refused as :func:`bind_execution_identity` refuses
    a bind, body never entered. A task created inside the body inherits the bind, so a serve loop
    opened inside it binds every request it handles.
    """
    with _deployment_caller_id_scope():
        async with bind_execution_identity(
            DEPLOYMENT_PRINCIPAL, bound_fingerprint="", door=door, owner=None
        ) as identity:
            yield identity


@contextmanager
def gate_off_deployment_identity_scope() -> Iterator[CallerIdentity]:
    """Bind the deployment's own identity, as the caller id and the execution identity, with access control off.

    The bind :func:`deployment_identity_scope` makes with access control off, for a door that runs
    only then and so names no door: nothing is refused.
    """
    with _deployment_caller_id_scope(), execution_identity_scope(DEPLOYMENT_IDENTITY) as identity:
        yield identity


@asynccontextmanager
async def bind_execution_identity(
    runs_as: str | None, *, bound_fingerprint: str | None, door: str, owner: str | None
) -> AsyncIterator[CallerIdentity]:
    """Run the ``async with`` body AS ``runs_as``, the key ``door``'s record or run names.

    With access control off the deployment's own identity is bound, whatever ``runs_as``
    names. With it on, the identity built from the key's current grants is bound, anchored to
    ``bound_fingerprint``, the captured per-mint key identity or account anchor (``""`` for an account with none).
    ``owner`` is the record's owner as it is at the fire, for a record door: the write's rule
    (:func:`held_key_policy`) is read again first, so a key ``owner`` does not hold, another
    principal's or one with no policy, is refused as such whatever its standing. A door whose
    identity is no record's passes ``None``.

    Raises :class:`IdentityBindError` for ``door``, body never entered, when ``runs_as`` names
    no key, names no fingerprint, names a key ``owner`` does not hold, or names one the bound
    identity of which, a key or an account, cannot carry authority (fingerprint mismatch among them).
    The holder and the standing are read at one policy version.
    """
    if not access_control_settings().enable:
        identity = DEPLOYMENT_IDENTITY
    elif runs_as is None:
        raise IdentityBindError(door=door, cause="it names no key")
    elif bound_fingerprint is None:
        raise IdentityBindError(door=door, cause="its key names no fingerprint")
    else:
        enforcer = policy_enforcer(access_control_settings())
        version = await enforcer.current_policy_version()
        if owner is not None and await held_key_policy(enforcer, runs_as, owner=owner, version=version) is None:
            raise IdentityBindError(door=door, cause=RUNS_AS_NOT_HELD)
        try:
            identity = await build_execution_identity(runs_as, bound_fingerprint=bound_fingerprint, version=version)
        except IdentityAuthorityError as refusal:
            raise _bind_refusal(door, runs_as, refusal) from refusal
    with execution_identity_scope(identity):
        yield identity


@asynccontextmanager
async def bind_job_identity(
    runs_as: str | None, *, bound_fingerprint: str | None, door: str
) -> AsyncIterator[CallerIdentity]:
    """Run the ``async with`` body AS the identity a worker job carries from its enqueue, as ``door``'s run.

    With access control on, a job carrying no identity raises :class:`MissingJobIdentityError`,
    body never entered; every other job binds as :func:`bind_execution_identity` binds it.
    """
    if runs_as is None and access_control_settings().enable:
        raise MissingJobIdentityError(door=door)
    async with bind_execution_identity(runs_as, bound_fingerprint=bound_fingerprint, door=door, owner=None) as identity:
        yield identity


@asynccontextmanager
async def bind_internal_identity() -> AsyncIterator[CallerIdentity]:
    """Run the ``async with`` body as the platform-internal principal, under either gate.

    The identity of a job the platform starts for itself: no account, no key, nothing to
    rebuild and so nothing to refuse; every check admits it.
    """
    with execution_identity_scope(INTERNAL_PRINCIPAL):
        yield INTERNAL_PRINCIPAL


async def _rebuild_from_live_grants(key: str) -> CallerIdentity:
    """The identity of ``key`` built from its current live grants, anchored to its live fingerprint.

    With access control off the deployment's own identity, whatever key is given. Raises
    :class:`IdentityAuthorityError` where the grants no longer carry authority.
    """
    if not access_control_settings().enable:
        return DEPLOYMENT_IDENTITY
    return await build_execution_identity(key, bound_fingerprint=await live_fingerprint(key))


async def rebuild_execution_identity(key: str) -> CallerIdentity | None:
    """Rebuild the synthetic execution identity for ``key`` from its current live grants.

    Returns ``None`` when they no longer carry authority. The caller holds only
    the ``user_id`` string (never the mint fingerprint), so
    the reconstruction reads the key's live fingerprint and builds the identity
    from the current grants — a mid-life de-scope/revocation therefore lands on
    the rebuild. A key with no live policy / disabled / grantless yields ``None``
    so the caller fail-closes loudly rather than substituting a different
    principal.

    A MINTED key rebuilds anchored to its live per-mint fingerprint, an account (a
    session-authenticated human, never minted) to its live per-create anchor, ``""`` for one
    with none: the bind, the mid-turn re-assert, and the continuation rebind all match it
    against the policy's own, while the surrounding authority checks (policy exists, not
    disabled) keep refusing a deleted or disabled principal.

    With access control off the deployment's own identity is rebuilt, whatever key is given.
    """
    try:
        return await _rebuild_from_live_grants(key)
    except IdentityAuthorityError:
        return None


async def rebuild_door_identity(key: str, *, door: str) -> CallerIdentity:
    """Rebuild ``door``'s identity for ``key`` from its current live grants, as :func:`rebuild_execution_identity`.

    Raises :class:`IdentityBindError` for ``door``, its cause the defect's, where they no longer carry authority.
    """
    try:
        return await _rebuild_from_live_grants(key)
    except IdentityAuthorityError as refusal:
        raise _bind_refusal(door, key, refusal) from refusal


async def live_fingerprint(key: str) -> str:
    """What a binding to ``key`` anchors to now: a minted key's fingerprint, or an account's anchor.

    An account with no anchor answers ``""``, and so does every ``key`` with access control off, where the deployment's
    own principal is the one there is.
    """
    if not access_control_settings().enable:
        return ""
    enforcer = policy_enforcer(access_control_settings())
    version = await enforcer.current_policy_version()
    policy = await enforcer.get_policy_at(key, version)
    fingerprint = policy.policy_data.get(KEY_FINGERPRINT_CLAIM)
    if fingerprint is None:
        return account_anchor(policy)
    # A non-string fingerprint matches nothing and is refused as a fingerprint mismatch.
    return fingerprint if isinstance(fingerprint, str) else ""


#: The write rule's refusal of a key the record's owner does not hold.
RUNS_AS_NOT_HELD = "runs_as names a key the owner does not hold"


def key_holder(policy: AccessPolicy, key: str) -> str | None:
    """The principal holding ``key`` by its ``policy``: the owner it names, else ``key``; ``None`` with no policy."""
    if policy_is_empty(policy):
        return None
    return policy.policy_data.get(OWNER_USER_ID_CLAIM) or key


async def held_key_policy(enforcer: PolicyEnforcer, key: str, *, owner: str, version: int) -> AccessPolicy | None:
    """``key``'s policy at ``version`` when ``owner`` holds it, else ``None``: the write rule a write and a fire read.

    The caller reads the key's standing at the same ``version``.
    """
    policy = await enforcer.get_policy_at(key, version)
    return policy if key_holder(policy, key) == owner else None


class RunsAsWriteError(BadRequestError):
    """A fire-later record's write refuses the key its ``runs_as`` names; its body names the ``runs_as`` member."""

    def __init__(self, message: str) -> None:
        """Build the refusal ``message`` about the request's ``runs_as`` member."""
        super().__init__(message, extra={"field": "runs_as"})


def runs_as_to_bind(kind: str, runs_as: str | None) -> str | None:
    """Apply the ``runs_as`` write rule to a ``kind`` record; answer the key the write goes on to check.

    With access control off the record runs as the deployment, whose principal holds no key:
    a ``runs_as`` is refused and ``None`` answered. With it on a non-empty ``runs_as`` is
    required and answered. ``kind`` is the kind's one-form noun.

    Raises :class:`RunsAsWriteError` for either refusal.
    """
    if not access_control_settings().enable:
        if runs_as is not None:
            raise RunsAsWriteError(RUNS_AS_NOT_HELD)
        return None
    if not runs_as:
        raise RunsAsWriteError(f"a {kind} needs a key to run as: set runs_as")
    return runs_as


class RunsAsScan:
    """The RECORD-level halves of the ``runs_as`` bind gate across one batch of records.

    Applies the write rule (:func:`runs_as_to_bind`) to each record, then reads each distinct
    key exactly once and asks two of the single-record write door's key questions — can carry
    a fire at all, and is token-free-evaluable. Not asked: whether the key is the record's
    owner's (its fire's bind asks that) and pass-role (the restore route is admin-fenced). A
    record that was moved names no key, which the write rule refuses with access control on.
    Batching gives every record naming a key ONE verdict, rather than two store states either side
    of a mid-batch policy edit.
    """

    def __init__(self) -> None:
        """Build the scan with an empty per-key verdict cache."""
        self._verdict: dict[tuple[str, str], IdentityAuthorityError | ExecutionConditionError | None] = {}

    async def assert_usable(self, kind: str, runs_as: str | None, *, bound_fingerprint: str | None) -> None:
        """Assert a ``kind`` record may name ``runs_as`` under ``bound_fingerprint``, reusing a cached verdict.

        Raises :class:`RunsAsWriteError` for a record the write rule refuses,
        :class:`IdentityAuthorityError` for a key no fire could run under (a missing or
        mismatched fingerprint among them) and :class:`ExecutionConditionError` for one a
        tokenless fire could not evaluate. A refusal is cached AS a refusal, so every record
        naming an unusable key is still refused on its own terms.

        Keyed by the (key, bound_fingerprint) PAIR: the fingerprint equality is a property
        of the RECORD, so two records naming one key under different bound fingerprints
        reach different verdicts.

        Returns having asserted nothing more for a keyless record with access control off.
        """
        key_id = runs_as_to_bind(kind, runs_as)
        if key_id is None:
            return
        if bound_fingerprint is None:
            raise _authority_refusal(key_id, key_id, "names no fingerprint", noun="key")
        key = (key_id, bound_fingerprint)
        if key in self._verdict:
            recorded = self._verdict[key]
            if isinstance(recorded, ExecutionConditionError):
                raise ExecutionConditionError(str(recorded), principal=recorded.principal) from recorded
            if recorded is not None:
                raise IdentityAuthorityError(
                    str(recorded), principal=recorded.principal, defect=recorded.defect, noun=recorded.noun
                ) from recorded
            return
        try:
            # Authority first: a key with no policy row has no condition, so the evaluable
            # question would pass vacuously and admit a record every fire then dies on.
            standing = await assert_identity_carries_authority(
                policy_enforcer(access_control_settings()), key_id, bound_fingerprint=bound_fingerprint
            )
            await assert_runs_as_evaluable(standing)
        except (IdentityAuthorityError, ExecutionConditionError) as exc:
            self._verdict[key] = exc
            raise
        self._verdict[key] = None


async def authorize_execution_tool_call(
    identity: CallerIdentity,
    tool_name: str,
    call_arguments: dict[str, object],
    *,
    tools: Any | None,
    preset_manager: Any | None,
) -> None:
    """Authorize ``identity`` to dispatch ``tool_name`` with ``call_arguments``.

    Returns on an allow; raises :class:`PermissionDeniedError` on a deny.

    ``tool_name`` is resolved through presets and extension branches to the operation it
    ultimately runs and the arguments of each call of it to decide; a preset dispatched by name
    over the operation itself has none, its body deciding the arguments it makes. Each call gets
    the full edge decision (:func:`check`), on policies read live. A NON-operation tool
    (connector, remote-MCP tool, toolbox) takes no per-call decision — its reach is bounded by
    exposure — but is still refused once the KEY stops carrying authority, re-read live here so
    a mid-turn revocation stops that turn's next dispatch.

    An unclassifiable dispatch raises
    :class:`~tai42_skeleton.authz.resolver.OperationSurfaceUnsettledError` (retriable
    ``reloading``) rather than being waved through as a capability, which would run a
    projected operation with no decision made about it.
    """
    settings = access_control_settings()
    if not settings.enable:
        return

    resolved = await resolve_dispatch(tool_name, call_arguments, tools=tools, preset_manager=preset_manager)
    if resolved is None:
        # A capability tool takes no scope/jq/LEVEL decision, but the identity was built
        # once at fire-open and a turn outlives that moment, so the liveness question is
        # still asked. The identity's own terms are asked here: no check() to defer to.
        if identity.is_internal:
            return
        user_id = external_caller_id(identity)
        if identity.key_fingerprint is None:
            # An invariant breach: a gate-on execution identity always carries one — ""
            # for an ACCOUNT principal with no anchor (resolved by the ONE equality),
            # None never. Refuse rather than re-read with no anchor at all.
            raise PermissionDeniedError("access denied: bound execution identity carries no key fingerprint")
        await assert_identity_carries_authority(
            policy_enforcer(settings), user_id, bound_fingerprint=identity.key_fingerprint
        )
        return

    for arguments in resolved.calls:
        await check(identity, resolved.operation, arguments, settings=settings)


async def authorize_bound_dispatch(tool_name: str, arguments: dict[str, Any]) -> None:
    """Authorize the execution identity bound to the current fire to dispatch ``tool_name`` with ``arguments``.

    With no identity bound, or access control off, nothing is decided. A denial raises
    :class:`PermissionDeniedError`.

    The tool surface and the presets handed to the decision are the live ones, so a reload is
    reflected immediately; an unsettled surface is retried once behind the reload gate, since a
    background fire has no client to retry it and would otherwise be lost.
    """
    identity = get_execution_identity()
    if identity is None or not access_control_settings().enable:
        return

    app = cast("TaiMCP", tai42_app)

    async def _authorize() -> None:
        await authorize_execution_tool_call(
            identity, tool_name, arguments, tools=app.tools, preset_manager=app.preset_manager
        )

    try:
        await _authorize()
    except OperationSurfaceUnsettledError:
        if not await reload_gate.wait_out():
            raise
        await _authorize()
