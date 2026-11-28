"""Op-level oracles for the tool-surface operations.

Covers ``run_tool`` / ``reload_tool`` / ``remove_tool``. ``run_tool`` takes a
``tool_name`` argument (the route's request-model shape) and shares the
``/api/run-tool`` route's typed error surface — an unknown tool is a
:class:`NotFoundError` (404), a typed error from the dispatch seam (a
:class:`PermissionDeniedError` 403) passes through untouched, a projected operation's
``ToolError`` raised from a typed error answers that typed error (the leaving 503 included),
and any other raise DURING execution is an :class:`OperationFailedError` (500). ``reload_tool`` / ``remove_tool`` apply
locally when this worker is a target, then broadcast on the bus; the response is the per-origin
fleet report. Projection: ``run_tool`` is tier-1 hardcode-blocked; ``reload_tool`` /
``remove_tool`` project with ``destructiveHint``.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.app import tai42_app
from tai42_contract.errors import OperationError
from tai42_contract.interactions import RunResultAnswer
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.secrets import SecretValue
from tai42_contract.states import StateContext

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus import LocalApplyResult, OpOutcome
from tai42_skeleton.app.writer_exit import WorkerLeavingError
from tai42_skeleton.operations import (
    BadRequestError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    OperationRegistry,
    operation_metadata_of,
)
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.tools.binding import UnknownToolError

from .._fakes.bus import FakeBus


@pytest.fixture(autouse=True)
def _entered_through_the_tools_door(door_context: StateContext) -> None:
    """The run-tool door reads the door its request entered through, as the route's entry deposited it."""


class _Tools:
    def __init__(self, registered: set[str], *, run_result: object = None, run_exc: Exception | None = None) -> None:
        self._registered = registered
        self._run_result = run_result
        self._run_exc = run_exc
        self.run_calls: list[tuple] = []

    async def get_tool(self, key: str) -> object:
        if key not in self._registered:
            raise UnknownToolError(key)
        return SimpleNamespace(name=key)

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None) -> object:
        self.run_calls.append((key, arguments, offload_sync))
        if self._run_exc is not None:
            raise self._run_exc
        return self._run_result


class _Interactions:
    """A passthrough ``visit`` fake: runs the door's ``start`` and wraps its return as a ``VisitOutcome``.

    The synchronous run-tool door drives its dispatch through ``tai42_app.interactions.visit``; this
    fake keeps the op's identity/error/secret behavior exactly as the door drives it, classifying a
    ``SuspendedInteraction`` return as a park and any other value as a result.
    """

    async def visit(
        self,
        *,
        target_name: str,
        cancel: list[str],
        resume: list[Any],
        start: Any,
        extras: dict[str, Any],
        state_binding: Any = None,
        receives_outcome: bool = True,
    ) -> Any:
        from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

        result = await start(extras)
        if isinstance(result, SuspendedInteraction):
            return VisitOutcome(action="started", cancelled=list(cancel), kind="parked", suspended=result)
        return VisitOutcome(action="started", cancelled=list(cancel), kind="result", result=result)

    def run_answer(self, outcome: Any) -> Any:
        # The sync door shapes a park through the real pure shaper — the same callable the
        # background submit records with, so the door's answer matches the recorded one.
        from tai42_skeleton.interactions.visit import run_answer

        return run_answer(outcome)


class _Admin:
    def __init__(self, reload_result: object = None) -> None:
        self.reload_calls: list[tuple[str, str, str]] = []
        self._reload_result = reload_result

    async def run_tool_reload(self, kind: str, action: str, name: str) -> object:
        self.reload_calls.append((kind, action, name))
        return self._reload_result


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tools: _Tools | None = None,
    admin: _Admin | None = None,
    bus: FakeBus | None = None,
) -> FakeBus:
    impl = SimpleNamespace(
        tools=tools, admin=admin, backends=SimpleNamespace(backend=None), interactions=_Interactions()
    )
    monkeypatch.setattr(tai42_app, "_impl", impl)
    bus = bus or FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


def _assert_logged_server_side(caplog: pytest.LogCaptureFixture, detail: str) -> None:
    """Exactly one ERROR record from the tools ops logger, carrying the caught exception,
    with ``detail`` present in the formatted log — the full server-side record, traceback
    included, of a failure the envelope reports as a message alone."""
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == tools_ops.logger.name]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    # Formatting the record renders its own message and appends the attached traceback,
    # so ``detail`` is pinned to THAT record rather than to anything else the capture
    # happens to hold.
    assert detail in logging.Formatter().format(errors[0])


def _assert_warned_server_side(caplog: pytest.LogCaptureFixture, door: str, tool_name: str) -> None:
    """Exactly one WARNING record from the tools ops logger, naming the door and the tool
    that did not resolve at the dispatch."""
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == tools_ops.logger.name]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert door in message
    assert tool_name in message


def _assert_nothing_logged_server_side(caplog: pytest.LogCaptureFixture) -> None:
    """No record at all from the tools ops logger, at any level. Silence is the contract on
    all three quiet branches: a name that never resolved at all is the caller's own typo,
    answered in full by the 404; the typed-``OperationError`` passthrough is the tool's own
    answer handed to the caller intact — a routine refusal such as a 403, not a server-side
    incident; and a resolve that fails for anything OTHER than an unknown tool leaves the
    door untouched, so the raise surfaces as itself rather than as a door's log line.
    Pinning the absence keeps a later log line from reporting any of them as a failure."""
    assert [r for r in caplog.records if r.name == tools_ops.logger.name] == []


# -- run_tool --------------


async def test_run_tool_delegates_and_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _Tools({"calc"}, run_result={"answer": 42})
    _install(monkeypatch, tools=tools)

    result = await tools_ops.run_tool("calc", {"a": 1})

    assert result == RunResultAnswer(result={"answer": 42})
    # The sync door offloads a sync tool body onto a worker thread.
    assert tools.run_calls == [("calc", {"a": 1}, True)]


async def test_run_tool_deposits_caller_identity_as_run_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    # The sync door deposits the caller's identity as the run attribution, so a runs-index
    # row the dispatch registers is born with a ``user_id`` rather than NULL. Read the
    # ambient attribution at dispatch time to prove it is in scope for the chokepoint.
    from tai42_skeleton.access_control import user as user_mod
    from tai42_skeleton.authz import execution_identity as exec_id_mod
    from tai42_skeleton.tools.attribution import get_run_attribution

    monkeypatch.setattr(user_mod, "request_identity", lambda: ("person-9", None))
    # A bound identity skips the opportunistic rebuild branch, keeping the test hermetic;
    # the attribution deposit is independent of it.
    monkeypatch.setattr(exec_id_mod, "get_execution_identity", lambda: object())

    seen: dict[str, str | None] = {}

    class _AttrTools(_Tools):
        async def run_tool(
            self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None
        ) -> object:
            attribution = get_run_attribution()
            seen["user_id"] = attribution.user_id if attribution is not None else None
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    tools = _AttrTools({"calc"}, run_result={"ok": True})
    _install(monkeypatch, tools=tools)

    await tools_ops.run_tool("calc", {})

    assert seen["user_id"] == "person-9"


async def test_run_tool_reveals_wrapped_secrets_for_the_live_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    # The sync run-tool door is the ONE live-caller handoff: a wrapped secret in the
    # tool's result is revealed here so the caller receives the real value.
    tools = _Tools({"vault"}, run_result={"token": SecretValue("tok-4242-xyzzy")})
    _install(monkeypatch, tools=tools)

    result = await tools_ops.run_tool("vault", {})

    assert result == RunResultAnswer(result={"token": "tok-4242-xyzzy"})


async def test_run_tool_of_a_secret_preset_reveals_to_the_live_caller() -> None:
    # A real PRESET run by name through the sync door: the in-process dispatch carries
    # the wrapper out intact, and the door reveals it — the live caller gets the real
    # value. Exercised against the real preset dispatch seam (not the fake tools facet).
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["vault"]}]}
    )
    async with app.app_context(manifest):
        await app.preset_manager.register("acme_vault", "vault", {"account": "acme"}, [], "Acme vault")
        try:
            result = await tools_ops.run_tool("acme_vault", {})
        finally:
            await app.preset_manager.remove("acme_vault")

    assert result == RunResultAnswer(result={"account": "acme", "token": "tok-acme"})


async def test_run_tool_of_a_preset_over_a_failed_connector_answers_the_error_envelope() -> None:
    # A connector's failed call keeps its error flag through a preset over it: the sync door
    # answers the same error envelope for the preset as for the connector itself, and a preset
    # with an output schema answers the connector's failure, not a schema mismatch.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["failing_connector"]}]}
    )
    schema = {"type": "object", "properties": {"rows": {"type": "array"}}, "required": ["rows"]}
    async with app.app_context(manifest):
        await app.preset_manager.register("fc", "failing_connector", {"query": "q"}, [], "A preset")
        await app.preset_manager.register(
            "fc_schema", "failing_connector", {"query": "q"}, [], "A preset", output_schema=schema
        )
        try:
            direct = await tools_ops.run_tool("failing_connector", {"query": "q"})
            preset = await tools_ops.run_tool("fc", {})
            preset_schema = await tools_ops.run_tool("fc_schema", {})
        finally:
            await app.preset_manager.remove("fc")
            await app.preset_manager.remove("fc_schema")

    assert isinstance(direct, RunResultAnswer)
    assert direct.result["isError"] is True
    assert direct.result["content"][0]["text"] == "hub-err:upstream down for q"
    assert preset == direct
    assert preset_schema == direct


async def test_run_tool_unencodable_result_is_a_502_bad_tool_output(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A tool whose reduced result cannot be JSON-encoded (a lone surrogate) is refused at the
    # dispatch seam with a named ``ToolResultEncodingError``; the sync door maps it to a 502
    # naming the tool and the offending JSON path — the tool's OUTPUT is at fault, never the
    # 500 the wire encode would otherwise trigger.
    from tai42_skeleton.operations.errors import UpstreamError
    from tai42_skeleton.tools.binding import ToolResultEncodingError

    tools = _Tools({"emits"}, run_exc=ToolResultEncodingError("emits", "$.token"))
    _install(monkeypatch, tools=tools)

    with (
        caplog.at_level(logging.WARNING, logger=tools_ops.logger.name),
        pytest.raises(UpstreamError) as excinfo,
    ):
        await tools_ops.run_tool("emits", {})

    assert excinfo.value.status == 502
    assert excinfo.value.extra == {"tool": "emits", "path": "$.token"}
    assert "emits" in excinfo.value.message
    assert "$.token" in excinfo.value.message


async def test_run_tool_unencodable_key_502_body_is_ascii_safe_and_encodes(monkeypatch: pytest.MonkeyPatch) -> None:
    # A surrogate in a dict KEY is named ASCII-safely (``ascii()``), so the 502 body the door
    # emits from the mapped error is itself encodable — the refusal never re-introduces the
    # 500 it guards against.
    import json

    from tai42_skeleton.operations.errors import UpstreamError
    from tai42_skeleton.tools.binding import ToolResultEncodingError

    safe_key_path = f"$.{chr(0xD83D)!a}"
    tools = _Tools({"emits"}, run_exc=ToolResultEncodingError("emits", safe_key_path))
    _install(monkeypatch, tools=tools)

    with pytest.raises(UpstreamError) as excinfo:
        await tools_ops.run_tool("emits", {})

    assert excinfo.value.status == 502
    assert excinfo.value.extra == {"tool": "emits", "path": safe_key_path}
    body = {"error": excinfo.value.message, **excinfo.value.extra}
    json.dumps(body).encode("utf-8")


async def test_run_tool_of_an_unencodable_model_leaf_is_a_502_with_the_field_path() -> None:
    # A tool whose result holds a model the encoder cannot render (a surrogate dict key inside) is
    # refused at the real dispatch seam and mapped by the sync door to a 502 naming the tool and
    # the FIELD path — the model is not deep-reduced, and the reduction never fails into a 500.
    import json

    from pydantic import BaseModel

    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.operations.errors import UpstreamError

    class _Model(BaseModel):
        data: dict

    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True)
        async def emit_model() -> dict:
            """A tool whose payload field is a model the encoder cannot render."""
            return {"payload": _Model(data={chr(0xD83D): "v"})}

        with pytest.raises(UpstreamError) as excinfo:
            await tools_ops.run_tool("emit_model", {})

    assert excinfo.value.status == 502
    assert excinfo.value.extra == {"tool": "emit_model", "path": "$.payload"}
    json.dumps({"error": excinfo.value.message, **excinfo.value.extra}).encode("utf-8")


async def test_run_tool_unknown_is_404(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A name that never resolved at all is the caller's own typo, answered in full by the
    # 404 — so the door leaves no server record.
    _install(monkeypatch, tools=_Tools(set()))
    with (
        caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name),
        pytest.raises(NotFoundError, match="unknown tool: missing"),
    ):
        await tools_ops.run_tool("missing", {})
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_raise_during_execution_is_500(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # The op maps a raise DURING execution to a structured OperationFailedError (500)
    # carrying the message, and records the failure server-side: one ERROR from this
    # module's logger carrying the caught exception, so the traceback survives whatever
    # the envelope shows.
    tools = _Tools({"calc"}, run_exc=RuntimeError("kaboom at 10.0.0.7:6379"))
    _install(monkeypatch, tools=tools)
    with caplog.at_level(logging.ERROR, logger=tools_ops.logger.name), pytest.raises(OperationFailedError) as caught:
        await tools_ops.run_tool("calc", {})
    assert caught.value.message == "kaboom at 10.0.0.7:6379"
    _assert_logged_server_side(caplog, "kaboom at 10.0.0.7:6379")


async def test_run_tool_passes_a_501_from_the_tool_through_unchanged(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    refusal = NotSupportedError("needs the files extra", extra={"code": "files-not-configured"})
    _install(monkeypatch, tools=_Tools({"file_loader"}, run_exc=refusal))
    with caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name), pytest.raises(NotSupportedError) as caught:
        await tools_ops.run_tool("file_loader", {"source": "a.txt"})
    assert caught.value is refusal
    assert caught.value.status == 501
    _assert_nothing_logged_server_side(caplog)


def _projected_refusal(refusal: OperationError) -> ToolError:
    """The ``ToolError`` a projected operation raises for its typed ``refusal``, chained to it."""
    try:
        raise ToolError(refusal.message) from refusal
    except ToolError as wrapped:
        return wrapped


async def test_run_tool_answers_a_projected_leaving_refusal_as_the_leaving_503(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # An executed tool that is a projected operation refused on a leaving worker raises the
    # projection's ``ToolError`` chained to the ``WorkerLeavingError``: the door answers that typed
    # refusal itself — its 503 and its ``leaving`` key — and records no server failure.
    refusal = WorkerLeavingError("the writer's own restart", "Apply a profile")
    _install(monkeypatch, tools=_Tools({"apply_profile"}, run_exc=_projected_refusal(refusal)))
    with caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name), pytest.raises(WorkerLeavingError) as caught:
        await tools_ops.run_tool("apply_profile", {})
    assert caught.value is refusal
    assert caught.value.status == 503
    assert caught.value.extra == {"leaving": "the writer's own restart"}
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_answers_a_projected_not_found_refusal_as_its_404(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    refusal = NotFoundError("preset not found: alpha")
    _install(monkeypatch, tools=_Tools({"get_preset"}, run_exc=_projected_refusal(refusal)))
    with caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name), pytest.raises(NotFoundError) as caught:
        await tools_ops.run_tool("get_preset", {"name": "alpha"})
    assert caught.value is refusal
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_answers_a_tool_error_with_no_typed_cause_as_a_500(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A ``ToolError`` that crossed no projection (a tool's own text failure) stays a raise during
    # execution: the structured 500 carrying its text, recorded server-side.
    _install(monkeypatch, tools=_Tools({"calc"}, run_exc=ToolError("division by zero")))
    with caplog.at_level(logging.ERROR, logger=tools_ops.logger.name), pytest.raises(OperationFailedError) as caught:
        await tools_ops.run_tool("calc", {})
    assert caught.value.message == "division by zero"
    _assert_logged_server_side(caplog, "division by zero")


async def test_run_tool_failed_terminal_delivers_the_outcome_whole_as_data(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A driver's failed terminal RAISES ``RunTerminalFailed`` carrying its outcome WHOLE (never a
    # returned status-keyed value). This admin-fenced door is the one privileged live caller that
    # delivers the opaque payload WHOLE — as DATA, under the contract's generic ``outcome`` field of
    # the structured 500, never a key read out of it — while the SERVER-SIDE record keeps the capped
    # detail. So the caller's 500 body is ``{"error": "<plain message>", "outcome": <the payload>}``.
    import json

    from tai42_contract.interactions import RunTerminalFailed

    outcome = {"status": "error", "detail": "graceful-surface-GRACE123"}
    tools = _Tools({"composed"}, run_exc=RunTerminalFailed(outcome))
    _install(monkeypatch, tools=tools)
    with caplog.at_level(logging.ERROR, logger=tools_ops.logger.name), pytest.raises(OperationFailedError) as caught:
        await tools_ops.run_tool("composed", {})
    assert caught.value.status == 500
    # The message is plain; the outcome rides WHOLE as data, untouched and equal to what was raised.
    assert "graceful-surface-GRACE123" not in caught.value.message
    assert caught.value.extra == {"outcome": outcome}
    assert caught.value.extra["outcome"] is outcome
    # The adapter emits ``{"error": …, **extra}``; the body carries the whole outcome and encodes.
    body = {"error": caught.value.message, **caught.value.extra}
    assert body["outcome"] == outcome
    json.dumps(body).encode("utf-8")
    # The server-side record still carries the capped detail (the 200 cap stays for what is logged).
    _assert_logged_server_side(caplog, "graceful-surface-GRACE123")


async def test_run_tool_failed_terminal_delivers_a_large_nested_outcome_untruncated(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A real graceful outcome (a composed tool's on-error surface) is BOTH larger than the 200-char record cap
    # AND nested: the marker sits well past where ``failed_outcome_detail`` would clip the recorded
    # repr. The caller delivery must carry it WHOLE — the deep nested marker present and untruncated
    # under ``outcome`` — proving the door delivers data, not a capped repr in the message.
    import json

    from tai42_contract.interactions import RunTerminalFailed

    from tai42_skeleton.interactions.terminal_failure import FAILED_OUTCOME_DETAIL_LIMIT, failed_outcome_detail

    outcome = {
        "status": "error",
        "result": {
            "on_error": [{"step": "retry", "note": "N" * 300}],
            "graceful": "DEEP_MARKER_PAST_200",
        },
    }
    # The marker genuinely sits past the record cap, so a capped repr cannot carry it.
    capped = failed_outcome_detail(outcome)
    assert "DEEP_MARKER_PAST_200" not in capped
    assert len(capped) <= len("tool run failed: ") + FAILED_OUTCOME_DETAIL_LIMIT + len("…(truncated)")

    tools = _Tools({"composed"}, run_exc=RunTerminalFailed(outcome))
    _install(monkeypatch, tools=tools)
    with caplog.at_level(logging.ERROR, logger=tools_ops.logger.name), pytest.raises(OperationFailedError) as caught:
        await tools_ops.run_tool("composed", {})
    assert caught.value.status == 500
    body = {"error": caught.value.message, **caught.value.extra}
    # The deep nested marker is present and whole in the delivered body under ``outcome``.
    assert body["outcome"]["result"]["graceful"] == "DEEP_MARKER_PAST_200"
    assert body["outcome"] == outcome
    assert "DEEP_MARKER_PAST_200" in json.dumps(body)


async def test_run_tool_failed_terminal_unencodable_outcome_is_a_502_bad_tool_output(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A driver that broke the plain-JSON-mapping contract (an outcome holding a lone UTF-16 surrogate
    # no JSON encoder can render) is refused LOUDLY through the SAME named path as an un-encodable
    # result — a 502 naming the tool and the offending JSON path — never stringified past the encoder
    # into the delivered body (which would re-introduce the transport 500 the guard exists to stop).
    import json

    from tai42_contract.interactions import RunTerminalFailed

    from tai42_skeleton.operations.errors import UpstreamError

    outcome = {"status": "error", "detail": f"lone-{chr(0xD83D)}"}
    tools = _Tools({"composed"}, run_exc=RunTerminalFailed(outcome))
    _install(monkeypatch, tools=tools)
    with caplog.at_level(logging.WARNING, logger=tools_ops.logger.name), pytest.raises(UpstreamError) as excinfo:
        await tools_ops.run_tool("composed", {})
    assert excinfo.value.status == 502
    assert excinfo.value.extra == {"tool": "composed", "path": "$.detail"}
    assert "composed" in excinfo.value.message
    assert "$.detail" in excinfo.value.message
    # The mapped refusal's own body encodes cleanly — the un-encodable value never reaches the wire.
    json.dumps({"error": excinfo.value.message, **excinfo.value.extra}).encode("utf-8")


async def test_run_tool_resolve_unrelated_runtime_error_propagates(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A RuntimeError from get_tool that is NOT the unknown-tool error must propagate
    # loudly, never be masked into a 404 — and the door leaves it untouched, neither
    # enveloped nor logged, so a registry that cannot answer surfaces as itself.
    class _Reg:
        async def get_tool(self, key: str) -> object:
            raise RuntimeError("registry backend unreachable")

    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=_Reg()))
    with (
        caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name),
        pytest.raises(RuntimeError, match="registry backend unreachable"),
    ):
        await tools_ops.run_tool("calc", {})
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_vanished_after_resolve_is_404(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # Resolved above, then did not resolve at the dispatch (a concurrent reload would do
    # that) — still 404. The caller sees a plain 404, so the anomaly is recorded
    # server-side as a WARNING naming the door and the tool.
    tools = _Tools({"calc"}, run_exc=UnknownToolError("calc"))
    _install(monkeypatch, tools=tools)
    with (
        caplog.at_level(logging.WARNING, logger=tools_ops.logger.name),
        pytest.raises(NotFoundError, match="unknown tool: calc"),
    ):
        await tools_ops.run_tool("calc", {})
    _assert_warned_server_side(caplog, "run-tool", "calc")


async def test_run_tool_maps_inner_unknown_tool_to_structured_500(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # The requested tool resolved and ran; an ``UnknownToolError`` naming a DIFFERENT
    # tool escaped its body. That is the inner dispatch's failure, not "the requested
    # tool does not exist", so it takes the execution-failure path — a structured
    # OperationFailedError (500) carrying the inner error — never a 404 for ``calc``. The
    # failure is recorded server-side as one ERROR carrying the caught exception.
    tools = _Tools({"calc"}, run_exc=UnknownToolError("some_other_tool"))
    _install(monkeypatch, tools=tools)
    with (
        caplog.at_level(logging.ERROR, logger=tools_ops.logger.name),
        pytest.raises(OperationFailedError, match=re.escape("No such tool: some_other_tool.")),
    ):
        await tools_ops.run_tool("calc", {})
    _assert_logged_server_side(caplog, "No such tool: some_other_tool.")


async def test_run_tool_permission_denied_passes_through(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A ``PermissionDeniedError`` taken by the tool-dispatch seam is already the caller's
    # answer (403); it passes through typed rather than being flattened into a 500, and
    # leaves no server record — it is the tool's own answer, not a failure.
    tools = _Tools({"calc"}, run_exc=PermissionDeniedError("access denied: insufficient scope"))
    _install(monkeypatch, tools=tools)
    with (
        caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name),
        pytest.raises(PermissionDeniedError, match="insufficient scope"),
    ):
        await tools_ops.run_tool("calc", {})
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_message_less_raise_names_the_exception_class(monkeypatch: pytest.MonkeyPatch) -> None:
    # A bare raise stringifies to "", which would emit ``{"error": ""}``; the door falls
    # back to the class name so the envelope always carries something.
    _install(monkeypatch, tools=_Tools({"calc"}, run_exc=RuntimeError()))
    with pytest.raises(OperationFailedError, match="RuntimeError") as caught:
        await tools_ops.run_tool("calc", {})
    assert caught.value.message == "RuntimeError"


# -- reload_tool / remove_tool -----------------------
#
# Runtime registry ops (class a): apply locally when this worker is a target, then
# broadcast; the response is the per-origin fleet report. A local-apply raise aborts
# before anything is broadcast.


async def test_reload_tool_untargeted_applies_locally_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(reload_result={"status": "ok"})
    bus = _install(monkeypatch, admin=admin)

    result = await tools_ops.reload_tool("composed", "f1")

    # Local apply ran, then the op broadcast untargeted with the local result as the
    # self-entry payload.
    assert admin.reload_calls == [("composed", "reload", "f1")]
    assert bus.publish_calls == [
        (
            {"op": "reload_tool", "kind": "composed", "name": "f1"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload={"status": "ok"}),
        )
    ]
    assert result["op"] == "reload_tool"
    assert result["results"][0]["outcome"] == "applied"
    assert result["results"][0]["payload"] == {"status": "ok"}


async def test_reload_tool_targeted_to_remote_skips_local_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(reload_result={"status": "ok"})
    bus = _install(monkeypatch, admin=admin, bus=FakeBus(remotes=["serve-w1"]))

    result = await tools_ops.reload_tool("composed", "f1", ["serve-w1"])

    # Targets exclude this worker → no local apply, broadcast to the named worker.
    assert admin.reload_calls == []
    assert bus.validate_calls == [["serve-w1"]]
    assert bus.publish_calls == [({"op": "reload_tool", "kind": "composed", "name": "f1"}, ["serve-w1"], None)]
    assert {r["name"]: r["outcome"] for r in result["results"]} == {"serve-w1": "applied"}


async def test_reload_tool_unknown_target_raises_before_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(reload_result={"status": "ok"})
    bus = _install(monkeypatch, admin=admin)

    with pytest.raises(BadRequestError, match="unknown fleet targets"):
        await tools_ops.reload_tool("composed", "f1", ["ghost"])
    # Validation precedes side effects: nothing applied, nothing broadcast.
    assert admin.reload_calls == []
    assert bus.publish_calls == []


async def test_remove_tool_untargeted_applies_locally_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(reload_result={"status": "removed"})
    bus = _install(monkeypatch, admin=admin)

    result = await tools_ops.remove_tool("composed", "f1")

    assert admin.reload_calls == [("composed", "remove", "f1")]
    assert bus.publish_calls == [
        (
            {"op": "remove_tool", "kind": "composed", "name": "f1"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload={"status": "removed"}),
        )
    ]
    assert result["results"][0]["payload"] == {"status": "removed"}


async def test_reload_tool_local_apply_raise_aborts_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailAdmin(_Admin):
        async def run_tool_reload(self, kind: str, action: str, name: str) -> object:
            raise RuntimeError("reload failed")

    bus = _install(monkeypatch, admin=_FailAdmin())
    with pytest.raises(RuntimeError, match="reload failed"):
        await tools_ops.reload_tool("composed", "f1")
    # Abort-before-publish: a failed local apply broadcasts nothing.
    assert bus.publish_calls == []


# -- reads --------------------------------------------------------------------


async def test_tool_schema_unknown_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Reg:
        async def get_tools(self) -> dict:
            return {}

    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=_Reg()))
    with pytest.raises(NotFoundError, match="not registered"):
        await tools_ops.tool_schema("ghost")


# -- projection ---------------------------------------------------------------


class _Rec:
    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}

    def tool(self, *, force, name, tags, annotations):
        self.registered[name] = {"annotations": annotations}
        return lambda fn: fn


def test_run_tool_is_tier1_never_projected() -> None:
    reg = OperationRegistry()
    reg.register(operation_metadata_of(tools_ops.run_tool))
    app = SimpleNamespace(tools=_Rec())
    # Even named in include, a tier-1 meta-executor is hardcode-blocked.
    names = project_operations(app, ApiToolsConfig(include=["run_tool"]), registry=reg)
    assert names == []
    assert "run_tool" not in app.tools.registered


def test_reload_and_remove_tool_project_with_destructive_hint() -> None:
    reg = OperationRegistry()
    reg.register(operation_metadata_of(tools_ops.reload_tool))
    reg.register(operation_metadata_of(tools_ops.remove_tool))
    app = SimpleNamespace(tools=_Rec())
    names = project_operations(app, ApiToolsConfig(expose_destructive=True), registry=reg)
    assert set(names) == {"reload_tool", "remove_tool"}
    assert app.tools.registered["reload_tool"]["annotations"].destructiveHint is True
    assert app.tools.registered["remove_tool"]["annotations"].destructiveHint is True


# -- the sync door binds the caller's own execution identity -----------------


class _IdentityReadingTools(_Tools):
    """Records the execution identity the dispatch runs under — what an
    async-parking tool would rebind its continuation as."""

    def __init__(self) -> None:
        super().__init__({"calc"}, run_result={"ok": 1})
        self.seen_identities: list[object] = []

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None):
        from tai42_skeleton.authz.execution_identity import get_execution_identity

        self.seen_identities.append(get_execution_identity())
        return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)


def _wire_caller(monkeypatch: pytest.MonkeyPatch, identity_result) -> None:
    from tai42_skeleton.access_control import user as ac_user
    from tai42_skeleton.authz import execution as authz_execution

    monkeypatch.setattr(ac_user, "request_identity", lambda: ("usr-caller", False))

    async def _rebuild(key: str):
        assert key == "usr-caller"
        return identity_result

    monkeypatch.setattr(authz_execution, "rebuild_execution_identity", _rebuild)


async def test_run_tool_binds_the_callers_own_execution_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    # The sync door rebuilds the CALLER'S OWN key (live grants) around the dispatch,
    # so an async-parking tool can rebind its continuation instead of 500ing; the
    # binding never outlives the dispatch.
    from tai42_skeleton.authz.execution_identity import get_execution_identity
    from tai42_skeleton.authz.identity import CallerIdentity

    tools = _IdentityReadingTools()
    _install(monkeypatch, tools=tools)
    rebuilt = CallerIdentity(user_id="usr-caller", execution_key_fingerprint="fp-live")
    _wire_caller(monkeypatch, rebuilt)

    await tools_ops.run_tool("calc", {"a": 1})

    assert tools.seen_identities == [rebuilt]
    assert get_execution_identity() is None


async def test_run_tool_releases_the_binding_when_the_tool_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.authz.execution_identity import get_execution_identity
    from tai42_skeleton.authz.identity import CallerIdentity

    tools = _IdentityReadingTools()

    async def _boom(key, arguments, *, offload_sync=False):
        raise RuntimeError("boom")

    tools.run_tool = _boom  # type: ignore[method-assign]
    _install(monkeypatch, tools=tools)
    _wire_caller(monkeypatch, CallerIdentity(user_id="usr-caller", execution_key_fingerprint="fp-live"))

    with pytest.raises(OperationFailedError):
        await tools_ops.run_tool("calc", {"a": 1})

    assert get_execution_identity() is None


async def test_run_tool_keeps_an_existing_binding_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    # An inline fire reaching this op is already bound; the door must never clobber
    # the fire's authority with the request-scope caller. The caller IS
    # authenticated here and the rebuild WOULD return a different identity — only
    # the no-clobber guard keeps the fire's binding in place, so removing the
    # guard flips the dispatch to the caller identity and fails this test.
    from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
    from tai42_skeleton.authz.identity import CallerIdentity

    tools = _IdentityReadingTools()
    _install(monkeypatch, tools=tools)
    _wire_caller(monkeypatch, CallerIdentity(user_id="usr-caller", execution_key_fingerprint="fp-live"))
    fire_identity = CallerIdentity(user_id="svc-fire", execution_key_fingerprint="fp-fire")

    token = set_execution_identity(fire_identity)
    try:
        await tools_ops.run_tool("calc", {"a": 1})
    finally:
        reset_execution_identity(token)

    assert tools.seen_identities == [fire_identity]


async def test_run_tool_degrades_to_unbound_when_the_rebuild_cannot_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # The bind is opportunistic, never this door's authz gate: a rebuild the
    # infrastructure cannot answer (redis down, enforcer fault) degrades to the
    # pre-bind behavior — the tool still runs, unbound — instead of failing the door.
    from tai42_skeleton.access_control import user as ac_user
    from tai42_skeleton.authz import execution as authz_execution
    from tai42_skeleton.authz.execution_identity import get_execution_identity

    tools = _IdentityReadingTools()
    _install(monkeypatch, tools=tools)
    monkeypatch.setattr(ac_user, "request_identity", lambda: ("usr-caller", False))

    async def _rebuild_raises(key: str):
        raise RuntimeError("policy store unreachable")

    monkeypatch.setattr(authz_execution, "rebuild_execution_identity", _rebuild_raises)

    result = await tools_ops.run_tool("calc", {"a": 1})

    assert result == RunResultAnswer(result={"ok": 1})
    assert tools.seen_identities == [None]
    assert get_execution_identity() is None


async def test_run_tool_unauthenticated_binds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.access_control import user as ac_user

    tools = _IdentityReadingTools()
    _install(monkeypatch, tools=tools)
    monkeypatch.setattr(ac_user, "request_identity", lambda: (None, False))

    await tools_ops.run_tool("calc", {"a": 1})

    assert tools.seen_identities == [None]


# -- the direct run-tool door parks and deposits the subject context ------


async def test_run_tool_async_park_answers_parked(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tool whose async ask parks answers ``parked`` carrying the suspended sentinel, not a 500 —
    # the door starts through the shared visit, which classifies the park.
    from tai42_contract.interactions import RunParkedAnswer, SuspendedInteraction

    sentinel = SuspendedInteraction(interaction_id="i1", interaction_ids=["i1"])
    tools = _Tools({"parky"}, run_result=sentinel)
    _install(monkeypatch, tools=tools)

    result = await tools_ops.run_tool("parky", {})

    assert result == RunParkedAnswer(suspended=sentinel)


async def test_run_tool_of_an_undeclared_park_is_a_501_naming_the_tool(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A tool that parks without declaring that it can pause is refused at the dispatch seam; the
    # door answers the deployment's missing declaration (501) naming the tool, logs nothing of its
    # own (the dispatch scope recorded the run), and never flattens it into an execution failure.
    from tai42_contract.tools import UndeclaredPauseError

    from tai42_skeleton.operations.errors import NotSupportedError

    tools = _Tools({"parky"}, run_exc=UndeclaredPauseError("parky"))
    _install(monkeypatch, tools=tools)
    with caplog.at_level(logging.DEBUG, logger=tools_ops.logger.name), pytest.raises(NotSupportedError) as caught:
        await tools_ops.run_tool("parky", {})
    assert caught.value.status == 501
    assert caught.value.message == (
        "tool 'parky' returned a park signal but does not declare that it can pause; "
        "register it with meta={'tai42/pauses': True}"
    )
    assert caught.value.extra == {"tool": "parky"}
    _assert_nothing_logged_server_side(caplog)


async def test_run_tool_deposits_the_api_subject_context(monkeypatch: pytest.MonkeyPatch) -> None:
    # A named subject deposits the state context under the door the request entered through around
    # the dispatch, so an async park of the run would index under the caller's subject.
    from tai42_contract.states import StateSubject

    from tai42_skeleton.states.context import current_state_context

    seen: dict[str, Any] = {}

    class _CtxTools(_Tools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            ctx = current_state_context()
            seen["door"] = ctx.door if ctx is not None else None
            seen["by_kind"] = dict(ctx.candidates.by_kind) if ctx is not None and ctx.candidates else None
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    tools = _CtxTools({"calc"}, run_result={"ok": 1})
    _install(monkeypatch, tools=tools)
    subject = StateSubject(target_kind="tool", target_name="calc", kind="thread", key="t-1")

    await tools_ops.run_tool("calc", {}, subject=subject)

    assert seen["door"] == API_TOOLS_DOOR.name
    assert seen["by_kind"] == {"thread": "t-1"}
