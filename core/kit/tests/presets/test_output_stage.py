"""A preset's output stage: the output map, then the output schema, over the value a preset call returns."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunFailed
from tai42_contract.presets import PresetOutputStage
from tai42_contract.secrets import SecretValue

from tai42_kit.compute.errors import ComputeWorkerLostError
from tai42_kit.presets import output_stage
from tai42_kit.presets.output_stage import PresetOutputError, run_output_stage, run_output_stages
from tai42_kit.presets.testing import StoredPresets
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError
from tai42_kit.utils.data.jq_library_testing import BrokenLibrary, OwnerViews, provider_bound

_TOKEN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"token": {"type": "string", "minLength": 6}},
}


@pytest.fixture(autouse=True)
def presets() -> Iterator[StoredPresets]:
    """The stored presets whose stages the tests run, each alice's."""
    stored = StoredPresets()
    for name in ("p", "inner", "outer"):
        stored.put(name, owner="alice")
    with tai42_app.bound(SimpleNamespace(presets=stored)):
        yield stored


async def test_a_failed_run_passes_untouched() -> None:
    failed = RunFailed(outcome={"status": "failed"}, reply="sorry")
    stage = PresetOutputStage(preset="p", output_map=".nope", output_schema={"type": "string"})
    assert await run_output_stage(stage, failed) is failed


async def test_a_stage_with_nothing_set_returns_the_value() -> None:
    value = {"a": 1}
    assert await run_output_stage(PresetOutputStage(preset="p"), value) is value


async def test_the_map_runs_then_the_schema_checks_the_mapped_value() -> None:
    stage = PresetOutputStage(
        preset="p", output_map="{mapped: .a}", output_schema={"type": "object", "required": ["mapped"]}
    )
    assert await run_output_stage(stage, {"a": 7}) == {"mapped": 7}
    refusing = PresetOutputStage(preset="p", output_map=".a", output_schema={"type": "string"})
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stage(refusing, {"a": 7})
    assert str(caught.value) == (
        "preset 'p' output does not match its output_schema: "
        "value does not match schema at $: 7 is not of type 'string'"
    )
    assert caught.value.preset == "p"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_a_map_over_a_secret_bearing_value_is_refused_before_jq_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("jq ran over a secret")

    monkeypatch.setattr(output_stage, "run_jq_first", _never)
    stage = PresetOutputStage(preset="p", output_map=".token")
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stage(stage, {"token": SecretValue("tok-secret")})
    assert str(caught.value) == "preset 'p' output map cannot run over a result that carries a secret"


async def test_a_conforming_secret_bearing_value_is_validated_unwrapped_and_returned_sealed() -> None:
    secret = SecretValue("tok-long-enough")
    value = {"token": secret}
    returned = await run_output_stage(PresetOutputStage(preset="p", output_schema=_TOKEN_SCHEMA), value)
    assert returned is value
    assert returned["token"] is secret


async def test_a_secret_bearing_mismatch_reads_the_value_free_text() -> None:
    stage = PresetOutputStage(preset="p", output_schema=_TOKEN_SCHEMA)
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stage(stage, {"token": SecretValue("tok-x")})
    assert str(caught.value) == (
        "preset 'p' output does not match its output_schema: value does not match schema at $.token: "
        "breaks the schema's 'minLength' rule: 6 (the value is not shown)"
    )
    assert "tok-x" not in str(caught.value)
    assert "tok-x" not in repr(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_a_plain_mismatch_quotes_the_instance_and_chains_nothing() -> None:
    stage = PresetOutputStage(preset="p", output_schema=_TOKEN_SCHEMA)
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stage(stage, {"token": "tok-x"})
    assert str(caught.value) == (
        "preset 'p' output does not match its output_schema: value does not match schema at $.token: "
        "'tok-x' is too short"
    )
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_a_jq_failure_names_the_preset_and_logs_the_jq_text(caplog: pytest.LogCaptureFixture) -> None:
    stage = PresetOutputStage(preset="p", output_map='error("leaked \\(.a)")')
    with caplog.at_level(logging.WARNING), pytest.raises(PresetOutputError) as caught:
        await run_output_stage(stage, {"a": "base-value"})
    assert str(caught.value) == "preset 'p' output map failed"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    assert "base-value" not in str(caught.value)
    assert any("'p'" in record.getMessage() and "base-value" in record.getMessage() for record in caplog.records)


async def test_an_empty_map_output_is_a_failure() -> None:
    with pytest.raises(PresetOutputError, match=r"^preset 'p' output map failed$"):
        await run_output_stage(PresetOutputStage(preset="p", output_map="empty"), {"a": 1})


async def test_a_jq_budget_overrun_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow(*_args: Any, **_kwargs: Any) -> Any:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    monkeypatch.setattr(output_stage, "run_jq_first", _slow)
    with pytest.raises(PresetOutputError, match=r"^preset 'p' output map failed$"):
        await run_output_stage(PresetOutputStage(preset="p", output_map="."), {"a": 1})


async def test_a_lost_compute_worker_propagates_out_of_the_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    lost = ComputeWorkerLostError("the worker running compute job j ended with exit code -9")

    async def _lost(*_args: Any, **_kwargs: Any) -> Any:
        raise lost

    monkeypatch.setattr(output_stage, "run_jq_first", _lost)
    with pytest.raises(ComputeWorkerLostError) as caught:
        await run_output_stage(PresetOutputStage(preset="p", output_map="."), {"a": 1})
    assert caught.value is lost


async def test_the_stages_apply_in_order_and_stop_at_the_first_refusal() -> None:
    inner = PresetOutputStage(preset="inner", output_map="{x: .}")
    outer = PresetOutputStage(preset="outer", output_map="{y: .}")
    assert await run_output_stages([inner, outer], 1) == {"y": {"x": 1}}
    refusing = PresetOutputStage(preset="mid", output_schema={"type": "string"})
    never = PresetOutputStage(preset="never", output_map='error("ran")')
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stages([inner, refusing, never], 1)
    assert caught.value.preset == "mid"
    assert await run_output_stages([], {"a": 1}) == {"a": 1}


def test_the_error_keeps_its_preset_beside_the_message() -> None:
    error = PresetOutputError("preset 'p' output map failed", preset="p")
    assert error.preset == "p"
    assert str(error) == "preset 'p' output map failed"


async def test_a_value_too_deep_for_a_schema_that_refers_to_itself_is_the_presets_refusal() -> None:
    value: dict[str, Any] = {}
    for _ in range(250):
        value = {"next": value}
    linked = {"type": "object", "properties": {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}}}
    stage = PresetOutputStage(preset="p", output_schema=linked)
    with pytest.raises(PresetOutputError) as caught:
        await run_output_stage(stage, value)
    assert str(caught.value) == (
        "preset 'p' output does not match its output_schema: value nests too deeply to check against the schema"
    )


async def test_a_deep_mapped_value_meets_a_flat_schema_whole() -> None:
    deep = "reduce range(3000) as $i (0; [.])"
    mapped = await run_output_stage(
        PresetOutputStage(preset="p", output_map=deep, output_schema={"type": "array"}), None
    )
    assert isinstance(mapped, list)


async def test_a_tuple_is_checked_as_an_array() -> None:
    numbers = {"items": {"type": "integer"}}
    stage = PresetOutputStage(preset="p", output_schema={"type": "array", **numbers})
    assert await run_output_stage(stage, (1, 2)) == (1, 2)
    with pytest.raises(PresetOutputError, match=r"\$\.a\[0\]"):
        await run_output_stage(
            PresetOutputStage(preset="p", output_schema={"properties": {"a": numbers}}), {"a": ("x",)}
        )


async def test_the_map_composes_in_the_view_of_the_preset_s_owner_as_the_preset_stands(presets: StoredPresets) -> None:
    stage = PresetOutputStage(preset="p", output_map="whose")
    with provider_bound(OwnerViews(alice='def whose: "alice";', bob='def whose: "bob";')):
        assert await run_output_stage(stage, None) == "alice"
        presets.put("p", owner="bob")
        assert await run_output_stage(stage, None) == "bob"


async def test_a_map_of_a_preset_that_is_gone_refuses_the_result(presets: StoredPresets) -> None:
    presets.remove("p")
    with pytest.raises(PresetOutputError, match=r"^preset p does not exist \(deleted\)$") as caught:
        await run_output_stage(PresetOutputStage(preset="p", output_map="."), {"a": 1})
    assert caught.value.preset == "p"
    assert caught.value.__suppress_context__


async def test_a_library_that_does_not_build_fails_the_map_and_no_stage_without_one() -> None:
    with provider_bound(BrokenLibrary()):
        assert await run_output_stage(PresetOutputStage(preset="p", output_schema={"type": "object"}), {}) == {}
        with pytest.raises(PresetOutputError, match=r"^preset 'p' output map failed$"):
            await run_output_stage(PresetOutputStage(preset="p", output_map="."), {})
