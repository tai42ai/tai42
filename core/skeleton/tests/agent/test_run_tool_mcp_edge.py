"""The MCP tool-call edge: secret reveal, run-row/trace recording, and the
offloaded-sync-tool case."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import TextContent
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.park_marker import read_suspended_interaction_marker

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.manifest import Manifest

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .conftest import _budget_flag, _LogCapture, _ManualClock, _plain_tools_manifest

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")

# The longest a test waits on a worker-thread signal before failing.
_THREAD_SIGNAL_TIMEOUT = 30.0

# -- the MCP tool-call edge secret reveal -------------------------------------


def test_mcp_edge_reveals_wrapped_secret_to_the_client():
    # The MCP ``tools/call`` edge is a live-caller door: a wrapped secret in the tool's
    # return is revealed before FastMCP serializes the result, so an in-memory MCP client
    # receives the real value in both structured and text content — never the placeholder.
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def vault() -> dict:
                """Return a dict carrying a wrapped secret."""
                return {"token": SecretValue("tok-4242-xyzzy")}

            async with Client(app._fast_mcp) as client:
                result = await client.call_tool("vault", {})

            assert result.structured_content == {"token": "tok-4242-xyzzy"}
            texts = [block.text for block in result.content if isinstance(block, TextContent)]
            assert any("tok-4242-xyzzy" in text for text in texts)

    asyncio.run(run())


def test_mcp_edge_reveals_wrapped_secret_of_a_preset_to_the_client():
    # A PRESET reached over the MCP edge goes FastMCP -> TransformedTool.run directly
    # (the in-process reveal gate is unarmed), so the parent tool's convert_result
    # reveals: the live MCP caller of a preset receives the real value, exactly as a
    # direct tool call does.
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def vault(account: str) -> dict:
                """Return an account's stored token wrapped as a secret."""
                return {"account": account, "token": SecretValue(f"tok-{account}")}

            await app.preset_manager.register("acme_vault", "vault", {"account": "acme"}, [], "Acme vault")
            try:
                async with Client(app._fast_mcp) as client:
                    result = await client.call_tool("acme_vault", {})
            finally:
                await app.preset_manager.remove("acme_vault")

            assert result.structured_content == {"account": "acme", "token": "tok-acme"}

    asyncio.run(run())


def test_mcp_call_of_a_registered_preset_registers_a_run_row_and_trace_root(monkeypatch):
    # An MCP ``tools/call`` of a registered preset registers exactly one run row carrying
    # the opened trace root's id — the same runs-index deep link the in-process door
    # produces — because the edge enters the shared ``dispatch_scope`` rather than
    # dispatching straight to ``Tool.run`` past the run-index chokepoint.
    from tai42_skeleton.monitoring import init_monitoring, reset_monitoring

    from .._fakes.recording_monitoring import RecordingMonitoring

    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def echo(value: str) -> dict:
                """Echo the value back."""
                return {"value": value}

            await app.preset_manager.register("echo_preset", "echo", {"value": "x"}, [], "Echo preset")
            init_monitoring(RecordingMonitoring())
            try:
                async with Client(app._fast_mcp) as client:
                    result = await client.call_tool("echo_preset", {})
            finally:
                reset_monitoring()
                await app.preset_manager.remove("echo_preset")
            assert result.structured_content == {"value": "x"}

    asyncio.run(run())
    assert [s["preset_name"] for s in runs.starts] == ["echo_preset"]
    assert runs.starts[0]["trace_id"] == "trace-root"
    assert [t["outcome"] for t in runs.terminals] == ["success"]


def test_mcp_call_of_a_parking_preset_records_parked_not_success(monkeypatch):
    # A registered preset whose dispatch async-parks (its body returns a
    # ``SuspendedInteraction``) records the ``parked`` terminal — carrying the park's
    # interaction id — when invoked over the MCP ``tools/call`` edge, the same outcome
    # the in-process door records. The edge reads the park off the reserved marker the
    # serialized tool result carries; a park whose sentinel fields were flattened onto
    # the wire would default to ``success``, silently losing the park.

    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    expiry = datetime(2030, 1, 1, tzinfo=UTC)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            # The tool emits the reserved park marker as its structured content whatever its
            # declared output schema, and the edge advertises the marker beside a declared
            # schema; this unannotated tool declares none, so nothing validates the marker.
            @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
            async def parker():
                """Park the caller and return the suspend sentinel."""
                return SuspendedInteraction(interaction_id="park-42", expiry_at=expiry, resume_owner="resume_tool")

            await app.preset_manager.register("parker_preset", "parker", {}, [], "Parker preset")
            try:
                async with Client(app._fast_mcp) as client:
                    result = await client.call_tool("parker_preset", {})
            finally:
                await app.preset_manager.remove("parker_preset")
            # The park rides the wire as the reserved marker, not flattened sentinel fields.
            marker = read_suspended_interaction_marker(result.structured_content)
            assert marker is not None
            assert marker["interaction_id"] == "park-42"

    asyncio.run(run())
    assert [t["outcome"] for t in runs.terminals] == ["parked"]
    assert runs.terminals[0]["interaction_id"] == "park-42"


def test_mcp_call_run_row_is_born_with_the_callers_principal_and_key(monkeypatch):
    # An MCP-edge run row is born carrying the principal and key the bound identity acts as
    # (never NULL), under the ``mcp`` door. The bound key's authorization is not what this proves.
    from tai42_skeleton.tools.binding.resolution import _ResolutionMixin

    async def authorized(*_args: Any) -> None:
        return None

    monkeypatch.setattr(_ResolutionMixin, "_authorize_execution_dispatch", authorized)

    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def echo(value: str) -> dict:
                """Echo the value back."""
                return {"value": value}

            await app.preset_manager.register("echo_preset", "echo", {"value": "x"}, [], "Echo preset")
            caller = CallerIdentity(user_id="key-9", principal="caller-9", key_fingerprint="fp")
            try:
                with execution_identity_scope(caller):
                    async with Client(app._fast_mcp) as client:
                        await client.call_tool("echo_preset", {})
            finally:
                await app.preset_manager.remove("echo_preset")

    asyncio.run(run())
    assert [(s["door"], s["principal"], s["key"]) for s in runs.starts] == [("mcp", "caller-9", "key-9")]


def test_mcp_edge_secret_preset_schema_violation_redacts_the_secret_from_logs_and_client():
    # A PRESET over a secret-returning tool, reached over the live MCP edge with an
    # output_schema the REAL token VIOLATES (``minLength: 6`` vs the 5-char ``tok-x``,
    # which the 8-char ``[secret]`` placeholder would falsely satisfy): the reveal gate
    # is UNARMED, so convert_result reveals the secret into structured_content and the
    # output-schema guard validates the revealed value. The violation raises loudly, but
    # the plaintext token must ride NEITHER fastmcp's ``logger.exception`` NOR the error
    # returned to the client — the refusal names the json_path and the broken rule only.
    schema = {
        "type": "object",
        "properties": {"account": {"type": "string"}, "token": {"type": "string", "minLength": 6}},
        "required": ["account", "token"],
    }
    capture = _LogCapture()
    server_logger = logging.getLogger("fastmcp.server.server")

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def vault(account: str) -> dict:
                """Return an account's stored token wrapped as a secret."""
                return {"account": account, "token": SecretValue(f"tok-{account}")}

            await app.preset_manager.register(
                "x_vault", "vault", {"account": "x"}, [], "Short vault", output_schema=schema
            )
            server_logger.addHandler(capture)
            try:
                async with Client(app._fast_mcp) as client:
                    with pytest.raises(ToolError) as caught:
                        await client.call_tool("x_vault", {})
            finally:
                server_logger.removeHandler(capture)
                await app.preset_manager.remove("x_vault")

            client_error = str(caught.value)
            # The client-visible error is the value-free refusal, never the real token.
            assert "tok-x" not in client_error
            assert client_error == (
                "preset 'x_vault' output does not match its output_schema: value does not match schema at "
                "$.token: breaks the schema's 'minLength' rule: 6 (the value is not shown)"
            )

            # The failure WAS logged (not swallowed), and the real token appears in NO
            # log record — neither its message nor the attached traceback.
            assert capture.texts, "expected fastmcp to log the failed tool call"
            assert all("tok-x" not in text for text in capture.texts)

    asyncio.run(run())


def test_mcp_edge_non_secret_preset_schema_violation_quotes_the_offending_instance():
    # A NON-secret preset over the same live MCP edge whose plain result violates its
    # output_schema: no secret was revealed on this door, so the secret redaction does
    # NOT widen here — the raised error still quotes the offending instance verbatim.
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}, "units": {"type": "string", "maxLength": 2}},
        "required": ["city", "units"],
    }

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def weather(city: str, units: str = "metric") -> dict:
                """Report the weather for a city."""
                return {"city": city, "units": units}

            await app.preset_manager.register(
                "p_bad", "weather", {"units": "imperial"}, [], "bad", output_schema=schema
            )
            try:
                async with Client(app._fast_mcp) as client:
                    with pytest.raises(ToolError) as caught:
                        await client.call_tool("p_bad", {"city": "x"})
            finally:
                await app.preset_manager.remove("p_bad")

            # The baked ``imperial`` (7 chars) is the offending value; the non-secret
            # door keeps instance-quoting, so it rides the error unchanged.
            assert "imperial" in str(caught.value)

    asyncio.run(run())


def test_offloaded_sync_tool_outruns_cancellation_and_completes_in_background(set_turn_timeout):
    # Python cannot cancel a running thread: when a plain (sync) tool is offloaded via
    # ``asyncio.to_thread`` and the budget expires while its body is running, the awaiting
    # caller is answered with ``TurnTimeoutError``, but the thread runs to completion in the
    # background — the real boundary of the turn budget.
    #
    # The loop clock is frozen before the dispatch arms the budget, so the deadline cannot
    # elapse before the worker thread has entered the body (a call still queued on the
    # executor would be cancelled instead, which is not the case pinned here). The clock is
    # advanced past the deadline only once the body signals it started, and the body is
    # held until after the caller has been answered.
    set_turn_timeout("0.05")

    async def run() -> None:
        async with app.app_context(_plain_tools_manifest("blocking_sync_tool")):
            started = _budget_flag("blocking_sync_started")
            release = _budget_flag("blocking_sync_release")
            finished = _budget_flag("blocking_sync_finished")
            loop = asyncio.get_running_loop()
            clock = _ManualClock(loop.time)
            saved_time = loop.time
            loop.time = clock  # type: ignore[method-assign]
            try:
                clock.freeze()
                task = asyncio.ensure_future(app.tools.run_tool("blocking_sync_tool", {}, offload_sync=True))
                assert await asyncio.to_thread(started.wait, _THREAD_SIGNAL_TIMEOUT), "the offloaded body never started"
                clock.advance(1.0)
                with pytest.raises(TurnTimeoutError, match=r"turn exceeded the 0\.05s turn timeout"):
                    await task
            finally:
                loop.time = saved_time  # type: ignore[method-assign]
            # The caller was answered while the body was still running.
            assert list(_budget_flag("blocking_sync_completions")) == []
            release.set()
            assert await asyncio.to_thread(finished.wait, _THREAD_SIGNAL_TIMEOUT), "the offloaded body never finished"

    asyncio.run(run())
    # The offloaded thread could not be interrupted and recorded its completion after expiry.
    assert list(_budget_flag("blocking_sync_completions")) == ["blocking_sync_tool"]


# -- the MCP tool-call edge: a driver's FAILED terminal ------------------------


def test_mcp_edge_failed_terminal_delivers_the_outcome_whole_and_records_error(monkeypatch):
    # A driver's FAILED terminal RAISES ``RunTerminalFailed`` in the tool body; fastmcp wraps the
    # raise into a ``ToolError`` whose ``__cause__`` is that signal before this edge's ``call_next``
    # returns. The edge delivers the opaque outcome WHOLE as structured data under ``outcome`` — the
    # deep nested marker, well past the 200-char record cap, present and untruncated — with
    # ``is_error`` set, and the runs-index records the run's terminal as ``error`` because the raise
    # unwinds the chokepoint (OUTSIDE which the edge catches it) before it is turned into a result.
    from tai42_contract.interactions import RunTerminalFailed

    from tai42_skeleton.interactions.terminal_failure import FAILED_OUTCOME_DETAIL_LIMIT, failed_outcome_detail

    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    outcome = {
        "status": "error",
        "result": {"on_error": [{"step": "retry", "note": "N" * 300}], "graceful": "DEEP_MARKER_PAST_200"},
    }
    # The marker genuinely sits past the record cap, so a capped repr could not carry it.
    capped = failed_outcome_detail(outcome)
    assert "DEEP_MARKER_PAST_200" not in capped
    assert len(capped) <= len("tool run failed: ") + FAILED_OUTCOME_DETAIL_LIMIT + len("…(truncated)")

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def composed():
                """Raise a failed terminal carrying a whole opaque outcome."""
                raise RunTerminalFailed(outcome)

            await app.preset_manager.register("composed_preset", "composed", {}, [], "Composed preset")
            try:
                async with Client(app._fast_mcp) as client:
                    result = await client.call_tool("composed_preset", {}, raise_on_error=False)
            finally:
                await app.preset_manager.remove("composed_preset")
            assert result.is_error
            assert result.structured_content is not None
            # The whole nested outcome is delivered as data — deep marker present and untruncated.
            assert result.structured_content["error"] == "tool run failed"
            assert result.structured_content["outcome"] == outcome
            assert result.structured_content["outcome"]["result"]["graceful"] == "DEEP_MARKER_PAST_200"

    asyncio.run(run())
    # The chokepoint recorded the terminal as ``error`` (the except sits OUTSIDE the scope).
    assert [t["outcome"] for t in runs.terminals] == ["error"]


def test_mcp_edge_failed_terminal_unencodable_outcome_is_a_named_tool_error():
    # A driver that broke the plain-JSON-mapping contract (a failed outcome holding a lone UTF-16
    # surrogate no JSON encoder can render) is refused LOUDLY through the edge's OWN named path — a
    # ``ToolError`` naming the tool and the offending JSON path — never put into structured content
    # where the wire serialize would throw an unnamed transport error.
    from tai42_contract.interactions import RunTerminalFailed

    outcome = {"status": "error", "detail": f"lone-{chr(0xD83D)}"}

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def composed():
                """Raise a failed terminal whose outcome cannot be JSON-encoded."""
                raise RunTerminalFailed(outcome)

            async with Client(app._fast_mcp) as client:
                with pytest.raises(ToolError) as caught:
                    await client.call_tool("composed", {})
            message = str(caught.value)
            assert "composed" in message
            assert "$.detail" in message
            assert "cannot be JSON-encoded" in message

    asyncio.run(run())


def test_mcp_edge_other_tool_error_re_raises_unchanged():
    # A plain tool failure (not a ``RunTerminalFailed``) still arrives as a ``ToolError``; the edge
    # leaves it untouched — only a terminal failure is turned into a whole-outcome result.
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def boom():
                """Fail with a plain error."""
                raise RuntimeError("kaboom-plain")

            async with Client(app._fast_mcp) as client:
                result = await client.call_tool("boom", {}, raise_on_error=False)
            assert result.is_error
            # The plain failure is NOT reshaped into the whole-outcome envelope.
            assert result.structured_content is None or "outcome" not in (result.structured_content or {})

    asyncio.run(run())


def test_mcp_edge_answers_a_platform_refusal_raised_in_the_tool_body_in_its_own_words():
    # A tool body that asks a platform check and is refused answers the caller the refusal's words,
    # as a refusal of the seam does; any other body failure keeps fastmcp's framing.
    from tai42_contract.errors import OperationError

    class _RefusedError(OperationError):
        status = 409

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def refused():
                """Raise a platform refusal from the tool body."""
                raise _RefusedError("widget w-1 is disabled")

            @app.tools.tool(force=True)
            async def boom():
                """Fail with a plain error."""
                raise RuntimeError("kaboom-plain")

            async with Client(app._fast_mcp) as client:
                with pytest.raises(ToolError) as caught:
                    await client.call_tool("refused", {})
                assert str(caught.value) == "widget w-1 is disabled"
                with pytest.raises(ToolError) as caught:
                    await client.call_tool("boom", {})
                assert str(caught.value) == "Error calling tool 'boom': kaboom-plain"

    asyncio.run(run())


def test_mcp_edge_answers_a_tool_error_the_body_raised_in_its_own_words_whatever_its_cause():
    # A body's own tool error is the tool error of its words, even raised from a platform refusal;
    # a preset over a body that raises the refusal itself answers the refusal's words.
    from tai42_contract.errors import OperationError

    class _RefusedError(OperationError):
        status = 409

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def busy():
                """Raise a tool error of the body's own text from a platform refusal."""
                raise ToolError("board b-1 is busy") from _RefusedError("board b-1 is disabled")

            @app.tools.tool(force=True)
            async def refused(account: str):
                """Raise a platform refusal from the tool body."""
                raise _RefusedError(f"widget {account} is disabled")

            await app.preset_manager.register("acme_refused", "refused", {"account": "w-1"}, [], "Acme refused")
            try:
                async with Client(app._fast_mcp) as client:
                    with pytest.raises(ToolError) as caught:
                        await client.call_tool("busy", {})
                    assert str(caught.value) == "board b-1 is busy"
                    with pytest.raises(ToolError) as caught:
                        await client.call_tool("acme_refused", {})
                    assert str(caught.value) == "widget w-1 is disabled"
            finally:
                await app.preset_manager.remove("acme_refused")

    asyncio.run(run())


def test_an_in_process_dispatch_of_a_preset_raises_its_base_body_s_refusal_typed_as_a_plain_tool_s():
    # Only the MCP door answers a refusal in words; in process a preset's refusal stays the typed error, so a door
    # that answers it by its status (the schedule door's 409) answers a preset's as a plain tool's.
    from tai42_contract.errors import OperationError

    from tai42_skeleton.operations.schedule_creation import dispatch_schedule_creation

    class _RefusedError(OperationError):
        status = 409

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def refused(account: str):
                """Raise a platform refusal from the tool body."""
                raise _RefusedError(f"widget {account} is disabled")

            await app.preset_manager.register("acme_refused", "refused", {"account": "w-1"}, [], "Acme refused")
            try:
                for name, arguments in (("refused", {"account": "w-1"}), ("acme_refused", {})):
                    with pytest.raises(_RefusedError, match=r"^widget w-1 is disabled$"):
                        await app.tools.run_tool(name, arguments)
                    with pytest.raises(_RefusedError, match=r"^widget w-1 is disabled$"):
                        await dispatch_schedule_creation(name, lambda n=name, a=arguments: app.tools.run_tool(n, a))
            finally:
                await app.preset_manager.remove("acme_refused")

    asyncio.run(run())
