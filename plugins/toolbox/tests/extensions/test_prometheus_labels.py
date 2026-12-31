"""Tests for the labels a person gives the ``prometheus_metrics`` tool extension."""

import asyncio
import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import pytest
from fastmcp import Context
from fastmcp.tools import FunctionTool
from prometheus_client import REGISTRY, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from pydantic import BaseModel, Field
from tai42_contract.secrets import SecretValue
from tai42_kit.utils.data.json_schema_util import (
    JsonSchemaValidationError,
    check_json_schema,
    validate_against_json_schema,
)
from tai42_kit.utils.unset import UNSET

import tai42_toolbox.extensions.prometheus as prometheus_module
from tai42_toolbox._internal.extensions.prometheus_counters import prometheus_settings
from tai42_toolbox.extensions.prometheus import prometheus_metrics

from .conftest import FakeTools, capture_extensions

_KIND_READ = {"labels": {"kind": {"jq": ".kind"}}}


class _Sender(BaseModel):
    kind: str


def _tool(kind: str = "a") -> str:
    return kind


@pytest.fixture(autouse=True)
def _titled(bind_fake_app: Any) -> None:
    bind_fake_app(FakeTools(tool_title=lambda func: "Title"))


def _labels(name: str, **own: str) -> dict[str, str]:
    return {"title": "Title", "name": name, "runtime": prometheus_settings().prometheus_runtime, **own}


def _sample(metric: str, labels: dict[str, str]) -> float | None:
    return REGISTRY.get_sample_value(f"{prometheus_settings().prometheus_metrics_namespace}_{metric}", labels)


def _call_labels(name: str) -> list[dict[str, str]]:
    """The labels of every series of the call count of the tool ``name``, beside the three every one has."""
    sample = f"{prometheus_settings().prometheus_metrics_namespace}_tool_call_count_total"
    return [
        {key: value for key, value in found.labels.items() if key not in ("title", "name", "runtime")}
        for metric in REGISTRY.collect()
        for found in metric.samples
        if found.name == sample and found.labels["name"] == name
    ]


def test_every_metric_carries_a_fixed_label_and_one_read_from_the_call():
    config = {"labels": {"area": "north", "kind": {"jq": ".sender.kind"}}}

    def tool(sender: dict) -> str:
        return sender["kind"]

    assert asyncio.run(prometheus_metrics(tool, "labelled", "desc", config=config)(sender={"kind": "a"})) == "a"

    labels = _labels("labelled", area="north", kind="a")
    assert _sample("tool_call_count_total", labels) == 1.0
    assert _sample("tool_run_time_seconds_count", labels) == 1.0
    assert _sample("tool_error_count_total", labels) is None


def test_a_failed_call_carries_the_labels():
    def tool(kind: str) -> str:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        asyncio.run(prometheus_metrics(tool, "labelled_failure", "desc", config=_KIND_READ)(kind="a"))

    labels = _labels("labelled_failure", kind="a")
    assert _sample("tool_call_count_total", labels) == 1.0
    assert _sample("tool_error_count_total", labels) == 1.0
    assert _sample("tool_run_time_seconds_count", labels) == 1.0


def test_a_text_that_looks_like_a_program_is_a_fixed_text():
    asyncio.run(prometheus_metrics(_tool, "fixed_text", "desc", config={"labels": {"kind": ".kind"}})("a"))
    assert _call_labels("fixed_text") == [{"kind": ".kind"}]


@pytest.mark.parametrize(
    ("value", "text"), [(7, "7"), (True, "true"), (1.5, "1.5"), ({"b": [1, "é"]}, '{"b": [1, "é"]}'), ("", "")]
)
def test_a_value_that_is_no_text_is_written_as_json(value: Any, text: str):
    def tool(kind: Any) -> None:
        return None

    name = f"json_{type(value).__name__}"
    asyncio.run(prometheus_metrics(tool, name, "desc", config=_KIND_READ)(kind=value))
    assert _call_labels(name) == [{"kind": text}]


def test_a_value_is_read_from_a_model_and_beside_what_the_server_injects():
    def tool(sender: _Sender, ctx: Context) -> str:
        return sender.kind

    wrapped = prometheus_metrics(tool, "model_argument", "desc", config={"labels": {"kind": {"jq": ".sender.kind"}}})
    asyncio.run(wrapped(sender=_Sender(kind="a"), ctx=object()))
    assert _call_labels("model_argument") == [{"kind": "a"}]


def test_an_argument_left_to_its_default_is_read():
    asyncio.run(prometheus_metrics(_tool, "default_argument", "desc", config=_KIND_READ)())
    assert _call_labels("default_argument") == [{"kind": "a"}]


def test_an_argument_is_read_under_the_name_a_caller_gives_it():
    def tool(from_: Annotated[str, Field(alias="from")]) -> str:
        return from_

    wrapped = prometheus_metrics(tool, "aliased_argument", "desc", config={"labels": {"kind": {"jq": ".from"}}})
    asyncio.run(wrapped(from_="a"))
    assert _call_labels("aliased_argument") == [{"kind": "a"}]


def test_an_argument_the_caller_left_out_of_a_built_signature_is_empty():
    def tool(kind: Any = UNSET) -> None:
        return None

    asyncio.run(prometheus_metrics(tool, "left_out", "desc", config=_KIND_READ)())
    assert _call_labels("left_out") == [{"kind": ""}]


def test_a_marked_secret_stays_masked():
    asyncio.run(prometheus_metrics(_tool, "marked_secret", "desc", config=_KIND_READ)(SecretValue("s")))
    assert _call_labels("marked_secret") == [{"kind": "[secret]"}]


@pytest.mark.parametrize("program", [".missing", "empty", ".kind.deeper", "not a program ("])
def test_a_value_that_cannot_be_read_is_empty_and_said_and_the_call_counts(
    program: str, caplog: pytest.LogCaptureFixture
):
    name = f"unread_{len(program)}"
    wrapped = prometheus_metrics(_tool, name, "desc", config={"labels": {"kind": {"jq": program}, "area": "north"}})
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(wrapped("a")) == "a"

    assert _call_labels(name) == [{"kind": "", "area": "north"}]
    [record] = [record for record in caplog.records if record.name.startswith("tai42_toolbox")]
    assert "'kind'" in record.getMessage()
    assert name in record.getMessage()


@pytest.mark.parametrize("key", ["", "a-b", "1a", "a b", "é", "a\n", "__a", "le", "title", "name", "runtime"])
def test_a_key_that_can_be_no_label_is_refused_by_name_where_the_settings_are_bound(key: str):
    with pytest.raises(ValueError, match="label") as refusal:
        prometheus_metrics(_tool, "refused", "desc", config={"labels": {"kind": "a", key: "b"}})
    assert repr(key) in str(refusal.value)


def test_the_declared_settings_take_a_text_or_a_program_under_any_key():
    schema = capture_extensions(prometheus_module).config_schemas["prometheus_metrics"]
    assert schema is not None
    check_json_schema(schema)
    for config in ({}, {"labels": {}}, {"labels": {"a": "text", "b": {"jq": ".x"}}}):
        validate_against_json_schema(config, schema)
    for config in ({"other": 1}, {"labels": {"a": 1}}, {"labels": {"a": {}}}, {"labels": {"a": {"jq": ".", "x": 1}}}):
        with pytest.raises(JsonSchemaValidationError):
            validate_against_json_schema(config, schema)


def test_no_labels_leave_the_signature_and_the_series_as_without_settings():
    bare = prometheus_metrics(_tool, "no_labels", "desc")
    empty = prometheus_metrics(_tool, "no_labels", "desc", config={"labels": {}})
    asyncio.run(bare("a"))
    asyncio.run(empty("a"))
    assert _call_labels("no_labels") == [{}]
    assert _sample("tool_call_count_total", _labels("no_labels")) == 2.0
    labelled = prometheus_metrics(_tool, "no_labels", "desc", config=_KIND_READ)
    assert FunctionTool.from_function(labelled).parameters == FunctionTool.from_function(bare).parameters


def test_tools_of_different_labels_share_one_metric_in_the_scrape():
    for name, config in (
        ("shared_none", None),
        ("shared_kind", _KIND_READ),
        ("shared_two", {"labels": {"kind": "b", "area": "north"}}),
    ):
        asyncio.run(prometheus_metrics(_tool, name, "desc", config=config)("a"))

    text = generate_latest(REGISTRY).decode()
    family = f"{prometheus_settings().prometheus_metrics_namespace}_tool_call_count"
    assert text.count(f"# TYPE {family}_total ") == 1
    [counts] = [metric for metric in text_string_to_metric_families(text) if metric.name == family]
    found = {sample.labels["name"]: sample.labels for sample in counts.samples if sample.name == f"{family}_total"}
    assert found["shared_none"] == _labels("shared_none")
    assert found["shared_kind"] == _labels("shared_kind", kind="a")
    assert found["shared_two"] == _labels("shared_two", kind="b", area="north")


def test_a_labelled_tool_counts_on_after_the_package_is_imported_again(monkeypatch: pytest.MonkeyPatch):
    before_import = prometheus_metrics(_tool, "labelled_again", "desc", config=_KIND_READ)
    asyncio.run(before_import("a"))

    for name in [name for name in sys.modules if name.split(".")[0] == "tai42_toolbox"]:
        monkeypatch.delitem(sys.modules, name)
    again = importlib.import_module("tai42_toolbox.extensions.prometheus")
    assert again is not prometheus_module
    asyncio.run(again.prometheus_metrics(_tool, "labelled_again", "desc", config=_KIND_READ)("a"))
    asyncio.run(before_import("a"))

    assert _sample("tool_call_count_total", _labels("labelled_again", kind="a")) == 3.0


_WORKER = """
from tai42_toolbox._internal.extensions.prometheus_counters import record_tool_metrics

record_tool_metrics("Title", "plain", success=True, duration=0.2)
record_tool_metrics("Title", "labelled", success=False, duration=0.2, labels={"kind": "a"})
"""

_SCRAPE = """
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.multiprocess import MultiProcessCollector

registry = CollectorRegistry()
MultiProcessCollector(registry)
print(generate_latest(registry).decode())
"""


@pytest.fixture
def shared_dir_env(tmp_path: Path) -> dict[str, str]:
    return {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}


def test_two_worker_processes_add_up_in_one_scrape_of_the_shared_directory(shared_dir_env: dict[str, str]):
    def run(program: str) -> str:
        done = subprocess.run(
            [sys.executable, "-c", program], env=shared_dir_env, capture_output=True, text=True, check=True
        )
        return done.stdout

    run(_WORKER)
    run(_WORKER)
    text = run(_SCRAPE)

    family = f"{prometheus_settings().prometheus_metrics_namespace}_tool_call_count"
    assert text.count(f"# TYPE {family}_total ") == 1
    [counts] = [metric for metric in text_string_to_metric_families(text) if metric.name == family]
    assert {sample.labels["name"]: (sample.labels, sample.value) for sample in counts.samples} == {
        "plain": (_labels("plain"), 2.0),
        "labelled": (_labels("labelled", kind="a"), 2.0),
    }
