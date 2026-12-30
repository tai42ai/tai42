"""The abstract hooks-manager base: hook registration, the hook-run store, and the hook fire."""

from __future__ import annotations

import logging
import secrets
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import ErrorKind, OperationError

if TYPE_CHECKING:
    from tai42_kit.interactions import DoorContractOutcome

    from tai42_skeleton.tools.binding_save import BindingRegion

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.hooks.models import HookParams, HookSubject, TopicVerifierBinding
from tai42_contract.interactions import ToolHandOver, VisitAct
from tai42_contract.interactions.door_contract import PARKED_VARIABLE
from tai42_contract.monitoring import MonitoringLevel, SpanKind
from tai42_contract.ownership import OwnershipAct, RecordDisabledError
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY
from tai42_kit.interactions import door_contract_view, evaluate_door_contract, parked_entries_for_jq
from tai42_kit.template.stored_names import reads_stored_text
from tai42_kit.utils.data import run_jq_first
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library import bound_view
from tai42_kit.utils.data.jq_util import compile_check
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.execution import IdentityBindError, bind_execution_identity
from tai42_skeleton.hooks.runs.models import (
    AcceptResult,
    ClaimIntent,
    DispatchKey,
    HookRun,
    HookRunActed,
    HookRunCounts,
    HookRunsCursor,
    HookRunsPage,
    HookRunsSection,
    ReplayClaim,
    RetryResult,
    StartSpec,
)
from tai42_skeleton.hooks.session_fire import fire_hook_input
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.monitoring import get_monitoring
from tai42_skeleton.ownership import check_act
from tai42_skeleton.states.context import state_context
from tai42_skeleton.storage.references import assert_templates_recorded, assert_templates_usable
from tai42_skeleton.template.stored_refs import hook_template_refs

#: The door every hook fire enters through.
HOOK_DOOR = DoorDeclaration(
    name="hook",
    identity="record",
    thread="session",
    may_start=("tool-run", "model-call"),
    studio_page="hooks",
    owner=__name__,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def hook_fire_scope(hook: HookParams, door: str) -> AsyncIterator[None]:
    """Run the ``async with`` body — one fire of ``hook`` under ``door`` — as the hook's ``runs_as`` key.

    The key must be one of the hook's owner's, and the fire is a use of the hook: a disabled
    hook is refused ``hook <name> is disabled`` before the body. The body is the whole fire,
    its condition first: everything it renders renders as the hook's key.
    """
    async with bind_execution_identity(
        hook.runs_as, bound_fingerprint=hook.runs_as_fingerprint, door=door, owner=hook.owner
    ):
        await check_act(hook, OwnershipAct.USE, name=hook.name)
        yield


class TopicFiresNoHookError(OperationError):
    """No hook on a topic may fire now: each refused its bind or its use; ``refusals`` holds each by hook name."""

    status: ClassVar[int] = 503
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self, refusals: Mapping[str, IdentityBindError | RecordDisabledError]) -> None:
        """Join every hook's refusal text, in hook-name order."""
        super().__init__("; ".join(str(refusals[name]) for name in sorted(refusals)))
        self.refusals = {name: refusals[name] for name in sorted(refusals)}


class BaseHooksManager(ABC):
    """Base for hook managers: registration, per-topic verifier bindings, and the hook-run store.

    Backends supply the storage of hooks, verifier bindings, the replay seen-set and the hook-run
    jobs; this base supplies the accept, the condition check and the hook fire every attempt runs.
    """

    def __init__(self, settings: HooksSettings):
        """Store ``settings``."""
        self.settings = settings

    @staticmethod
    async def validate_jq_fields(params: HookParams) -> None:
        """Reject an inline expression that does not render or that the jq compile check refuses, as its fire does.

        A broken expression would otherwise surface only as a hook that never fires
        (indistinguishable from a false condition). The fire renders each expression as a
        template, then runs the program in the hook owner's view of the jq library; so does this
        check, rendering as the writer, for each text that loads no stored file. A text loading
        one is not rendered here: one naming it by id or by a literal name is checked by the entry
        against its records; one computing the name is checked at each fire, where every such text
        renders and compiles. The four door-contract expressions read the run's parked
        interactions as ``$parked``, so they are compiled with that variable declared.
        """
        fields: list[tuple[str, TemplatedText | None, tuple[str, ...]]] = [
            ("condition", params.condition, ()),
            ("subject.key_expr", params.subject.key_expr if params.subject is not None else None, ()),
        ]
        fields += [
            (field, getattr(params, field), (PARKED_VARIABLE,))
            for field in ("start_expr", "cancel_expr", "resume_expr", "extras_expr")
        ]
        for field, text, variables in fields:
            if text is None or not text.content or reads_stored_text(text):
                continue
            try:
                program = await tai42_app.storage.resource_manager.render_templated_text(text)
            except TemplateRenderError as exc:
                raise ValueError(f"hook {params.name!r}: {field} {exc}") from exc
            try:
                async with bound_view(params.owner):
                    await compile_check(program, variables=variables)
            except JqProgramError as exc:
                raise ValueError(f"hook {params.name!r}: {field} is refused: {exc}") from exc

    @staticmethod
    async def _condition_holds(hook: HookParams, payload: dict[str, Any]) -> bool:
        writer = get_monitoring().writer
        with writer.start_span(name="hook_check_condition", kind=SpanKind.CHAIN):
            raw_condition = (
                await tai42_app.storage.resource_manager.render_templated_text(hook.condition)
                if hook.condition is not None
                else ""
            )
            writer.update_current_span(metadata={"hook_name": hook.name, "raw_condition": raw_condition})

            if not raw_condition:
                return True

            try:
                async with bound_view(hook.owner):
                    result = await run_jq_first(raw_condition, payload)
            except Exception as e:
                # A genuine jq EVALUATION error at fire time must surface loudly
                # (the registration-time validator's docstring promises this), not
                # be swallowed as a skipped hook -- a skip is indistinguishable
                # from a condition that cleanly evaluated to false. A condition
                # that evaluates without error to a falsy value still skips below.
                writer.update_current_span(level=MonitoringLevel.ERROR, status_message=error_text(e))
                raise
            return bool(result)

    @staticmethod
    async def _run_hook(
        hook: HookParams,
        payload: dict[str, Any],
        tool_kwargs_override: dict[str, Any] | None = None,
        *,
        door: str,
        idempotency_key: str,
        mark_acted: Callable[[VisitAct, StartSpec | None], Awaitable[None]],
    ) -> None:
        """Fire one hook AS the hook's ``runs_as`` key, under ``door``, reporting each action it takes.

        The bind stays HERE, inside the attempt's own task, so a hook is never fired under another
        hook's key or the server's unbounded authority; a hook carrying no key binds the
        deployment's own identity with access control off and is refused by the bind with it on.
        The condition is part of the fire: it renders under the bind, after the use check, and a
        false one ends the fire there, before the door contract.
        ``mark_acted`` hears every notice the visit gives before and after it acts; a start notice
        carries the :class:`StartSpec` the start runs with, so the start alone can be replayed.
        ``idempotency_key`` reaches the started tool as its ``TOOL_EXTRA_IDEMPOTENCY_KEY`` extra. A
        session or agent target's fire is one input of a session under that key as its id
        (:func:`~tai42_skeleton.hooks.session_fire.fire_hook_input`), so an attempt made again delivers
        the input the first delivered; ``tool_kwargs_override`` shapes a tool's run alone. The fire's
        span holds both kwargs with each value the target tool's schema marks a secret wrapped.
        """
        # Imported at call time: the operation module runs a module-level app-lifecycle
        # decorator, so a top-level import would force it to load before the app is bound.
        from tai42_skeleton.app import instance
        from tai42_skeleton.operations.tool_runs import run_recorded

        async def recorded(tool_kwargs: dict[str, Any] | None) -> dict[str, Any] | None:
            if not tool_kwargs or hook.target_kind != "tool":
                return tool_kwargs
            return await instance.app._tool_binding.recorded_arguments(hook.target_name, tool_kwargs)

        writer = get_monitoring().writer
        with writer.start_span(name="hook_run_tool", kind=SpanKind.CHAIN):
            writer.update_current_span(
                metadata={
                    "target_kind": hook.target_kind,
                    "target_name": hook.target_name,
                    "tool_kwargs": await recorded(hook.tool_kwargs),
                    "tool_kwargs_override": await recorded(tool_kwargs_override),
                }
            )
            async with hook_fire_scope(hook, door):
                if not await BaseHooksManager._condition_holds(hook, payload):
                    return
                hook_context = await _hook_state_context(hook, payload, door)
                with state_context(hook_context):
                    if hook.target_kind != "tool":
                        await fire_hook_input(hook, payload, hook_context, input_id=idempotency_key)
                        return
                    # The door contract reads the run's own parked interactions as ``$parked``;
                    # fetch them once over the hook's own state context and feed them to the pure
                    # evaluator, so the cancel/resume/start/extras it yields are a function of the
                    # event payload and that injected list.
                    parked = await tai42_app.interactions.list_parked_for(hook_context)
                    async with door_contract_view(hook, hook.owner):
                        outcome = await evaluate_door_contract(hook, payload, parked_entries_for_jq(parked))
                    tool_input = _hook_tool_input(hook, outcome, tool_kwargs_override)
                    start_spec = (
                        None
                        if tool_input is None
                        else StartSpec(
                            tool=hook.target_name,
                            input=tool_input,
                            extras=dict(outcome.extras),
                            state_context=hook_context,
                            state_binding=hook.state_binding,
                        )
                    )

                    async def _on_act(act: VisitAct) -> None:
                        await mark_acted(act, start_spec if act.action == "start" else None)

                    # ``receives_outcome=False``: a hook is a receiver-less door — a started target
                    # that async-parks is subject-tracked, and a ``resume_expr`` resume of a
                    # ``to="caller"`` entry fires the run's own delivery rather than returning inline.
                    # ``visit`` deposits ``state_binding`` around ``start`` alone (never around a
                    # resume's continuation), so the hook keeps no ambient tool-invocation deposit.
                    await tai42_app.interactions.hand_over_to_tool(
                        ToolHandOver(
                            target_name=hook.target_name,
                            cancel=outcome.cancel,
                            resume=outcome.resume,
                            start=(
                                None
                                if tool_input is None
                                else recorded_start(hook.target_name, tool_input, run_recorded, idempotency_key)
                            ),
                            extras=outcome.extras,
                            state_binding=hook.state_binding,
                            binding_owner=hook.owner,
                            receives_outcome=False,
                            on_act=_on_act,
                        )
                    )

    async def register(self, params: HookParams) -> bool:
        """Register the hook described by ``params``, the register door's write; return whether it was newly added.

        Each stored template id it and its binding name is the writer's use of that file; then
        :meth:`_write`, which attaches the binding's templates.
        """
        from tai42_skeleton.tools import binding_save

        await assert_templates_usable(hook_template_refs(params), ValueError)
        return await self._write(params, binding_save.saved_binding)

    async def restore(self, params: HookParams) -> bool:
        """Store the restored hook ``params``, the backup restore's write; return whether it was newly added.

        A restore is no principal's use: each stored template id it and its binding name must be
        a stored file the records hold, none is rendered and no template is attached; then
        :meth:`_write`.
        """
        from tai42_skeleton.tools import binding_save

        await assert_templates_recorded(hook_template_refs(params), ValueError)
        return await self._write(params, binding_save.restored_binding)

    async def _write(self, params: HookParams, binding_region: BindingRegion) -> bool:
        """Store ``params`` once its references are checked; return whether it was newly added.

        The inline expressions render and compile, then a carried state binding opens the entry's
        ``binding_region`` and the backend stores the hook inside it. A refusal raises before
        anything is stored; a store failure detaches what the region attached.
        """
        from tai42_skeleton.app import instance

        await self.validate_jq_fields(params)
        if params.state_binding is None:
            return await self._store_hook(params)
        from tai42_skeleton.tools.programs_attach_guard import hook_holder

        async with binding_region(
            instance.app, params.state_binding, holder=hook_holder(params.name), owner=params.owner
        ):
            return await self._store_hook(params)

    @abstractmethod
    async def _store_hook(self, params: HookParams) -> bool:
        """Store the already-validated hook ``params``; return whether it was newly added."""
        ...

    @abstractmethod
    async def rewrite(self, params: HookParams) -> bool:
        """Replace the stored hook ``params`` names, on its own topic, with ``params``; ``False`` when none is there.

        The write of a hook whose definition is unchanged — its ownership fields rewritten — so it
        takes none of :meth:`register`'s checks and never stores a hook an unregister removed.
        """
        ...

    @abstractmethod
    async def unregister(self, name: str) -> bool:
        """Remove the hook named ``name``; return whether one was removed."""
        ...

    @abstractmethod
    async def list_hooks(self) -> dict[str, HookParams]:
        """Return every registered hook, keyed by name, in name order."""
        ...

    @abstractmethod
    async def list_hooks_by_topic(self, topic: str) -> dict[str, HookParams]:
        """Return the hooks bound to ``topic``, keyed by name, in name order."""
        ...

    # -- Per-topic webhook-verifier bindings ---------------------------------
    #
    # A binding is the ``{"verifier": <name>, "config": {...}}`` shape validated
    # against ``TopicVerifierBinding`` naming a registered webhook verifier and its
    # per-topic config. The config carries a ``secret_env`` (an env var NAME),
    # never a secret value. Both manager backends validate on write and read, and the
    # reads return the model.

    @abstractmethod
    async def set_topic_verifier(self, topic: str, binding: dict[str, Any]) -> None:
        """Store the webhook-verifier ``binding`` for ``topic``."""
        ...

    @abstractmethod
    async def get_topic_verifier(self, topic: str) -> TopicVerifierBinding | None:
        """Return the webhook-verifier binding for ``topic``, or ``None`` when none is set."""
        ...

    @abstractmethod
    async def delete_topic_verifier(self, topic: str) -> bool:
        """Remove ``topic``'s webhook-verifier binding; return whether one was removed."""
        ...

    @abstractmethod
    async def all_topic_verifiers(self) -> dict[str, TopicVerifierBinding]:
        """Return every topic's webhook-verifier binding, keyed by topic."""
        ...

    # -- Hook runs -------------------------------------------------------------
    #
    # An accepted event is kept as one job per hook on its topic, in the same store as the hooks.
    # A webhook delivery id is claimed in the same atomic step as the jobs are written, so a
    # delivery is answered ``already_seen`` only once its runs are kept, and a failed write leaves
    # no claim behind. Every write on a claimed job is fenced on its ``claimed_by``: a writer that
    # lost the job changes nothing, logs a WARNING and gets False (or None).

    @abstractmethod
    async def _accept_runs(
        self,
        topic: str,
        jobs: list[HookRun],
        replay_claim: ReplayClaim | None,
        claimed_by: str | None,
        lease_until: float | None,
    ) -> bool:
        """Write ``jobs`` and take ``replay_claim`` on ``topic`` in one atomic step; False (nothing written) when seen.

        Each job is indexed as due on its lease when ``claimed_by`` is given, else due on its
        ``next_attempt_at``. A topic with no hooks passes no job and still takes the claim.
        """
        ...

    @abstractmethod
    async def _claim_due_runs(
        self, now: float, limit: int, claimed_by: str, lease_until: float, exclude: frozenset[str]
    ) -> list[HookRun]:
        """Claim up to ``limit`` due jobs (pending and due, or running with a lapsed lease), skipping ``exclude``.

        Each claimed job is set ``running`` under ``claimed_by`` until ``lease_until`` with one more
        attempt counted; a job that was ``running`` comes back with ``reclaimed`` set.
        """
        ...

    @abstractmethod
    async def _renew_lease(self, run_id: str, claimed_by: str, lease_until: float) -> bool:
        """Extend the lease of a job this claimer holds."""
        ...

    @abstractmethod
    async def _mark_acted(self, run_id: str, claimed_by: str, act: VisitAct, start_spec: StartSpec | None) -> bool:
        """Record a visit notice on the job.

        A ``before`` notice of a cancel or a start sets ``acted``, appends its ids to ``acted_ids``
        and writes ``start_spec`` when given; a ``before`` notice of a resume or a take writes the
        claim intent; a ``committed`` notice sets ``acted``, appends its ids and clears the intent.
        """
        ...

    @abstractmethod
    async def _clear_intent(self, run_id: str, claimed_by: str) -> bool:
        """Clear the job's claim intent, leaving ``acted`` as it is."""
        ...

    @abstractmethod
    async def _finish_run(self, run_id: str, claimed_by: str) -> bool:
        """Delete a job that succeeded (or whose condition was false)."""
        ...

    @abstractmethod
    async def _reschedule_run(
        self, run_id: str, claimed_by: str, next_attempt_at: float, error: str, kind: str
    ) -> bool:
        """Set the job pending, due at ``next_attempt_at``, with its last failure; the claim intent is kept."""
        ...

    @abstractmethod
    async def _fail_run(
        self,
        run_id: str,
        claimed_by: str,
        error: str,
        kind: str,
        failed_at: float,
        acted: HookRunActed,
        acted_ids: tuple[str, ...],
        claim_intent: ClaimIntent | None,
    ) -> HookRun | None:
        """Hold the job as failed with the attempt's own ``acted``, ``acted_ids`` and claim intent; return it."""
        ...

    @abstractmethod
    async def _release_run(self, run_id: str, claimed_by: str, now: float) -> bool:
        """Set the job pending and due at ``now``, its attempts, ``acted``, start and claim intent kept."""
        ...

    @abstractmethod
    async def list_hook_runs(
        self,
        status: HookRunsSection | None,
        limit: int,
        after: HookRunsCursor | None,
        *,
        hidden: Collection[tuple[str, str]] = (),
    ) -> HookRunsPage:
        """One page of hook runs after ``after``, ordered as :class:`HookRunsPage` states.

        ``outstanding`` lists the pending and running runs, ``failed`` the failed ones and ``None``
        every run. The runs of a ``hidden`` hook, a ``(topic, name)`` pair, are left out.
        """
        ...

    @abstractmethod
    async def count_hook_runs(self, *, hidden: Collection[tuple[str, str]] = ()) -> HookRunCounts:
        """How many hook runs are outstanding and how many are failed, those of the ``hidden`` hooks left out."""
        ...

    @abstractmethod
    async def get_hook_run(self, run_id: str) -> HookRun | None:
        """The kept job ``run_id``, ``None`` when there is none."""
        ...

    @abstractmethod
    async def retry_hook_run(
        self, run_id: str, now: float, *, claimed_by: str | None = None, lease_until: float | None = None
    ) -> RetryResult:
        """Re-queue a failed job as a fresh run: pending (or claimed by ``claimed_by``), ``attempts`` 0.

        The claim intent is cleared. A job whose hook started a tool keeps ``acted`` and its start
        spec; any other has ``acted`` and ``acted_ids`` reset. A job whose hook committed a resume
        or a take is ``refused`` and left as it is.
        """
        ...

    @abstractmethod
    async def discard_hook_run(self, run_id: str) -> Literal["ok", "missing", "not_failed"]:
        """Delete a failed job."""
        ...

    async def assert_topic_fires_a_hook(self, topic: str, *, door: str) -> None:
        """Assert a hook on ``topic`` may fire through ``door`` now: its fire's bind and use check, run once.

        The hooks are bound in name order, stopping at the first that binds; a topic with no
        hooks passes. An ingress asks this before it keeps the runs: a topic that fires a hook
        keeps a run for every hook on it, and a refusing hook's run is refused by its own
        attempt, which binds and checks again. Raises :class:`TopicFiresNoHookError` when every
        hook refuses (a key that does not bind, a disabled hook).
        """
        hooks = await self.list_hooks_by_topic(topic)
        refusals: dict[str, IdentityBindError | RecordDisabledError] = {}
        for name in sorted(hooks):
            try:
                async with hook_fire_scope(hooks[name], door):
                    return
            except (IdentityBindError, RecordDisabledError) as refusal:
                refusals[name] = refusal
        if refusals:
            raise TopicFiresNoHookError(refusals)

    async def on_event(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        tool_kwargs_override: dict[str, Any] | None = None,
        dispatch_key: DispatchKey | None = None,
        replay_claim: ReplayClaim | None = None,
        monitoring_disabled: bool = False,
        door: str = HOOK_DOOR.name,
    ) -> AcceptResult:
        """Keep one run per hook on ``topic``, then return; the runs happen asynchronously.

        ``tool_kwargs_override`` is merged into every fired hook's tool input ABOVE the rendered
        ``expr`` input but BELOW the hook's static ``tool_kwargs``, so it supplies only the keys
        the hook's author left unpinned. ``dispatch_key`` is the trigger link's key, bound around
        every attempt. ``replay_claim`` is a webhook delivery id, claimed in the same atomic step
        as the runs are kept: a delivery already claimed keeps nothing and returns
        ``already_seen``. ``monitoring_disabled`` makes the accept and every attempt of its runs
        record nothing in monitoring. ``door`` is the door the event entered through, deposited by
        every attempt of its runs: ``hook`` unless a minted trigger link fired it.

        On the serving loop the runs are kept already claimed by this process and their first
        attempts are spawned at once. Off the serving loop, or once the shutdown stop has begun,
        they are kept unclaimed and due now, for any process's sweep.
        """
        from tai42_skeleton.hooks.runs import runtime
        from tai42_skeleton.hooks.runs.metrics import hook_run_metrics

        scope: AbstractContextManager[Any] = get_monitoring().writer.disable() if monitoring_disabled else nullcontext()
        with scope:
            writer = get_monitoring().writer
            with (
                writer.start_span(name="hook_on_event", kind=SpanKind.CHAIN),
                writer.trace_attributes(tags=[f"hook:{topic}"], metadata={"topic": topic}, name=f"event: {topic}"),
            ):
                hooks_map = await self.list_hooks_by_topic(topic)
                now = runtime.now()
                spawn = runtime.spawns_attempts_now()
                claimed_by = runtime.claimed_by() if spawn else None
                lease_until = now + self.settings.run_lease_seconds if spawn else None
                jobs = [
                    HookRun(
                        id=secrets.token_urlsafe(16),
                        topic=topic,
                        hook=name,
                        payload=payload,
                        status="running" if spawn else "pending",
                        attempts=1 if spawn else 0,
                        next_attempt_at=now,
                        created_at=now,
                        door=door,
                        tool_kwargs_override=tool_kwargs_override,
                        dispatch_key=dispatch_key,
                        monitoring_disabled=monitoring_disabled,
                        claimed_by=claimed_by,
                        lease_until=lease_until,
                    )
                    for name in hooks_map
                ]
                if not await self._accept_runs(topic, jobs, replay_claim, claimed_by, lease_until):
                    return AcceptResult(status="already_seen", run_ids=())
                if jobs:
                    hook_run_metrics().accepted.inc(len(jobs))
                if spawn:
                    for job in jobs:
                        runtime.spawn_attempt(job)
                return AcceptResult(status="accepted", run_ids=tuple(job.id for job in jobs))


def _hook_tool_input(
    hook: HookParams, outcome: DoorContractOutcome, tool_kwargs_override: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The fired tool's input, or ``None`` when the contract starts nothing.

    ``None`` means a declared ``start_expr`` yielded null — nothing is started (the run's parked
    interactions may still be cancelled or resumed). Otherwise the fired tool's kwargs are the merge
    (strongest last) of the contract's start input (its own default empty object when the hook
    declares no ``start_expr``), the per-link override, and the hook author's static ``tool_kwargs``
    — the author's pinned keys stay unoverridable, the hook's only lock against a link minted by
    someone with no relation to the topic.
    """
    if outcome.start is None:
        return None
    # A declared ``start_expr`` yielded an object (a ``dict``) → its own kwargs; no ``start_expr``
    # (``DOOR_START_DEFAULT``) → the empty default the static ``tool_kwargs`` fill in.
    event_input = outcome.start if isinstance(outcome.start, dict) else {}
    return {**event_input, **(tool_kwargs_override or {}), **(hook.tool_kwargs or {})}


def recorded_start(
    tool: str,
    tool_input: dict[str, Any],
    run_recorded: Callable[..., Awaitable[None]],
    idempotency_key: str,
) -> Callable[[Mapping[str, Any]], Awaitable[None]]:
    """The ``visit`` start callable of a hook run: run ``tool`` recorded, keyed by the run's idempotency key.

    The ``extras`` ``visit`` hands the callable reach the started run through ``run_recorded``,
    which threads them to the target's dispatch. The idempotency key is merged last, so a door's
    ``extras_expr`` cannot overwrite it. The run is recorded with no crash-resume of its own: the
    hook run is what replays the start of a tool that declares crash-resume.
    """

    async def _start(extras: Mapping[str, Any]) -> None:
        await run_recorded(
            tool,
            tool_input,
            extras={**extras, TOOL_EXTRA_IDEMPOTENCY_KEY: idempotency_key},
            crash_resume_eligible=False,
        )

    return _start


async def _hook_state_context(hook: HookParams, payload: dict[str, Any], door: str) -> StateContext:
    """The ambient state context a fire deposits under ``door``, with no subject when the hook declares none.

    Built under the fire's bind: ``actor`` is the acting principal the bind set. The subject's
    ``key_expr`` runs over the event payload and MUST yield a non-empty string — an
    empty/blank/non-string key fails the fire loudly, never a silent skip — so a state write during
    the fire is keyed and attributed (``turn_id`` is None, a hook fire is not a conversation turn).
    """
    actor = acting_principal()
    subject: HookSubject | None = hook.subject
    if subject is None:
        return StateContext(door=door, candidates=None, thread=None, actor=actor, turn_id=None)
    # Render the templated key_expr to its jq program IMMEDIATELY before evaluating it; a
    # by-id text whose stored resource cannot be fetched raises out of the manager and the
    # fire fails loudly like any hook error.
    key_expr = await tai42_app.storage.resource_manager.render_templated_text(subject.key_expr)
    async with bound_view(hook.owner):
        key = await run_jq_first(key_expr, payload)
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"hook {hook.name!r} subject key_expr must yield a non-empty string, got {key!r}")
    return StateContext(
        door=door,
        candidates=SubjectCandidates(
            target_kind=subject.target_kind, target_name=subject.target_name, by_kind={subject.kind: key}
        ),
        thread=None,
        actor=actor,
        turn_id=None,
    )
