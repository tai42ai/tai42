"""A command server's calls of the platform's tools: whose run each is, what it answers, and that it ends with its call.

The server is a process that speaks the protocol; the platform's dispatch, its gate and its identity bind are real.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.tools.base import ToolResult
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent
from tai42_contract.access_control import DISABLED_CLAIM, KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM, acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.errors import ClientDisconnectedError
from tai42_contract.interactions import (
    AskAnswer,
    InteractionResponse,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.monitoring import TokenUsage
from tai42_contract.retry import RetryLevel
from tai42_contract.secrets import SecretText, SecretValue
from tai42_contract.states import StateContext
from tai42_contract.tools import get_run_delivery_id, report_dispatch_usage
from tai42_kit.interactions import park_drivers
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, park_until_first_done

from tai42_skeleton.access_control import role_grants
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app import instance
from tai42_skeleton.app.instance import app as platform_app
from tai42_skeleton.authz.execution import bind_execution_identity, execution_identity_scope
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
from tai42_skeleton.connectors.command_server.doors import call_command_server
from tai42_skeleton.connectors.command_server.platform_calls import CODE_DOOR
from tai42_skeleton.interactions.ask import waited_under
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.attribution import get_run_attribution

from ..._fakes.access_control_gate import set_access_control
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.resolved_connection import resolved_connection
from ..._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..._fakes.worker_task_door import serve_task_branches
from ..._interactions_store import await_add_event, configure_interactions_store
from ...access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores
from ...interactions._continuation_support import make_wired
from ._servers import command_server, connection_asking, owner_asking
from .conftest import CommandSandbox

pytestmark = pytest.mark.usefixtures(
    "preset_use_admitted", "preset_manager_restored", "unbound_with_registries_restored", "deployment"
)

_KEY = "k-carol"
_MINT = "fp-k-carol"
_PROBE_SCOPE = "probe"
_READ = "exec_probe_read"
_NOT_IN_FLIGHT = "is not in flight"


def _paused(name: str) -> str:
    return f"{name} paused: a code tool's call is not resumed"


def _bound(cause: str) -> str:
    return f"the code door's identity cannot be bound: {cause}"


def _asked(name: str, arguments: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    """One request of the server: a call of the platform's tool ``name``."""
    return {"name": name, "arguments": arguments or {}, **fields}


@dataclass
class _Platform:
    """The platform serving the tools below, its runs index and its principals; ``alice`` calls, ``carol`` owns."""

    pg: FakeAccessControlPg
    runs: RecordingRunIndexStore
    app: Any = platform_app
    hanging: asyncio.Event = field(default_factory=asyncio.Event)
    ended: list[str] = field(default_factory=list)

    async def answer(self, *requests: dict[str, Any], **fields: Any) -> dict[str, Any]:
        """What the server's tool answers alice's call with, its own requests sent while it runs."""
        async with bind_execution_identity("k-alice", bound_fingerprint="fp-k-alice", door="api:tools", owner=None):
            with state_context(StateContext(door="api:tools", candidates=None, thread="alice's thread")):
                return await self.app.tools.run_tool("carry", {"requests": list(requests), "fields": fields})

    async def answers(self, *requests: dict[str, Any], **fields: Any) -> list[Any]:
        """What each of the server's requests was answered with: a tool's value, or the text of its error."""
        told = (await self.answer(*requests, **fields))["answers"]
        return [None if one is None else one["error"]["message"] if "error" in one else one["result"] for one in told]

    def started(self, tool: str) -> dict[str, Any]:
        """The one row ``tool`` started."""
        [start] = [start for start in self.runs.starts if start["tool_name"] == tool]
        return start

    def ended_row(self, tool: str) -> dict[str, Any]:
        """The end of ``tool``'s one row."""
        run_id = self.started(tool)["run_id"]
        [terminal] = [terminal for terminal in self.runs.terminals if terminal["run_id"] == run_id]
        return terminal

    @property
    def calls(self) -> list[dict[str, Any]]:
        """The nested calls of alice's row."""
        return self.ended_row("carry")["calls"]


def _asking(*, call_timeout_seconds: float = 300.0, **fields: Any) -> Any:
    given: dict[str, Any] = {"runs_as": _KEY, "runs_as_fingerprint": _MINT, **fields}
    server = command_server(script="_calling_server.py", call_timeout_seconds=call_timeout_seconds)
    return owner_asking(server, **given)


def _told(result: CallToolResult) -> dict[str, Any]:
    [content] = result.content
    assert isinstance(content, TextContent)
    return json.loads(content.text)


def _serve_the_tools(served: _Platform) -> None:
    app = served.app
    tool: Callable[..., Any] = app.tools.tool

    @tool(force=True)
    async def carry(requests: list[dict[str, Any]], fields: dict[str, Any]) -> dict[str, Any]:
        """Call the server, which sends ``requests``."""
        fail = fields.pop("fail", False)
        return _told(await call_command_server(_asking(**fields), "relay", {"requests": requests, "fail": fail}))

    @tool(force=True)
    async def echo(payload: Any = None) -> Any:
        """Answer the payload."""
        return payload

    @tool(force=True)
    async def whoami() -> dict[str, Any]:
        """Say what the run runs as and under."""
        context = current_state_context()
        assert context is not None
        attribution = get_run_attribution()
        return {
            "principal": acting_principal(),
            "door": context.door,
            "thread": context.thread,
            "delivery": get_run_delivery_id() is not None,
            "turn": None if attribution is None else attribution.model_dump(mode="json").get("session_id"),
        }

    @tool(force=True)
    async def broken() -> str:
        """Fail."""
        raise RuntimeError("it broke")

    @tool(force=True)
    async def refusing() -> ToolResult:
        """Answer a failed call's result."""
        return ToolResult(content=[TextContent(type="text", text="no such page")], is_error=True)

    @tool(force=True)
    async def secret() -> dict[str, Any]:
        """Answer a secret."""
        return {"token": SecretValue("s3cr3t")}

    @tool(force=True)
    async def seal(name: str, value: SecretText) -> str:
        """Answer the length of the value held secret."""
        return f"{name}: {len(value)}"

    @tool(force=True)
    async def costed(over: bool = False) -> str:
        """Report a model call's usage, after a server's call of ``costed`` where ``over``."""
        if over:
            await call_command_server(_asking(), "relay", {"requests": [_asked("costed")]})
        report_dispatch_usage(TokenUsage(input_tokens=10, cost_usd=0.25))
        note_connection_used(resolved_connection("conn-1", "acme"))
        return "costed"

    @tool(force=True)
    async def hang() -> str:
        """Wait until cancelled, taking a moment to end."""
        served.hanging.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            served.ended.append("hang")
            raise
        return "never"

    @tool(force=True)
    async def when_hanging() -> str:
        """Answer once ``hang`` runs."""
        await park_until(served.hanging)
        return "hanging"

    @tool(force=True)
    async def ask_and_wait() -> Any:
        """Ask a question and wait for its answer."""
        answered = await tai42_app.interactions.ask("go on?", timeout=WAIT_TIMEOUT_S)
        assert isinstance(answered, AskAnswer)
        return answered.answer

    @tool(force=True, meta={"tai42/pauses": True})
    async def ask_and_pause() -> Any:
        """Park the run on a question."""
        token = set_resume_continuation_tool("echo")
        try:
            expiry = datetime.now(UTC) + timedelta(hours=1)
            return await tai42_app.interactions.ask("go on?", mode="async", expiry_at=expiry)
        finally:
            reset_resume_continuation_tool(token)


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, provider: CommandSandbox) -> AsyncIterator[_Platform]:
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    pg.add_route("/api/exec-probe/read", _PROBE_SCOPE)
    for person in ("alice", "carol"):
        pg.add_principal(person, display_name=person.capitalize())
        pg.add_policy(person, scopes=["*"])
        claims = {OWNER_USER_ID_CLAIM: person, KEY_FINGERPRINT_CLAIM: f"fp-k-{person}"}
        pg.add_policy(f"k-{person}", scopes=["misc", _PROBE_SCOPE], policy_data=claims)
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    reset_route_index()
    role_grants.reset_role_grants_cache()
    served = _Platform(pg, install_run_index_store(monkeypatch, RecordingRunIndexStore()))
    manifest = {
        "api_tools": {"enabled": True},
        "routers_modules": ["tests.authz._fixtures.execution_probe"],
        "default_routers": "none",
    }
    monkeypatch.setattr(instance, "_app", platform_app)
    async with platform_app.app_context(Manifest.model_validate(manifest)):
        monkeypatch.setattr(platform_app._sandbox_holder, "_sandbox", provider)
        _serve_the_tools(served)
        yield served


@pytest.fixture
def questions(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    """The interactions store the platform's questions stand in."""
    configure_interactions_store(monkeypatch)
    interactions_settings.cache_clear()
    monkeypatch.setattr(park_drivers, "_park_drivers", [])
    monkeypatch.setattr(waited_under, "client_ctx", fake_client_ctx)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


async def test_a_call_is_answered_while_the_call_that_carries_it_runs(platform: _Platform) -> None:
    given = {"a": None, "b": [None, {"c": 1}]}
    assert await platform.answers(
        _asked("echo", {"payload": given}), _asked("echo"), _asked("echo", {"payload": "again"}), _asked("secret")
    ) == [{"value": given}, {"value": None}, {"value": "again"}, {"value": {"token": "s3cr3t"}}]


async def test_a_call_into_the_same_server_is_answered_over_the_same_stream(
    platform: _Platform, provider: CommandSandbox
) -> None:
    inner = {"requests": [_asked("echo", {"payload": "deep"})], "fields": {}}
    [answer] = await platform.answers(_asked("carry", inner))
    assert answer["value"]["answers"] == [{"result": {"value": "deep"}}]
    [workspace] = provider.created_keys
    assert len(provider.runtime_of(workspace).processes) == 1


async def test_the_standard_requests_are_still_answered(platform: _Platform) -> None:
    assert await platform.answers(
        {"method": "ping", "params": {}}, {"method": "roots/list", "params": {}}, {"method": "acme/none", "params": {}}
    ) == [{}, "List roots not supported", "Invalid request parameters"]


async def test_a_call_runs_as_the_owner_s_key_under_the_door_code_with_nothing_of_its_carrier_s(
    platform: _Platform,
) -> None:
    [answer] = await platform.answers(_asked("whoami"))
    assert answer["value"] == {
        "principal": "carol",
        "door": "code",
        "thread": None,
        "delivery": True,
        "turn": None,
    }
    own = platform.started("whoami")
    assert (own["door"], own["principal"], own["key"]) == (CODE_DOOR.name, "carol", _KEY)
    assert own["run_id"] != platform.started("carry")["run_id"]


@pytest.mark.parametrize("reaching", ["carol", "alice"])
async def test_a_call_has_the_key_s_reach_and_not_the_caller_s(platform: _Platform, reaching: str) -> None:
    for policy in platform.pg.policies:
        if policy["user_id"] == f"k-{'alice' if reaching == 'carol' else 'carol'}":
            policy["scopes"] = ["misc"]
    answer = (await platform.answer(_asked(_READ, {"mark": "m"})))["answers"][0]
    assert ("result" in answer) is (reaching == "carol")


@pytest.mark.parametrize(
    ("name", "text"),
    [("no_such_tool", "unknown tool: no_such_tool"), ("broken", "it broke"), ("refusing", "no such page")],
)
async def test_a_refused_and_a_failed_call_are_answered_with_the_platform_s_text(
    platform: _Platform, name: str, text: str
) -> None:
    assert await platform.answers(_asked(name)) == [text]
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == (name, False, text)


async def test_a_call_that_names_no_call_in_flight_is_refused_and_recorded_nowhere(platform: _Platform) -> None:
    first = (await platform.answer())["call"]
    platform.runs.starts.clear()
    platform.runs.terminals.clear()
    assert await platform.answers(_asked("echo", call=first), _asked("echo", call="other")) == [
        f"call {first} {_NOT_IN_FLIGHT}",
        f"call other {_NOT_IN_FLIGHT}",
    ]
    assert platform.calls == []


async def test_a_server_in_a_connection_s_session_is_carried_no_call_to_name(platform: _Platform) -> None:
    asking = connection_asking(command_server(script="_calling_server.py"))
    told = _told(await call_command_server(asking, "relay", {"requests": [_asked("echo")]}))
    assert told["answers"][0]["error"]["message"] == f"call no-call {_NOT_IN_FLIGHT}"
    assert platform.runs.starts == []


async def test_a_call_of_a_server_whose_record_names_no_key_is_refused_with_the_bind_s_text(
    platform: _Platform,
) -> None:
    text = _bound("it names no key")
    assert await platform.answers(_asked("echo"), runs_as=None, runs_as_fingerprint=None) == [text]
    [entry] = platform.calls
    assert (entry["name"], entry["error"], entry["principal"]) == ("echo", text, "Carol")


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("revoked", "runs_as names a key the owner does not hold"),
        ("disabled", "its key is disabled"),
        ("re-minted", "its key no longer matches the bound identity"),
    ],
)
async def test_a_key_that_no_longer_stands_stops_the_next_call(platform: _Platform, change: str, cause: str) -> None:
    [policy] = [policy for policy in platform.pg.policies if policy["user_id"] == _KEY]
    if change == "revoked":
        platform.pg.policies.remove(policy)
    elif change == "disabled":
        policy["policy_data"][DISABLED_CLAIM] = True
    else:
        policy["policy_data"][KEY_FINGERPRINT_CLAIM] = "fp-new"
    assert await platform.answers(_asked("echo")) == [_bound(cause)]


async def test_with_access_control_off_a_call_runs_as_the_deployment(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_access_control(monkeypatch, enable=False)
    set_ownership_gate(monkeypatch, enable=False)
    [answer] = await platform.answers(_asked("whoami"), runs_as=None, runs_as_fingerprint=None)
    assert answer["value"]["principal"] == "deployment"


async def test_a_call_is_an_entry_of_the_carrying_row_naming_the_owner_where_the_caller_is_another(
    platform: _Platform,
) -> None:
    await platform.answers(_asked("echo", {"payload": 1}), _asked("secret"))
    assert [(entry["name"], entry["ok"], entry["result"], entry["principal"]) for entry in platform.calls] == [
        ("echo", True, 1, "Carol"),
        ("secret", True, {"token": "[secret]"}, "Carol"),
    ]
    assert platform.ended_row("echo")["calls"] == []


async def test_an_entry_s_digest_is_of_the_arguments_as_recorded_and_the_tool_gets_them_as_given(
    platform: _Platform,
) -> None:
    assert await platform.answers(_asked("seal", {"name": "a", "value": "s3cr3t"})) == [{"value": "a: 6"}]
    [entry] = platform.calls
    recorded = json.dumps({"name": "a", "value": "[secret]"}, sort_keys=True)
    assert entry["arguments_digest"] == hashlib.sha256(recorded.encode()).hexdigest()


async def test_the_entry_of_the_owner_s_own_call_names_nobody(platform: _Platform) -> None:
    async with bind_execution_identity(_KEY, bound_fingerprint=_MINT, door="api:tools", owner=None):
        with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
            await platform.app.tools.run_tool("carry", {"requests": [_asked("echo")], "fields": {}})
    [entry] = platform.calls
    assert "principal" not in entry


async def test_an_entry_s_cost_holds_the_calls_inside_it_and_stands_on_no_carrying_row(platform: _Platform) -> None:
    await platform.answers(_asked("costed", {"over": True}))
    [outer] = platform.calls
    assert (outer["cost_usd"], outer["connection"]["connection_id"]) == (0.5, "conn-1")
    assert platform.ended_row("carry")["usage"].cost_usd is None
    costed = [start["run_id"] for start in platform.runs.starts if start["tool_name"] == "costed"]
    rows = [terminal for terminal in platform.runs.terminals if terminal["run_id"] in costed]
    assert [row["usage"].cost_usd for row in rows] == [0.25, 0.25]
    [[inner]] = [row["calls"] for row in rows if row["calls"]]
    assert (inner["name"], inner["cost_usd"]) == ("costed", 0.25)


async def _reached(event: asyncio.Event, carrying: asyncio.Task[Any]) -> None:
    """Wait for ``event``; a carrying call that ended before it is raised, or fails the test."""
    reaching = asyncio.create_task(park_until(event))
    await park_until_first_done([reaching, carrying])
    if not event.is_set():
        reaching.cancel()
        raise AssertionError(f"the call ended before its server's call ran: {await carrying}")
    await reaching


_LEFT_RUNNING = (_asked("hang", wait=False), _asked("when_hanging"))


def _the_left_call_ended(platform: _Platform) -> None:
    """``hang`` was cancelled, waited for and recorded before the call that carried it ended."""
    assert platform.ended == ["hang"]
    entries = {entry["name"]: entry for entry in platform.calls}
    assert not entries["hang"]["ok"]
    assert entries["hang"]["error"].endswith(_NOT_IN_FLIGHT)
    assert platform.ended_row("hang")["outcome"] == "aborted"


async def test_a_call_left_running_ends_with_the_carrying_call_s_answer(platform: _Platform) -> None:
    assert (await platform.answers(*_LEFT_RUNNING))[1] == {"value": "hanging"}
    _the_left_call_ended(platform)


async def test_a_call_left_running_ends_with_the_carrying_call_s_failure(platform: _Platform) -> None:
    with pytest.raises(McpError, match="the tool failed"):
        await platform.answer(*_LEFT_RUNNING, fail=True)
    _the_left_call_ended(platform)


async def test_a_call_left_running_ends_with_the_carrying_call_s_deadline(platform: _Platform) -> None:
    await platform.answer()
    platform.runs.starts.clear()
    platform.runs.terminals.clear()
    with pytest.raises(McpError, match="Timed out"):
        await platform.answer(_asked("hang"), call_timeout_seconds=0.5)
    _the_left_call_ended(platform)


async def test_a_call_left_running_ends_with_the_carrying_call_s_cancellation(platform: _Platform) -> None:
    carrying = asyncio.create_task(platform.answer(_asked("hang")))
    await _reached(platform.hanging, carrying)
    carrying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await carrying
    _the_left_call_ended(platform)


async def test_a_call_left_running_ends_with_the_server_s_process(
    platform: _Platform, provider: CommandSandbox
) -> None:
    carrying = asyncio.create_task(platform.answer(_asked("hang")))
    await _reached(platform.hanging, carrying)
    await provider.sleep_session((await provider.list_sessions())[0].id)
    with pytest.raises(ClientDisconnectedError, match="Connection closed"):
        await carrying
    _the_left_call_ended(platform)
    platform.runs.starts.clear()
    platform.runs.terminals.clear()
    assert await platform.answers(_asked("echo", {"payload": 1})) == [{"value": 1}]


async def test_a_call_that_asks_waits_for_its_answer(platform: _Platform, questions: SimpleNamespace) -> None:
    carrying = asyncio.create_task(platform.answers(_asked("ask_and_wait")))
    interaction_id, group_id = await await_add_event(questions.fake, questions.store)
    response = InteractionResponse(
        interaction_id=interaction_id, answer="yes", answered_at=datetime.now(UTC), answered_by="carol"
    )
    await questions.store.record_answer(questions.fake, response, group_id, reply_ttl=60)
    assert await carrying == [{"value": "yes"}]


async def _answer_each(questions: SimpleNamespace, asked: list[str]) -> None:
    """Answer each question as it is put, noting it in ``asked``, until cancelled."""
    while True:
        for _entry, fields in await questions.fake.xrange(questions.store.events_key):
            interaction_id = fields["interaction_id"]
            if fields["type"] == "interaction.add" and interaction_id not in asked:
                asked.append(interaction_id)
                response = InteractionResponse(
                    interaction_id=interaction_id, answer="yes", answered_at=datetime.now(UTC), answered_by="carol"
                )
                await questions.store.record_answer(questions.fake, response, fields["group_id"], reply_ttl=60)
        await asyncio.sleep(0.001)


@pytest.mark.parametrize(("calls", "put", "attempts"), [("ask_and_wait", 1, 1), ("echo", 0, 2)])
async def test_a_server_s_tool_that_fails_after_its_call_waited_for_a_person_is_made_once(
    platform: _Platform, questions: SimpleNamespace, calls: str, put: int, attempts: int
) -> None:
    asked: list[str] = []
    answering = asyncio.create_task(_answer_each(questions, asked))
    async with bind_execution_identity("k-alice", bound_fingerprint="fp-k-alice", door="api:tools", owner=None):
        with (
            state_context(StateContext(door="api:tools", candidates=None, thread=None)),
            pytest.raises(McpError, match="the tool failed"),
        ):
            await platform.app.tools.run_tool(
                "carry", {"requests": [_asked(calls)], "fields": {"fail": True}}, retry=RetryLevel.RETURNED_FAILURE
            )
    answering.cancel()
    assert len(asked) == put
    assert [one["attempt"] for one in platform.ended_row("carry")["attempts"]] == list(range(1, attempts + 1))


@pytest.mark.parametrize(("calls", "put", "queued"), [("ask_and_wait", 1, 1), ("echo", 0, 2)])
async def test_a_server_s_tool_whose_job_s_call_waited_for_a_person_is_queued_once(
    platform: _Platform,
    questions: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    calls: str,
    put: int,
    queued: int,
) -> None:
    asked: list[str] = []
    answering = asyncio.create_task(_answer_each(questions, asked))
    door = serve_task_branches(monkeypatch, INTERNAL_PRINCIPAL)
    await platform.app.preset_manager.register("queued", "carry", {}, [["sync_task"]], "The queued tool.")
    with (
        execution_identity_scope(INTERNAL_PRINCIPAL),
        state_context(StateContext(door="api:tools", candidates=None, thread=None)),
        pytest.raises(McpError, match="the tool failed"),
    ):
        await platform.app.tools.run_tool(
            "queued_sync_task",
            {"requests": [_asked(calls)], "fields": {"fail": True}},
            retry=RetryLevel.RETURNED_FAILURE,
        )
    answering.cancel()
    assert (len(asked), len(door.jobs)) == (put, queued)


async def test_a_call_that_pauses_is_refused_and_its_run_taken_down_with_its_question(
    platform: _Platform, questions: SimpleNamespace
) -> None:
    text = _paused("ask_and_pause")
    assert await platform.answers(_asked("ask_and_pause"), _asked("echo", {"payload": "on"})) == [text, {"value": "on"}]
    interaction_id, _group = await await_add_event(questions.fake, questions.store)
    assert await questions.store.withdrawn_mark(questions.fake, interaction_id) == text
    assert await questions.store.get_state(questions.fake, interaction_id) is None
    assert platform.calls[0]["error"] == text


async def test_a_call_cancelled_as_it_pauses_leaves_no_question_open(
    platform: _Platform, questions: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    classifying = asyncio.Event()

    async def held(_returned: Any) -> Any:
        classifying.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(type(platform.app.interactions), "normalise_started", staticmethod(held))
    carrying = asyncio.create_task(platform.answer(_asked("ask_and_pause")))
    await _reached(classifying, carrying)
    carrying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await carrying
    interaction_id, _group = await await_add_event(questions.fake, questions.store)
    assert await questions.store.get_state(questions.fake, interaction_id) is None
