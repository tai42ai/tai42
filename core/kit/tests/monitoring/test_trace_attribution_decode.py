"""Reading a record's run attribution (trace-level tags and metadata) back from the attributes the writer set."""

from __future__ import annotations

import pytest
from tai42_contract.monitoring import MonitoringError

from tai42_kit.monitoring.otel.attributes import decode_trace_metadata, decode_trace_tags


@pytest.mark.parametrize("value", ['{"channel": "sms"}', {"channel": "sms"}])
def test_trace_metadata_reads_as_text_or_decoded(value):
    assert decode_trace_metadata({"tai42.trace.metadata": value}) == {"channel": "sms"}


def test_a_record_without_trace_metadata_has_none():
    assert decode_trace_metadata({"tai42.metadata": '{"k": "v"}'}) is None


def test_undecodable_trace_metadata_raises_naming_the_attribute():
    with pytest.raises(MonitoringError, match=r"^undecodable tai42\.trace\.metadata attribute$"):
        decode_trace_metadata({"tai42.trace.metadata": '{"k": '})


@pytest.mark.parametrize("value", ["[1]", ["a"]])
def test_trace_metadata_that_is_no_object_raises_naming_the_attribute(value):
    with pytest.raises(MonitoringError, match=r"^malformed tai42\.trace\.metadata attribute$"):
        decode_trace_metadata({"tai42.trace.metadata": value})


@pytest.mark.parametrize("value", ['["route:a", "preset:p"]', ["route:a", "preset:p"]])
def test_trace_tags_read_as_text_or_decoded(value):
    assert decode_trace_tags({"tai42.trace.tags": value}) == ["route:a", "preset:p"]


def test_a_record_without_trace_tags_has_none():
    assert decode_trace_tags({}) == []


def test_undecodable_trace_tags_raise_naming_the_attribute():
    with pytest.raises(MonitoringError, match=r"^undecodable tai42\.trace\.tags attribute$"):
        decode_trace_tags({"tai42.trace.tags": '["a"'})


def test_trace_tags_that_are_no_list_raise_naming_the_attribute():
    with pytest.raises(MonitoringError, match=r"^malformed tai42\.trace\.tags attribute$"):
        decode_trace_tags({"tai42.trace.tags": '{"a": 1}'})
