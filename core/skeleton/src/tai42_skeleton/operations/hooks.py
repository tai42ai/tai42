"""Hook-management operations — the authed hooks surface the Studio drives, over ``get_hooks_manager()``.

* ``list_hooks`` lists registered hooks (filtered to ``topic`` when given) plus the
  per-topic verifier bindings and each covered topic's derived ``trigger_auth`` — one
  read the Studio hooks UI consumes.
* ``register_hook`` registers a hook from its FLAT parameters (the client-facing
  ``HookRegister`` fields spread as arguments; the server-derived fingerprint is not
  among them) — an upsert, so it is the edit path too.
* ``unregister_hook`` removes a hook by name; an unknown name is a loud 404.
* ``list_verifiers`` lists the registered webhook-verifier names (the bind catalog).
* ``set_topic_verifier`` binds (or replaces) a topic's webhook verifier; an unknown
  verifier name is rejected at bind time (400).
* ``delete_topic_verifier`` removes a topic's binding — reopening its public ingress
  route to anyone who knows the topic name; a missing binding is a 404.
* ``list_hook_runs`` lists the kept hook runs (outstanding, failed, or both) with their
  totals, never their payloads; ``retry_hook_run`` re-queues a failed run as a fresh run
  with the same id; ``discard_hook_run`` deletes a failed run. A missing run is a 404 and a
  run that is not failed, or whose hook committed a resume or a take (retry only), a 409. A
  run whose hook stands out of the caller's reach is, to them, missing: not listed, not
  counted, a 404 to retry or discard.

These operations are the single source the ``/api/hooks*`` routes, the ``tai hooks``
CLI, and the MCP tool surface derive from — one definition behind every edge. Not all of
them project as MCP tools by DEFAULT: the three ``authority_changing`` ones —
``register_hook``, ``set_topic_verifier`` and ``delete_topic_verifier`` — are tier-2 and
reachable as tools only through an explicit ``api_tools.include``, because each wires
authority onto a public URL, or decides the lock on one. The rest project normally, and
the HTTP doors and the CLI cover every one of them either way. A hook's ``tool_kwargs``
can carry caller-supplied values, so the list read is secret-bearing; that is acceptable
on this authed surface (as with config env).

The two verifier operations are additionally ADMIN-ONLY: their routes are ``fenced``, so
the per-tag level pass hard-fences them at the HTTP edge and at both tool edges. A
binding is the only authentication a topic's public ingress route has, and the topic
namespace carries no owner to key a per-caller rule on.

Hook registration (an upsert, so the create AND the edit path) takes the ``runs_as``
write rule and binds a ``runs_as`` key, the identity the hook's fire runs as. Binding it
is a pass-role decision (:func:`~tai42_skeleton.operations._authority.assert_runs_as_bindable`),
taken BEFORE the write, so a refusal leaves no record behind.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NoReturn

from pydantic import BaseModel, Field
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.hooks import (
    HOOK_DELIVERY_BLURB,
    HOOK_KIND,
    HookParams,
    HookRegister,
    HookSubject,
    TopicVerifierBinding,
)
from tai42_contract.ownership import OwnedKindRegistration, OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import SessionInput
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.hooks.cache import get_hooks_manager
from tai42_skeleton.hooks.runs import runtime as hook_runs_runtime
from tai42_skeleton.hooks.runs.listing import listed_sections
from tai42_skeleton.hooks.runs.metrics import hook_run_metrics
from tai42_skeleton.hooks.runs.models import HookRun, HookRunsCursor
from tai42_skeleton.hooks.trigger_auth import webhook_trigger_auth
from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations._authority import assert_runs_as_bindable, resolve_caller
from tai42_skeleton.operations._paging import PageCursor, page_limit, page_size_field, read_cursor
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.errors import ConflictError, OperationFailedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
    upserted_ownership,
)
from tai42_skeleton.operations.record_target import (
    record_input_written,
    record_media_let_go,
)
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.operations.reference_graph import assert_blob_references_resolve
from tai42_skeleton.operations.response_models.hooks import (
    HookListView,
    HookRegisterResult,
    HookRunClaimIntentView,
    HookRunDiscarded,
    HookRunsPage,
    HookRunView,
    RemovedByName,
    RemovedByTopic,
    TopicVerifierView,
)
from tai42_skeleton.operations.response_models.shared import StringListResponse
from tai42_skeleton.ownership import owners_write, records_in_reach
from tai42_skeleton.utils.finite_json import UnstorableJsonError

logger = logging.getLogger(__name__)


class HookListQuery(BaseModel):
    """The hook listing's optional ``?topic=`` filter.

    Spec metadata only — the door parses its query at the HTTP edge.
    """

    topic: str | None = Field(
        default=None, description="Restrict the listing to hooks registered for this topic; omit for all hooks."
    )


@operation(
    summary="List registered hooks",
    tags=["hooks"],
    request_model=HookListQuery,
    response_model=HookListView,
)
async def list_hooks(topic: str | None = None) -> dict[str, Any]:
    """List registered hooks plus the per-topic verifier bindings.

    With a topic, lists only the hooks registered for that topic; without one,
    lists every registered hook — of either, those in the caller's reach. The response carries the hooks under ``items``
    (with ``total``), the per-topic verifier bindings under ``topic_verifiers``, and
    under ``trigger_auth`` how a topic's webhook ingress door authenticates its caller —
    DERIVED from the live verifier bindings just read, never stored. ``trigger_auth`` is
    keyed by every topic among the LISTED hooks plus every topic currently carrying a
    verifier binding (one may be bound before any hook exists on it), so under a
    ``topic`` filter it is neither a subset nor a superset of the listed topics.
    """
    manager = get_hooks_manager()
    hooks = await manager.list_hooks_by_topic(topic=topic) if topic else await manager.list_hooks()
    reached = [params for _, params in await records_in_reach(hooks.items())]
    items = [params.model_dump(mode="json") for params in reached]
    topic_verifiers = await manager.all_topic_verifiers()
    # Every topic the reader can see here: the listed hooks' topics plus every topic
    # carrying a binding (one may be bound before any hook is registered on it).
    topics = {params.topic for params in reached} | set(topic_verifiers)
    trigger_auth = {name: webhook_trigger_auth(verifier_bound=name in topic_verifiers) for name in sorted(topics)}
    return {
        "items": items,
        "total": len(items),
        "topic_verifiers": {name: binding.model_dump(mode="json") for name, binding in sorted(topic_verifiers.items())},
        "trigger_auth": trigger_auth,
    }


# The jq-typed flat params carry the ``x-tai42-expression`` vendor annotation so the
# generated MCP tool form (the RunPanel door) recognizes them as jq — the model-level
# annotation on ``HookRegister``'s expressions never reaches this FLAT projection, which
# fastmcp derives from the signature alone. The payloads state the HOOK surface's facts:
# every expression runs over the parsed webhook delivery (payload_parser merges structured
# bodies — JSON objects, XML, form fields — top-level with the query string; arbitrary text
# arrives under raw_body). A hook's condition proceeds on any TRUTHY result (``bool(result)``,
# unlike access control's strict-true); the four door-contract expressions each read the run's
# currently parked interactions as ``$parked`` beside the delivery. Declared as ``Annotated``
# metadata on the parameter type so the schema fastmcp builds off the flat signature carries
# it; schema METADATA only, never validation.
# The parked-interactions variable every door-contract flat param reads as ``$parked``.
_HOOK_PARKED_VARIABLE = (
    "parked",
    "the run's currently parked interactions on the hook's subject — each with its id, status, to, "
    "asked_by, question and answer-format fields",
    [{"id": "i-42", "status": "asking", "to": "caller", "asked_by": ["main"], "answer_format": "confirm"}],
)
_HOOK_CONDITION_PARAM = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="condition",
                blurb=HOOK_DELIVERY_BLURB,
                returns="truthy to fire the hook; a falsy result skips it",
                caveats=[
                    "an absent/empty condition always fires; a present condition that "
                    "produces no output errors the fire loudly (it is not a silent skip)"
                ],
            )
        }
    ),
]
_HOOK_START_EXPR_PARAM = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="start expression",
                blurb=HOOK_DELIVERY_BLURB,
                variables=[_HOOK_PARKED_VARIABLE],
                returns="an object — the fired tool's kwargs (the hook's static tool_kwargs win on a key clash)",
                caveats=[
                    "absent fires the tool with its static tool_kwargs only; a present start expression "
                    "must yield an object or null — null starts nothing (the run may still be "
                    "cancelled/resumed by the other expressions)"
                ],
            )
        }
    ),
]
_HOOK_CANCEL_EXPR_PARAM = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="cancel expression",
                blurb=HOOK_DELIVERY_BLURB,
                variables=[_HOOK_PARKED_VARIABLE],
                returns="null (cancel nothing), a parked interaction id, or a list of ids to cancel",
            )
        }
    ),
]
_HOOK_RESUME_EXPR_PARAM = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="resume expression",
                blurb=HOOK_DELIVERY_BLURB,
                variables=[_HOOK_PARKED_VARIABLE],
                returns=(
                    "null (resume nothing), {id, payload} to resume an ask with an answer, a bare id to "
                    "take a waiting outcome, or a list of these"
                ),
            )
        }
    ),
]
_HOOK_EXTRAS_EXPR_PARAM = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="extras expression",
                blurb=HOOK_DELIVERY_BLURB,
                variables=[_HOOK_PARKED_VARIABLE],
                returns="the extras mapping handed to the started target; null for no extras",
            )
        }
    ),
]


# ``authority_changing``: registering binds an api-key identity onto a topic the PUBLIC
# ``/universal_webhook/{topic}`` route fires unauthenticated.
@operation(
    summary="Register a hook",
    tags=["hooks"],
    destructive=True,
    authority_changing=True,
    errors=[BadRequestError, ConflictError, NotFoundError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=HookRegister,
    response_model=HookRegisterResult,
)
async def register_hook(
    name: str,
    topic: str,
    target_kind: ConversationTargetKind,
    target_name: str,
    runs_as: str | None = None,
    tool_kwargs: dict[str, Any] | None = None,
    input: SessionInput | None = None,  # noqa: A002 - the request member's name
    condition: _HOOK_CONDITION_PARAM = None,
    start_expr: _HOOK_START_EXPR_PARAM = None,
    cancel_expr: _HOOK_CANCEL_EXPR_PARAM = None,
    resume_expr: _HOOK_RESUME_EXPR_PARAM = None,
    extras_expr: _HOOK_EXTRAS_EXPR_PARAM = None,
    *,
    subject: HookSubject | None = None,
    state_binding: StateBinding | None = None,
    run_max_attempts: int | None = None,
) -> dict[str, Any]:
    """Register a hook from its flat parameters — an UPSERT (the create path and the edit path).

    Supports conditional execution (``condition``) and the four door-contract expressions
    (``start_expr`` builds the fired tool's kwargs, or a session or agent target's whole input;
    ``cancel_expr`` / ``resume_expr`` act on the run's parked interactions; ``extras_expr`` builds
    the started run's extras) — each a templated text carrying its jq inline or by stored id — plus
    a tool target's dynamic arguments.
    A new name is a create, owned by the acting principal and private; an existing name is
    its owner's edit, its ownership fields kept. ``runs_as`` is the key every fire runs as
    (the write rule: required with access control on, refused with it off; a key of the
    hook's owner); the caller's authority
    to delegate it and its usability by a tokenless fire are decided BEFORE the upsert, so
    a refusal stores nothing and leaves any existing hook of that name untouched. Returns
    ``{"registered", "name"}``; ``registered`` is ``True`` for a create and a replace
    alike. A ``tool`` target and every name its ``tool_kwargs`` compose must be served (a 400);
    a ``session`` target must be a session of the hook's owner and an ``agent`` target a template
    the owner may use, and a stored ``input`` one the input act would take, its media claimed by the
    hook (each a 400 naming its ``field``); what ``start_expr`` builds at fire is judged at fire.
    """
    register = validate_body(
        HookRegister,
        {
            "name": name,
            "topic": topic,
            "target_kind": target_kind,
            "target_name": target_name,
            "runs_as": runs_as,
            "tool_kwargs": tool_kwargs or {},
            "input": input,
            "run_max_attempts": run_max_attempts,
            "subject": subject,
            "state_binding": state_binding,
            "condition": condition,
            "start_expr": start_expr,
            "cancel_expr": cancel_expr,
            "resume_expr": resume_expr,
            "extras_expr": extras_expr,
        },
        "hook params",
    )
    caller = await resolve_caller()
    async with upserted_ownership(HOOK_KIND, name, read=lambda: _hook_named(name)) as ownership:
        runs_as_fingerprint = await assert_runs_as_bindable(
            caller, HOOK_KIND.noun.one, runs_as, owner=ownership["owner"]
        )
        previous = await _hook_named(name)
        held = [] if previous is None or previous.input is None else list(previous.input.attachments)
        if register.target_kind == "tool":
            await assert_blob_references_resolve(
                RegistryReference("hook tool", target_name), target_name, tool_kwargs or {}, "tool_kwargs"
            )
        async with record_input_written(
            "hook", name, register.target_kind, target_name, register.input, owner=ownership["owner"], held=held
        ):
            # The stored record adds only server-composed fields to the validated body, so a refusal here
            # is a fault. The write service runs inside the definition mapping: a jq the compile check refuses
            # and a binding the states store refuses are each a 4xx that stores no hook; a store or
            # transport failure stays unmapped (a 500).
            params = HookParams(**dict(register), **ownership, runs_as_fingerprint=runs_as_fingerprint)
            with definition_door("hook params"):
                registered = await get_hooks_manager().register(params)
    return {"registered": registered, "name": name}


@operation(
    summary="Unregister a hook",
    tags=["hooks"],
    destructive=True,
    errors=[*OWNER_ACT_ERRORS],
    response_model=RemovedByName,
)
async def unregister_hook(name: str) -> dict[str, Any]:
    """Unregister a hook by name, its owner's act. A hook not in the caller's reach is a loud 404.

    Returns ``{"removed", "name"}``.
    """
    async with owners_write(HOOK_KIND, name, OwnershipAct.DELETE, read=lambda: _reached_hook(name)) as hook:
        if not await _removed_hook(hook):
            raise RecordOutOfReachError(HOOK_KIND, name)
    return {"removed": True, "name": name}


async def _removed_hook(hook: HookParams) -> bool:
    """Remove ``hook`` and let go of the media its stored input held; whether one was stored."""
    held = [] if hook.input is None else hook.input.attachments
    async with record_media_let_go("hook", hook.name, held, ()):
        return await get_hooks_manager().unregister(name=hook.name)


@operation(
    summary="Share a hook",
    tags=["hooks"],
    errors=[BadRequestError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_hook(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the hook ``name`` with the principals named, or with ``*`` (the whole deployment), its owner's act."""
    return await share_record(HOOK_KIND, name, share_with, read=lambda: _reached_hook(name), write=_rewrite_hook)


@operation(
    summary="Unshare a hook",
    tags=["hooks"],
    errors=[*OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_hook(name: str) -> SharedRecordView:
    """Return the hook ``name`` to private, its owner's act."""
    return await share_record(HOOK_KIND, name, None, read=lambda: _reached_hook(name), write=_rewrite_hook)


async def _hook_named(name: str) -> HookParams | None:
    return (await get_hooks_manager().list_hooks()).get(name)


async def hook_names_media(name: str, media_id: str) -> bool:
    """Whether the stored input of the hook ``name`` names ``media_id`` (the media's reader)."""
    hook = await _hook_named(name)
    return hook is not None and hook.input is not None and media_id in hook.input.attachments


async def _reached_hook(name: str) -> HookParams:
    hook = await _hook_named(name)
    if hook is None:
        raise RecordOutOfReachError(HOOK_KIND, name)
    return hook


async def _rewrite_hook(hook: HookParams) -> None:
    if not await get_hooks_manager().rewrite(hook):
        raise RecordOutOfReachError(HOOK_KIND, hook.name)


def hook_registration() -> OwnedKindRegistration:
    """The hook kind's ownership registration, over the hooks manager."""

    async def read_all() -> list[tuple[str, HookParams]]:
        return list((await get_hooks_manager().list_hooks()).items())

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        leaving = records_to_remove(owner, names, await read_all())
        for hook in leaving.values():
            if hook is not None:
                await _removed_hook(hook)
        return list(leaving)

    return whole_store_registration(
        HOOK_KIND,
        read_all=read_all,
        rewrite=lambda _name, _as_read, hook: _rewrite_hook(hook),
        remove_with_owner=remove_with_owner,
        share_route="/api/hooks/{name}/share",
    )


@operation(summary="List registered webhook verifiers", tags=["hooks"], response_model=StringListResponse)
async def list_verifiers() -> list[str]:
    """The sorted names of every registered webhook verifier — the catalog the Studio bind form offers.

    Offered instead of free text. Names ONLY: a verifier object and a bound config are
    secret-adjacent and never leave this door. An empty registry (no verifier lifecycle
    module loaded) is a valid state, so it returns ``[]``.
    """
    # Reached through the concrete app singleton because ``names`` rides the skeleton
    # facet, not the tai42-contract ``AppWebhookVerifiers`` protocol.
    from tai42_skeleton.app import instance

    return instance.app.webhook_verifiers.names()


# ``authority_changing``: binding is also REBINDING — it replaces the lock a topic
# already carries, so fencing only the unbind would leave the rebind as its bypass.
@operation(
    summary="Bind a webhook verifier to a topic",
    tags=["hooks"],
    destructive=True,
    authority_changing=True,
    errors=[BadRequestError],
    request_model=TopicVerifierBinding,
    response_model=TopicVerifierView,
)
async def set_topic_verifier(topic: str, verifier: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bind (or replace) a topic's webhook verifier.

    The verifier name is resolved against the registry here — an unknown name is
    rejected at BIND time (400), never left to fail at delivery. A ``config`` the store
    cannot hold and read back is a 400 too, and the topic keeps the binding it had.
    """
    try:
        tai42_app.webhook_verifiers.get(verifier)
    except Exception as exc:
        raise BadRequestError(f"unknown webhook verifier: {verifier!r}") from exc
    try:
        await get_hooks_manager().set_topic_verifier(topic, {"verifier": verifier, "config": config or {}})
    except UnstorableJsonError as exc:
        raise BadRequestError(str(exc)) from exc
    return {"topic": topic, "verifier": verifier}


# ``authority_changing``: the binding is the ONLY authentication
# ``/universal_webhook/{topic}`` has — unbinding reopens that public route and takes every
# out-of-service trigger link on the topic back into service.
@operation(
    summary="Unbind a topic's webhook verifier",
    tags=["hooks"],
    destructive=True,
    authority_changing=True,
    errors=[NotFoundError],
    response_model=RemovedByTopic,
)
async def delete_topic_verifier(topic: str) -> dict[str, Any]:
    """Remove a topic's verifier binding, reopening its public ingress route.

    A missing binding is a loud 404.
    """
    removed = await get_hooks_manager().delete_topic_verifier(topic)
    if not removed:
        raise NotFoundError(f"no verifier bound to topic: {topic!r}")
    return {"removed": True, "topic": topic}


# -- hook runs: the operator doors over failed and outstanding runs ------------

_MAX_RUNS_PAGE_SIZE = 200
_DEFAULT_RUNS_PAGE_SIZE = 50


def _run_time(value: float) -> datetime:
    return datetime.fromtimestamp(value, tz=UTC)


def hook_run_view(run: HookRun) -> dict[str, Any]:
    """A hook run as the doors serve it: no event payload, no start spec."""
    intent = run.claim_intent
    return HookRunView(
        id=run.id,
        topic=run.topic,
        hook=run.hook,
        status=run.status,
        attempts=run.attempts,
        next_attempt_at=_run_time(run.next_attempt_at),
        acted=run.acted,
        acted_ids=list(run.acted_ids),
        claim_intent=None if intent is None else HookRunClaimIntentView(action=intent.action, ids=list(intent.ids)),
        last_error=run.last_error,
        last_error_kind=run.last_error_kind,
        created_at=_run_time(run.created_at),
        failed_at=None if run.failed_at is None else _run_time(run.failed_at),
    ).model_dump(mode="json")


def _refused_retry_text(run: HookRun) -> str:
    """Why a failed run whose hook committed a resume or a take cannot be retried, and what to do."""
    ids = list(run.acted_ids)
    if run.acted == "resume":
        return (
            f"hook run {run.id}: its hook resumed {ids}; the resumed run's continuation keeps its due record "
            "and the interactions reaper redelivers it, so a retry would act on it twice. Discard this run "
            "once handled."
        )
    return (
        f"hook run {run.id}: its hook took the waiting outcome of {ids}; a taken outcome is removed when it "
        "is taken and nothing redelivers it, so a retry cannot take it again. Its failure is in last_error. "
        "Discard this run once handled."
    )


def _no_run(run_id: str) -> NotFoundError:
    return NotFoundError(f"no hook run {run_id}")


async def _out_of_reach(standing: Mapping[str, HookParams]) -> frozenset[tuple[str, str]]:
    """The hooks of ``standing``, keyed by name, the caller does not reach, each its topic and its name."""
    reached = {name for name, _ in await records_in_reach(standing.items())}
    return frozenset((hook.topic, name) for name, hook in standing.items() if name not in reached)


async def _assert_run_reached(run_id: str) -> None:
    """Refuse, as a run that is not there, one whose hook stands under its topic and name out of the caller's reach."""
    manager = get_hooks_manager()
    run = await manager.get_hook_run(run_id)
    if run is None:
        raise _no_run(run_id)
    hook = (await manager.list_hooks_by_topic(run.topic)).get(run.hook)
    if await _out_of_reach({} if hook is None else {run.hook: hook}):
        raise _no_run(run_id)


def _refuse_absent(run_id: str, outcome: str) -> NoReturn:
    if outcome == "missing":
        raise _no_run(run_id)
    raise ConflictError(f"hook run {run_id} is not failed")


class HookRunsQuery(BaseModel):
    """The page of kept hook runs to read: those in one ``status``, or every one."""

    status: Literal["outstanding", "failed"] | None = Field(
        default=None,
        description="`outstanding` lists the pending and running runs, `failed` the failed ones; omit for both.",
    )
    page_size: int = page_size_field("Runs", _DEFAULT_RUNS_PAGE_SIZE)
    cursor: PageCursor = None


@operation(
    summary="List hook runs",
    tags=["hooks"],
    errors=[BadRequestError],
    request_model=HookRunsQuery,
    response_model=HookRunsPage,
)
async def list_hook_runs(
    status: Literal["outstanding", "failed"] | None = None,
    page_size: int = _DEFAULT_RUNS_PAGE_SIZE,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Kept hook runs, with the outstanding and failed totals; never their payloads.

    The runs of a standing hook out of the caller's reach are neither listed nor counted.
    ``status`` ``outstanding`` lists the pending and running runs, the soonest due first;
    ``failed`` the failed runs, the most recently failed first; none lists both, outstanding
    first. A page holds at most ``page_size`` runs, capped at the door's largest page, never refused
    above it; a ``page_size`` below 1 is a 400. ``cursor`` continues from a page's ``next_cursor``.
    """
    limit = page_limit(page_size, max_page_size=_MAX_RUNS_PAGE_SIZE)
    sections = listed_sections(status)
    after = read_cursor(cursor, lambda token: HookRunsCursor.from_token(token, sections))
    manager = get_hooks_manager()
    hidden = await _out_of_reach(await manager.list_hooks())
    page = await manager.list_hook_runs(status, limit, after, hidden=hidden)
    counts = await manager.count_hook_runs(hidden=hidden)
    return {
        "items": [hook_run_view(run) for run in page.items],
        "next_cursor": page.next_cursor,
        "outstanding": counts.outstanding,
        "failed": counts.failed,
    }


@operation(
    summary="Retry a failed hook run",
    tags=["hooks"],
    destructive=False,
    errors=[NotFoundError, ConflictError],
    response_model=HookRunView,
)
async def retry_hook_run(id: str) -> dict[str, Any]:  # noqa: A002 - the door's path parameter
    """Re-queue a failed hook run as a fresh run with the same id, and so the same idempotency key.

    A run whose hook started its tool replays that start alone; any other runs its hook again on
    the current parked entries. A run whose hook committed a resume or a take is refused: retrying
    it would act twice, so it can only be discarded. A run of a hook out of the caller's reach is a 404.
    Answers the re-queued run.
    """
    await _assert_run_reached(id)
    manager = get_hooks_manager()
    now = hook_runs_runtime.now()
    spawn = hook_runs_runtime.spawns_attempts_now()
    if spawn:
        result = await manager.retry_hook_run(
            id,
            now,
            claimed_by=hook_runs_runtime.claimed_by(),
            lease_until=now + manager.settings.run_lease_seconds,
        )
    else:
        result = await manager.retry_hook_run(id, now)
    if result.outcome == "refused":
        if result.run is None:
            raise RuntimeError(f"the hook-run store refused retrying {id} without the run")
        raise ConflictError(_refused_retry_text(result.run))
    if result.outcome != "ok":
        _refuse_absent(id, result.outcome)
    run = result.run
    if run is None:
        raise RuntimeError(f"the hook-run store re-queued {id} without the run")
    hook_run_metrics().retried.inc()
    logger.info("hook run %s (%s on %s) retried by an operator", run.id, run.hook, run.topic)
    if spawn:
        hook_runs_runtime.spawn_attempt(run)
    return hook_run_view(run)


@operation(
    summary="Discard a failed hook run",
    tags=["hooks"],
    destructive=True,
    errors=[NotFoundError, ConflictError],
    response_model=HookRunDiscarded,
)
async def discard_hook_run(id: str) -> dict[str, Any]:  # noqa: A002 - the door's path parameter
    """Delete a failed hook run for good: its hook never runs again for that event.

    A run of a hook out of the caller's reach is a 404.
    """
    from tai42_skeleton.access_control.user import request_identity

    await _assert_run_reached(id)
    outcome = await get_hooks_manager().discard_hook_run(id)
    if outcome != "ok":
        _refuse_absent(id, outcome)
    principal, _restricted = request_identity()
    hook_run_metrics().discarded.inc()
    logger.warning("hook run %s discarded by %s", id, principal)
    return {"discarded": id}
