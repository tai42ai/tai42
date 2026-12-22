"""The reading of a recorded value: the inverse of the encoder and of the writer's metadata attributes."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.monitoring import STEP_ROLE_METADATA_KEY, TIMING_METADATA_KEY, MonitoringError

from tai42_kit.monitoring.decode import decode_payload, decode_producer_metadata, producer_metadata_from_decoded
from tai42_kit.monitoring.encode import encode_payload


@pytest.mark.parametrize("value", [{"a": [1, "x"]}, "hello", '{"a": 1}', [1, 2], 3, None, True])
def test_an_encoded_value_decodes_to_itself(value: Any):
    assert decode_payload(encode_payload(value)) == value


@pytest.mark.parametrize(("raw", "decoded"), [("hello", "hello"), ({"a": 1}, {"a": 1}), (None, None)])
def test_text_that_is_not_json_and_a_decoded_value_are_kept(raw: Any, decoded: Any):
    assert decode_payload(raw) == decoded


def test_producer_metadata_is_the_metadata_object_plus_the_promoted_keys():
    attributes = {
        "tai42.metadata": encode_payload({"k": "v"}),
        STEP_ROLE_METADATA_KEY: encode_payload("tool-call"),
        TIMING_METADATA_KEY: encode_payload({"ms": 3}),
        "other": "x",
    }
    assert decode_producer_metadata(attributes, "o") == {
        "k": "v",
        STEP_ROLE_METADATA_KEY: "tool-call",
        TIMING_METADATA_KEY: {"ms": 3},
    }


@pytest.mark.parametrize("value", ["42", "true", "null", "plain"])
def test_a_promoted_string_decodes_to_that_string(value: str):
    assert decode_producer_metadata({TIMING_METADATA_KEY: encode_payload(value)}, "o") == {TIMING_METADATA_KEY: value}


def test_producer_metadata_from_values_decoded_once_takes_them_as_they_are():
    values = {"tai42.metadata": {"k": 1}, TIMING_METADATA_KEY: "42", "other": "x"}
    assert producer_metadata_from_decoded(values, "o") == {"k": 1, TIMING_METADATA_KEY: "42"}


@pytest.mark.parametrize("attributes", [{}, {"other": "x"}])
def test_a_record_without_producer_metadata_has_none(attributes: dict[str, Any]):
    assert decode_producer_metadata(attributes, "o") is None
    assert producer_metadata_from_decoded(attributes, "o") is None


def test_a_cut_metadata_object_is_refused():
    with pytest.raises(MonitoringError, match=r"undecodable tai42\.metadata attribute on observation o"):
        decode_producer_metadata({"tai42.metadata": '{"k": "vvvv'}, "o")
    with pytest.raises(MonitoringError, match=r"undecodable tai42\.metadata attribute on observation o"):
        producer_metadata_from_decoded({"tai42.metadata": '{"k": "vvvv'}, "o")


def test_a_promoted_attribute_that_is_no_json_text_is_refused():
    with pytest.raises(MonitoringError, match=r"undecodable tai42\.timing attribute on observation o"):
        decode_producer_metadata({TIMING_METADATA_KEY: "absent"}, "o")


@pytest.mark.parametrize("value", ["[1]", '"text"'])
def test_a_metadata_attribute_that_is_no_object_is_refused(value: str):
    with pytest.raises(MonitoringError, match=r"malformed tai42\.metadata attribute on observation o"):
        decode_producer_metadata({"tai42.metadata": value}, "o")


@pytest.mark.parametrize("value", [[1], 3])
def test_a_decoded_metadata_value_that_is_no_object_is_refused(value: Any):
    with pytest.raises(MonitoringError, match=r"malformed tai42\.metadata attribute on observation o"):
        producer_metadata_from_decoded({"tai42.metadata": value}, "o")
