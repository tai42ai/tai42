"""An operation whose failure gives no text: what the caller, the run's row or the model reads names its type."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.interactions import MalformedParkMarkerError
from tai42_contract.manifest.errors import McpListingUnavailableError

from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import BackupRegistry, _empty_report
from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.interactions.ask import delivery
from tai42_skeleton.operations import _broadcast, backup, tools
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.operations.listing_failure import listing_failure
from tai42_skeleton.operations.model_call import run
from tai42_skeleton.operations.model_call.errors import ProviderRefusalError
from tai42_skeleton.operations.model_call.pause import middleware
from tai42_skeleton.operations.presets import authoring, rename
from tai42_skeleton.operations.tool_runs import supervisor
from tai42_skeleton.routers import model_call

from .._textless_errors import textless, textless_errors


def _raising(error: BaseException) -> Any:
    async def raises(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raises


@textless_errors
def test_a_tool_s_raise_at_the_run_tool_door(error: Exception) -> None:
    failed = tools._dispatch_failure("notes", error)
    assert (type(failed), failed.message) == (OperationFailedError, type(error).__name__)


def test_a_terminal_outcome_json_cannot_carry(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuses(value: object, what: str) -> str:
        raise ValueError

    monkeypatch.setattr(supervisor, "finite_json", refuses)
    fields = supervisor._failed_terminal_fields("notes", {}, [])
    assert (fields["status"], fields["error"]) == ("failed", "ValueError")


@textless_errors
async def test_a_question_s_delivery_that_raises_states_its_type(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    stated: list[str] = []

    async def pruned(*args: Any) -> str:
        return "pruned"

    async def emit(**event: Any) -> None:
        stated.append(event["error"])

    monkeypatch.setattr(delivery, "prune", pruned)
    monkeypatch.setattr(delivery, "emit_delivery_failed", emit)
    assert await delivery._prune_and_report_failure(
        cast(Any, None),
        error,
        interaction_id="i-1",
        group="g",
        question="q",
        sensitive=False,
        channel="sms",
        recipient=None,
    )
    assert stated == [type(error).__name__]


def test_a_parked_result_the_run_may_not_claim_is_answered_by_its_refusal_s_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    malformed, foreign = textless(MalformedParkMarkerError), textless(middleware.NestedParkOwnershipError)

    def refuses(error: Exception) -> Any:
        def raises(*args: Any, **kwargs: Any) -> Any:
            raise error

        return raises

    monkeypatch.setattr(middleware, "_trailing_tool_messages", lambda messages: messages)
    monkeypatch.setattr(middleware, "read_suspended_interaction_marker", refuses(malformed))
    _, refusals = middleware._scan_parks([ToolMessage(id="m-1", tool_call_id="c-1", name="ask", content="{}")])
    assert [message.content for message in refusals] == [type(malformed).__name__]
    monkeypatch.setattr(middleware, "assert_park_adoptable", refuses(foreign))
    park = {"message_id": "m-1", "tool_call_id": "c-1", "name": "ask", "interaction_id": "i", "resume_owner": None}
    _, refusals = middleware._partition_claimable([park])
    assert [message.content for message in refusals] == [type(foreign).__name__]


@textless_errors
def test_the_model_call_s_route_answers_a_dispatch_s_raise_by_its_type(error: Exception) -> None:
    assert model_call._ended_by(error).message == f"the model call failed: {type(error).__name__}"


@textless_errors
def test_a_provider_s_raise_ends_the_model_call_with_its_type(error: Exception) -> None:
    loop = cast(Any, SimpleNamespace(raised_by_model_request=lambda raised: raised is error))
    refusal = run._refusal(error, loop, 1)
    assert isinstance(refusal, ProviderRefusalError)
    assert refusal.message == f"the model refused the request: {type(error).__name__}"


def test_the_model_call_s_route_answers_a_timeout_by_its_type() -> None:
    timed_out = textless(TurnTimeoutError)
    assert model_call._ended_by(timed_out).message == type(timed_out).__name__


@textless_errors
def test_a_server_s_listing_that_raises(error: Exception) -> None:
    assert listing_failure("listing notes", error).message == f"listing notes: {type(error).__name__}"


def test_a_server_with_no_listing_held() -> None:
    unavailable = textless(McpListingUnavailableError)
    unavailable.cause = "starting"
    assert listing_failure("listing notes", unavailable).message == f"listing notes: {type(unavailable).__name__}"


@textless_errors
async def test_a_backup_section_s_import_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    async def restored(name: str, payload: object) -> BackupSectionReport:
        if name == "broken":
            raise error
        return BackupSectionReport()

    sections = [SimpleNamespace(name=name, secret=False) for name in ("broken", "deferred")]
    registry = SimpleNamespace(sections=lambda: sections, import_section=restored)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(backup=registry))
    monkeypatch.setattr(backup, "take_deferred_imports", lambda: [("deferred", _raising(error))])
    document = {"version": 1, "sections": {"broken": {}, "deferred": {}}}
    report = await backup.import_backup(document, ["broken", "deferred"])
    assert {name: section.errors for name, section in report.sections.items()} == {
        "broken": [type(error).__name__],
        "deferred": [type(error).__name__],
    }


@textless_errors
async def test_a_storage_section_s_import_and_its_eviction_that_raise(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails_part_way(_payload: object) -> BackupSectionReport:
        report = _empty_report()
        report.updated += 1
        raise error

    registry = BackupRegistry()
    registry.register_section("storage", dict, fails_part_way)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(backup=registry))
    monkeypatch.setattr(backup, "_evict_templates_fleetwide", _raising(error))
    report = await backup.import_backup({"version": 1, "sections": {"storage": {}}}, ["storage"])
    assert report.sections["storage"].errors == [type(error).__name__] * 2
    assert report.sections["storage"].updated == 1


@textless_errors
async def test_a_preset_s_bake_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instance, "app", SimpleNamespace(presets=SimpleNamespace(bind=_raising(error))))
    refusal = await authoring._dry_run_bind_error("notes", {}, name="p", description="d", extensions=[])
    assert refusal == f"preset 'p' cannot bind: {type(error).__name__}"


@textless_errors
async def test_a_rename_whose_cascade_and_undo_raise(error: Exception) -> None:
    with pytest.raises(OperationFailedError) as failed:
        await rename._unwind_rename(
            cast(Any, SimpleNamespace(remove=_raising(error))),
            None,
            "old",
            "new",
            [],
            cause=error,
            failed=("old", "new"),
        )
    name = type(error).__name__
    assert failed.value.message == (
        f"preset 'old' cannot be renamed — a rename cascade failed for 'old' -> 'new': {name}; "
        f"the undo stopped at unbinding 'new': {name}"
    )


@textless_errors
def test_a_fleet_apply_that_raises(error: Exception) -> None:
    name = type(error).__name__
    assert _broadcast.failed_apply(error, None).error == name
    failed = _broadcast.FleetBroadcastError("reload_config", cast(Any, None), error)
    assert str(failed) == f"reload_config: change persisted but fleet propagation failed — {name}"
