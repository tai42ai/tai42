"""Reading a record's producer metadata back from the attributes the writer set."""

from __future__ import annotations

import pytest
from tai42_contract.monitoring import MonitoringError

from tai42_kit.monitoring.otel.attributes import decode_producer_metadata


def test_the_encoded_object_and_the_promoted_keys_read_back_together():
    attributes = {
        "tai42.metadata": '{"k": "v"}',
        "tai42.step_role": "tool-call",
        "tai42.timing": "absent",
        "gen_ai.tool.name": "echo",
    }
    assert decode_producer_metadata(attributes) == {"k": "v", "tai42.step_role": "tool-call", "tai42.timing": "absent"}


def test_an_already_decoded_object_reads_as_it_is():
    assert decode_producer_metadata({"tai42.metadata": {"k": 1}}) == {"k": 1}


def test_promoted_keys_alone_read_back():
    assert decode_producer_metadata({"tai42.step_role": "grouping"}) == {"tai42.step_role": "grouping"}


@pytest.mark.parametrize("attributes", [{}, {"gen_ai.tool.name": "echo"}, {"tai42.metadata": None}])
def test_a_record_without_producer_metadata_has_none(attributes):
    assert decode_producer_metadata(attributes) is None


def test_an_undecodable_value_raises_naming_the_attribute():
    with pytest.raises(MonitoringError, match=r"^undecodable tai42\.metadata attribute$"):
        decode_producer_metadata({"tai42.metadata": '{"k": "vvvv'})


@pytest.mark.parametrize("value", ["[1]", [1], 3])
def test_a_value_that_is_no_object_raises_naming_the_attribute(value):
    with pytest.raises(MonitoringError, match=r"^malformed tai42\.metadata attribute$"):
        decode_producer_metadata({"tai42.metadata": value})
