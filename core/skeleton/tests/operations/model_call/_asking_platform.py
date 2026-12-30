"""The platform's own app with its builtin ``ask`` over one in-process interactions store, and the model call's rig
stores: a model call run through the one tool path asks, pauses, is answered or resumed and goes on as it does live.

The identity of the paused run is bound on a resume without authenticating its key.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from tai42_contract.interactions import ChainedResume, ResumeItem, VisitOutcome
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import get_run_delivery_id, tool_call_frame
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.interactions.park_index import ParkIndex, ResolutionRecord
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import bind_execution_identity, execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import authorization, continuation_frame, follow_up_claim, parked_runs, reaper
from tai42_skeleton.interactions import caller_questions as caller_questions_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations import interactions as interaction_ops
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ..._interactions_store import configure_interactions_store
from ...interactions._continuation_support import await_continuation_tasks, make_wired
from ...interactions._owed_record_time import age_owed_record
from ._rig import DURABLE, RigStores, bind_rig_stores, on_the_platform

#: The subject the platform's runs are bound to.
PERSON = "p-1"

_INTERACTIONS_TOOLS = {"title": "interactions", "module": "tai42_skeleton.tools.builtin.interactions"}

#: The builtin tools a caller answers and cancels a parked question with.
ANSWERING_TOOLS = ("resume_parked", "cancel_parked")

#: Who the platform's runs act as: an administrator, whose questions are the deployment's.
ALICE = CallerIdentity(user_id="alice", principal="alice", key_fingerprint="", principal_is_admin=True)


def ask_call(
    call_id: str = "c1", *, to: str = "user", expiry_at: datetime | None = None, **over: Any
) -> dict[str, Any]:
    """A tool call of the builtin ``ask`` that comes back later, an hour out unless ``expiry_at`` is given."""
    deadline = expiry_at or datetime.now(UTC) + timedelta(hours=1)
    arguments = {"question": f"{call_id}?", "mode": "async", "to": to, "expiry_at": deadline.isoformat(), **over}
    return {"id": call_id, "name": "ask", "args": arguments}


def tool_call(name: str, call_id: str = "c1", **arguments: Any) -> dict[str, Any]:
    """A tool call of ``name`` with ``arguments``."""
    return {"id": call_id, "name": name, "args": arguments}


def step(*tool_calls: dict[str, Any]) -> AIMessage:
    """One model step that makes ``tool_calls``."""
    return answer(tool_calls=list(tool_calls))


@contextlib.asynccontextmanager
async def bound_as_alice(_runs_as: str, **_bound: Any) -> AsyncIterator[CallerIdentity]:
    """A route's identity bound as it is: its key's authority is not what the tests prove."""
    with execution_identity_scope(ALICE):
        yield ALICE


@dataclass
class AskingPlatform:
    """The started app, the model call's stores and the interactions store of one test."""

    app: Any
    stores: RigStores
    store: InteractionStore
    redis: Any
    settings: Any

    async def run(self, tool: str = "model_call", **arguments: Any) -> Any:
        """Run ``tool`` as ``alice`` on the person's subject, through the one tool path."""
        with subject_context():
            return await self.app.tools.run_tool(tool, arguments)

    async def saved_call(self, name: str, **fixed: Any) -> None:
        """Register a saved model call of ``name`` baking ``fixed``."""
        await self.app.preset_manager.register(name, "model_call", fixed, [], f"The saved call {name}.")

    async def questions(self) -> list[str]:
        """The ids of the questions stored so far, in the order asked."""
        events = await self.redis.xrange(self.store.events_key)
        return [fields["interaction_id"] for _id, fields in events if fields["type"] == "interaction.add"]

    async def standing(self) -> list[str]:
        """The ids of the questions the store still holds pending, in the order asked."""
        return [iid for iid in await self.questions() if await self.store.question_pending(self.redis, iid)]

    async def answer(self, interaction_id: str, value: Any) -> None:
        """Answer a person's question through the answer door, and let the resume it fires end."""
        with subject_context():
            await interaction_ops.answer_interaction(interaction_id, value)
        await await_continuation_tasks()

    async def cancel(self, interaction_id: str) -> None:
        """Cancel a person's question, taking its run down."""
        with subject_context():
            await interaction_ops.cancel_interaction(interaction_id)

    async def let_resume_lapse(self, interaction_id: str) -> None:
        """Let an answered question's owed resume stand just past the time the platform redelivers it for."""
        await self._age_resume(interaction_id, self.settings.idle_ttl_seconds + 1)

    async def let_resume_reach_its_bound(self, interaction_id: str) -> None:
        """Let an answered question's owed resume stand past its deadline and one horizon more, where it is given up."""
        await self._age_resume(interaction_id, self.settings.idle_ttl_seconds * 2 + 1)

    async def let_give_up_retry(self, interaction_id: str) -> None:
        """Let the time the platform leaves before it tries a failed give-up again pass."""
        await self._age_resume(interaction_id, self.settings.redelivery_delay_seconds * 2 + 1)

    async def redeliver_resume(self, interaction_id: str) -> None:
        """Let the platform redeliver an answered question's owed resume, and let the resume end."""
        await self._age_resume(interaction_id, self.settings.redelivery_delay_seconds * 2 + 1)
        await reaper.redeliver_due_continuations_once()
        await await_continuation_tasks()

    async def redeliver_due(self) -> None:
        """Let the platform make one pass over the answers it owes a run and whose time has come, each to its end."""
        await reaper.redeliver_due_continuations_once()
        await await_continuation_tasks()

    async def _age_resume(self, interaction_id: str, seconds: float) -> None:
        await age_owed_record(
            SimpleNamespace(fake=self.redis),
            self.store.continuation_due_key(interaction_id),
            self.store.continuation_due_index_key,
            interaction_id,
            seconds,
        )

    async def resume(self, interaction_id: str, payload: Any) -> VisitOutcome:
        """Answer a caller's question as a run that resumes it and waits for its outcome."""
        with its_run():
            return await visit_module.visit(
                target_name="model_call",
                cancel=[],
                resume=[ResumeItem(id=interaction_id, payload=payload)],
                start=None,
                extras={},
            )

    def indexes_naming(self, interaction_id: str) -> list[str]:
        """The store's sets and sorted sets that hold ``interaction_id``: the inbox's, its run's, its subject's."""
        indexes = {**self.redis._sets, **self.redis._zsets}
        return sorted(key for key, members in indexes.items() if interaction_id in members)

    async def waiting_outcomes(self) -> list[tuple[str, Any]]:
        """The ends that wait on the person's subject, each as its status and its result, a failed one's error."""
        with subject_context():
            entries = await parked_runs.list_parked()
        return [
            (entry.status, entry.error if entry.status == "failed" else entry.result)
            for entry in entries
            if entry.status in ("finished", "failed")
        ]

    async def live_steps(self, thread: str) -> list[str]:
        """The paused steps the pause index holds of ``alice``'s thread ``thread``."""
        return await pause_index().live_steps(thread_key(DURABLE, stored_thread_name("alice", thread)))

    async def ends(self, thread: str) -> list[ResolutionRecord]:
        """What each resolved step of ``alice``'s thread ``thread`` recorded."""
        key = thread_key(DURABLE, stored_thread_name("alice", thread))
        records = [await pause_index().read_resolution(key, step) for step in await pause_index().run_resolutions(key)]
        return [record for record in records if record is not None]

    async def waiting_on(self, question: str) -> tuple[ChainedResume, ...]:
        """The routings of the runs waiting for the end of the step that asked ``question``, in the order they came."""
        entry = await pause_index().read_entry(question)
        assert entry is not None
        barrier = await pause_index().read_barrier(*ParkIndex.entry_coordinates(entry))
        assert barrier is not None
        return tuple(waiter.routing for waiter in barrier.waiters)

    def tool_lines(self, thread: str) -> list[str]:
        """What stands in the tool calls' places of ``alice``'s thread ``thread``, in order."""
        saver = self.stores.savers[DURABLE]
        latest = saver.get_tuple({"configurable": {"thread_id": stored_thread_name("alice", thread)}})
        assert latest is not None
        messages = latest.checkpoint["channel_values"]["messages"]
        return [str(m.content) for m in messages if isinstance(m, ToolMessage)]


@contextlib.contextmanager
def subject_context(**over: Any) -> Iterator[None]:
    """The tools door's context, bound to the person's subject."""
    candidates = SubjectCandidates(target_kind="tool", target_name="model_call", by_kind={"person": PERSON})
    context = StateContext(door="api:tools", candidates=candidates, thread=None, actor="alice")
    with execution_identity_scope(ALICE), state_context(context.model_copy(update=over)):
        yield


@contextlib.contextmanager
def its_run() -> Iterator[None]:
    """A run on the person's subject, started at the door in force; inside a run, that run."""
    with subject_context(), tool_call_frame() if get_run_delivery_id() is None else contextlib.nullcontext():
        yield


def _bind_interactions(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> SimpleNamespace:
    """Serve every reader and writer of the interactions store from ``fake_redis``."""
    configure_interactions_store(monkeypatch)
    ctx = client_ctx_yielding(fake_redis)
    wired = make_wired(monkeypatch, fake_redis, ctx)
    for module in (authorization, caller_questions_module, follow_up_claim, parked_runs, visit_module):
        monkeypatch.setattr(module, "client_ctx", ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)

    @contextlib.asynccontextmanager
    async def _bound(identity: str | None, **binding: Any) -> AsyncIterator[CallerIdentity | None]:
        if identity is None:
            async with bind_execution_identity(None, **binding) as bound:
                yield bound
            return
        assert identity == ALICE.user_id
        with execution_identity_scope(ALICE):
            yield ALICE

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bound)
    return wired


@contextlib.asynccontextmanager
async def asking_platform(
    monkeypatch: pytest.MonkeyPatch,
    fake_redis: Any,
    manifest: dict[str, Any] | None = None,
    *,
    builtins: Sequence[str] = (),
) -> AsyncIterator[AskingPlatform]:
    """Start the app over ``manifest``, the builtin ``ask`` and the ``builtins`` of its module beside its tools, every
    store in process."""
    wired = _bind_interactions(monkeypatch, fake_redis)
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    given = manifest or {}
    interactions_tools = {**_INTERACTIONS_TOOLS, "include": ["ask", *builtins]}
    async with on_the_platform(monkeypatch, {**given, "tools": [interactions_tools, *given.get("tools", [])]}) as app:
        yield AskingPlatform(app=app, stores=stores, store=wired.store, redis=wired.fake, settings=wired.settings)


__all__ = [
    "ALICE",
    "ANSWERING_TOOLS",
    "PERSON",
    "AskingPlatform",
    "ask_call",
    "asking_platform",
    "bound_as_alice",
    "its_run",
    "step",
    "subject_context",
    "tool_call",
]
