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
  secret-read capability rebound, which :func:`bind_execution_identity` (a door's
  ``runs_as``), :func:`bind_job_identity` (the identity a worker job carries),
  :func:`bind_internal_identity` (the platform acting for itself),
  :func:`deployment_identity_scope` (the deployment's own, in both modes),
  :func:`gate_off_deployment_identity_scope` (the deployment's own, with access control off) and
  the HTTP guard bind through. The crash-resume re-drive and the tool-run supervisor's rebind of a
  captured identity set the contextvar and the capability themselves.
* :func:`runs_as_to_bind` — the ``runs_as`` write rule both write doors of a fire-later
  record apply first: required with access control on, refused with it off.
* :class:`RunsAsScan` — batches the record-level bind gate (the write rule, then authority
  plus the token-free-evaluable rule of :mod:`tai42_skeleton.authz.execution_evaluability`)
  over a batch of records, reading each distinct key once.
* :func:`authorize_execution_tool_call` — the per-call decision at the dispatch seam.

Granularity mirrors the MCP edge: an OPERATION tool takes the full per-call decision
(:func:`~tai42_skeleton.authz.check.check`, whose LEVEL pass fences a ``fenced``/``secret``
operation to an admin), a capability tool takes only the liveness question.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any

from tai42_contract.access_control import (
    KEY_FINGERPRINT_CLAIM,
    OWNER_USER_ID_CLAIM,
    reset_request_secret_capability,
    set_request_secret_capability,
)
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.errors import ErrorKind

from tai42_skeleton.access_control.path_canon import MalformedPathError, canonicalize_path
from tai42_skeleton.access_control.policy import PolicyEnforcer, policy_enforcer
from tai42_skeleton.access_control.role_gate import resolve_route_meta
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.standing import (
    Standing,
    StandingDenied,
    StandingDenyReason,
    _fingerprint_matches,
    resolve_standing,
)
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.authz.check import _authorize_pinned_route, check, external_caller_id
from tai42_skeleton.authz.execution_evaluability import ExecutionConditionError, assert_runs_as_evaluable
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, INTERNAL_PRINCIPAL, CallerIdentity
from tai42_skeleton.authz.resolver import resolve_dispatch
from tai42_skeleton.operations.errors import BadRequestError, PermissionDeniedError
from tai42_skeleton.routers.paths import agent_run_path

if TYPE_CHECKING:
    from tai42_skeleton.access_control.settings import AccessControlSettings


async def build_execution_identity(key: str, *, bound_fingerprint: str) -> CallerIdentity:
    """The identity a fire bound to ``key`` runs as, built from that key's current stored grants.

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
        policy_enforcer(settings), key, bound_fingerprint=bound_fingerprint
    )
    claims = {} if standing.owner is None else {OWNER_USER_ID_CLAIM: standing.owner}
    # The admin verdict for the KEY the fire runs AS, read live from its own (owner-capped)
    # grants — the SAME discriminator the HTTP edge stamps, so a fire and an authenticated
    # request classify a key identically. It is also the fire's secret-read capability: a
    # NON-admin key reads ``False`` even when an admin triggered the fire (the
    # escalation guard). It rides on the identity so the isolation seam and the secret fence
    # read one verdict rather than each re-deriving it.
    return CallerIdentity(
        user_id=key,
        principal=standing.owner if standing.owner is not None else key,
        claims=claims,
        is_admin=standing.is_admin,
        key_fingerprint=bound_fingerprint,
    )


class IdentityAuthorityError(PermissionDeniedError):
    """A bound identity, a key or an account, cannot carry authority AT ALL.

    The refusal :func:`assert_identity_carries_authority` raises. ``principal`` is whose defect it
    is (the key or account, or its owner); ``defect`` is the phrase naming it ("is disabled") and
    carries NO principal id, so a door answering an untrusted caller can compose a refusal naming
    only the party that caller may read; ``reason`` is the standing refusal it answers, ``None``
    for one no standing read made. The message names a fingerprint-less account a ``principal``, a
    minted key a ``key``.
    """

    def __init__(self, message: str, *, principal: str, defect: str, reason: StandingDenyReason | None) -> None:
        """Build the refusal with ``message``, the offending ``principal``, its ``defect`` and its ``reason``."""
        super().__init__(message)
        self.principal = principal
        self.defect = defect
        self.reason = reason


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
    """What a binding to ``bound_fingerprint`` names: a minted key, or an account, which binds ``""``."""
    return "key" if bound_fingerprint else "principal"


# The deployment's own principal has a policy from its creation on: with none it is not set up yet.
_DEPLOYMENT_NOT_SET_UP = "the deployment is not set up yet; set it up with `tai setup` (or POST /api/setup)"


def _bind_refusal_cause(key: str, refusal: IdentityAuthorityError, *, bound_fingerprint: str) -> str:
    if key == DEPLOYMENT_PRINCIPAL and not bound_fingerprint and refusal.reason is StandingDenyReason.NO_POLICY:
        return _DEPLOYMENT_NOT_SET_UP
    noun = _bound_noun(bound_fingerprint)
    party = f"its {noun}" if refusal.principal == key else f"its {noun}'s owner"
    return f"{party} {refusal.defect}"


def _authority_refusal(
    key: str, principal: str, defect: str, *, noun: str, reason: StandingDenyReason | None
) -> IdentityAuthorityError:
    subject = f"{noun} {key!r}" if principal == key else f"owner {principal!r} of {noun} {key!r}"
    return IdentityAuthorityError(
        f"access denied: {subject} {defect}", principal=principal, defect=defect, reason=reason
    )


def _standing_refusal(key: str, principal: str, reason: StandingDenyReason, *, noun: str) -> IdentityAuthorityError:
    return _authority_refusal(key, principal, _STANDING_DEFECTS[reason], noun=noun, reason=reason)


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
    return _standing_refusal(key, denied.subject, denied.reason, noun=_bound_noun(bound_fingerprint))


def assert_policy_matches_fingerprint(policy: AccessPolicy, key: str, *, bound_fingerprint: str) -> None:
    """Assert the LIVE ``policy`` of ``key`` still carries the per-mint fingerprint the binding anchored to.

    Raises :class:`IdentityAuthorityError` otherwise. The equality is
    :func:`~tai42_skeleton.access_control.standing.resolve_standing`'s, the one every door
    reads a fire's bound key identity through.
    """
    if not _fingerprint_matches(policy, bound_fingerprint):
        raise _standing_refusal(key, key, StandingDenyReason.FINGERPRINT_MISMATCH, noun=_bound_noun(bound_fingerprint))


async def assert_identity_carries_authority(enforcer: PolicyEnforcer, key: str, *, bound_fingerprint: str) -> Standing:
    """Assert the bound identity ``key``, a minted key or an account, can carry authority at all; answer its standing.

    Also asserts it is still the SAME identity the binding named: ``bound_fingerprint`` is a minted
    key's per-mint fingerprint, ``""`` for an account. Raises :class:`IdentityAuthorityError` for an
    identity with no stored policy, a disabled one, an owner that is disabled or has no policy, or
    a live fingerprint that is not ``bound_fingerprint``. The ONE spelling of that refusal set:
    write doors run it so no record names an identity every fire would refuse, and a
    capability-tool dispatch runs it to re-assert liveness the per-call decision never re-reads.

    Identity and owner grants are read against ONE already-read store version, so both answer
    from the same cache generation; the owner is the one the identity's STORED policy names.
    """
    version = await enforcer.current_policy_version()
    try:
        return await resolve_standing(
            enforcer, key, version=version, verified_claims=None, bound_fingerprint=bound_fingerprint
        )
    except StandingDenied as denied:
        raise identity_authority_refusal(key, denied, bound_fingerprint=bound_fingerprint) from denied


@contextmanager
def execution_identity_scope(identity: CallerIdentity) -> Iterator[CallerIdentity]:
    """Bind ``identity`` as the current run's execution identity for the ``with`` body.

    The secret-read capability (the ``action=secret`` admin fence) is rebound with it, NEVER
    carried across the switch: it is the bound identity's own admin verdict, so a non-admin
    key's run is refused a host-secret-exposing primitive even when an admin triggered it.
    Both are restored in a ``finally``, so the binding never outlives the body.

    Contextvar semantics matter here: opening this block INSIDE each concurrently-run task
    gives every task its own identity with no cross-talk, and a task DETACHED inside the body
    (the tool-run supervisor) inherits the identity for its own lifetime, past the release —
    which is what keeps an async submit's later inner dispatch bound.
    """
    token = set_execution_identity(identity)
    secret_capability_token = set_request_secret_capability(identity.is_admin)
    try:
        yield identity
    finally:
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
    ``bound_fingerprint``, the record's captured per-mint key identity (``""`` for an account).
    ``owner`` is the record's owner as it is at the fire, for a record door: the key must be
    one of its keys. A door whose identity is no record's passes ``None``.

    Raises :class:`IdentityBindError` for ``door``, body never entered, when ``runs_as`` names
    no key, names no fingerprint, the bound identity, a key or an account, cannot carry authority
    (fingerprint mismatch among them), or its principal is not ``owner``. The deployment's own
    principal with no policy is refused as not set up.
    """
    if not access_control_settings().enable:
        identity = DEPLOYMENT_IDENTITY
    elif runs_as is None:
        raise IdentityBindError(door=door, cause="it names no key")
    elif bound_fingerprint is None:
        raise IdentityBindError(door=door, cause="its key names no fingerprint")
    else:
        try:
            identity = await build_execution_identity(runs_as, bound_fingerprint=bound_fingerprint)
        except IdentityAuthorityError as refusal:
            raise IdentityBindError(
                door=door, cause=_bind_refusal_cause(runs_as, refusal, bound_fingerprint=bound_fingerprint)
            ) from refusal
        if owner is not None and identity.principal != owner:
            raise IdentityBindError(door=door, cause=RUNS_AS_NOT_HELD)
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


async def rebuild_execution_identity(key: str) -> CallerIdentity | None:
    """Rebuild the synthetic execution identity for ``key`` from its current live grants.

    Returns ``None`` when they no longer carry authority. The caller holds only
    the ``user_id`` string (never the mint fingerprint), so
    the reconstruction reads the key's live fingerprint and builds the identity
    from the current grants — a mid-life de-scope/revocation therefore lands on
    the rebuild. A key with no live policy / disabled / grantless yields ``None``
    so the caller fail-closes loudly rather than substituting a different
    principal. Shared by the crash-resume re-drive and the HTTP guard's per-request
    bind — every consumer rebuilds the SAME way, at the same trust level.

    A MINTED key rebuilds anchored to its live per-mint fingerprint. A
    FINGERPRINT-LESS principal (an account user — a session-authenticated human,
    never minted) rebuilds with the empty fingerprint the whole seam treats as
    "no mint identity to anchor": the bind, the mid-turn re-assert, and the
    continuation rebind all match it against a policy that carries none, while
    the surrounding authority checks (policy exists, not disabled) keep refusing
    a deleted or disabled principal.

    With access control off the deployment's own identity is rebuilt, whatever key is given.
    """
    settings = access_control_settings()
    if not settings.enable:
        return DEPLOYMENT_IDENTITY
    enforcer = policy_enforcer(settings)
    version = await enforcer.current_policy_version()
    policy = await enforcer.get_policy_at(key, version)
    fingerprint = policy.policy_data.get(KEY_FINGERPRINT_CLAIM)
    if not isinstance(fingerprint, str):
        # Rebuilt against the seam-wide fingerprint-less spelling: a policy carrying no
        # fingerprint binds as an account principal, one carrying a non-string value
        # matches nothing and is refused as a fingerprint mismatch.
        fingerprint = ""
    try:
        return await build_execution_identity(key, bound_fingerprint=fingerprint)
    except PermissionDeniedError:
        return None


#: The write rule's refusal of a key the record's owner does not hold.
RUNS_AS_NOT_HELD = "runs_as names a key the owner does not hold"


class RunsAsWriteError(BadRequestError):
    """A fire-later record's write breaks the ``runs_as`` write rule."""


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
    owner's (a transferred record keeps its former owner's key, which its fire's bind refuses)
    and pass-role (the restore route is admin-fenced). Batching gives every record naming a key
    ONE verdict, rather than two store states either side of a mid-batch policy edit.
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
            raise _authority_refusal(key_id, key_id, "names no fingerprint", noun="key", reason=None)
        key = (key_id, bound_fingerprint)
        if key in self._verdict:
            recorded = self._verdict[key]
            if isinstance(recorded, ExecutionConditionError):
                raise ExecutionConditionError(str(recorded), principal=recorded.principal) from recorded
            if recorded is not None:
                raise IdentityAuthorityError(
                    str(recorded), principal=recorded.principal, defect=recorded.defect, reason=recorded.reason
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
    tool_registry: Any | None,
    preset_manager: Any | None,
) -> None:
    """Authorize ``identity`` to dispatch ``tool_name`` with ``call_arguments``.

    Returns on an allow; raises :class:`PermissionDeniedError` on a deny.

    ``tool_name`` is resolved through presets and extension branches to the operation it
    ultimately runs and the arguments it receives. An operation gets the full edge decision
    (:func:`check`), on policies read live. A NON-operation tool (connector, remote-MCP
    tool, toolbox) takes no per-call decision — its reach is bounded by exposure — but is
    still refused once the KEY stops carrying authority, re-read live here so a mid-turn
    revocation stops that turn's next dispatch.

    An unclassifiable dispatch raises
    :class:`~tai42_skeleton.authz.resolver.OperationSurfaceUnsettledError` (retriable
    ``reloading``) rather than being waved through as a capability, which would run a
    projected operation with no decision made about it.
    """
    settings = access_control_settings()
    if not settings.enable:
        return

    resolved = resolve_dispatch(tool_name, call_arguments, tool_registry=tool_registry, preset_manager=preset_manager)
    if resolved is None:
        # A capability tool takes no scope/jq/LEVEL decision, but the identity was built
        # once at fire-open and a turn outlives that moment, so the liveness question is
        # still asked. The identity's own terms are asked here: no check() to defer to.
        if identity.is_internal:
            return
        user_id = external_caller_id(identity)
        if identity.key_fingerprint is None:
            # An invariant breach: a gate-on execution identity always carries one — ""
            # for a fingerprint-less ACCOUNT principal (resolved by the ONE equality),
            # None never. Refuse rather than re-read with no anchor at all.
            raise PermissionDeniedError("access denied: bound execution identity carries no key fingerprint")
        await assert_identity_carries_authority(
            policy_enforcer(settings), user_id, bound_fingerprint=identity.key_fingerprint
        )
        return

    await check(identity, resolved.operation, resolved.call_arguments, settings=settings)


async def authorize_execution_agent_run(
    identity: CallerIdentity, agent_name: str, *, settings: AccessControlSettings | None = None
) -> None:
    """Authorize ``identity`` to run the agent ``agent_name`` through its base run door.

    The door is ``POST /api/agents/{agent_name}/runs``. The run door is a
    ``custom_route``, so it has no ``OperationMetadata`` and
    :func:`~tai42_skeleton.authz.check.check` cannot decide it. This names the concrete
    path directly and runs the SAME shared tail
    (:func:`~tai42_skeleton.authz.check._authorize_pinned_route`), so the door is no easier
    reached this way than over HTTP.

    Always a fire, so the tail's fire-mode guards all run. Returns on an allow; raises
    :class:`PermissionDeniedError` on a deny. Access control disabled allows, as does the
    internal principal; an identity with no user id denies fail-closed. A path resolving
    to no registered route is a fail-closed deny — the run door IS registered, so a miss
    means a torn surface, not an ungated one.
    """
    ac_settings = settings if settings is not None else access_control_settings()
    if not ac_settings.enable:
        return
    if identity.is_internal:
        return
    user_id = identity.user_id
    if user_id is None:
        raise PermissionDeniedError("access denied: no caller identity for an agent run")

    run_door = agent_run_path(agent_name)
    method = "POST"
    try:
        path = canonicalize_path(run_door)
        route = resolve_route_meta(path, method)
    except MalformedPathError as exc:
        raise PermissionDeniedError(
            f"access denied: {method} {run_door} is not a well-formed path for an agent run"
        ) from exc
    if route is None:
        raise PermissionDeniedError(f"access denied: {method} {path} does not resolve to a registered route")

    await _authorize_pinned_route(
        identity,
        ac_settings,
        user_id=user_id,
        path=path,
        method=method,
        route=route,
        is_execution_fire=True,
    )
