"""The reading of a recorded value: the inverse of ``encode_payload`` and of the writer's attributes.

The writer's attributes are its producer metadata and its run attribution (metadata and tags).

Every reader of the writer's records decodes through here, whatever backend stores them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import meteorjson
from tai42_contract.monitoring import PROMOTED_METADATA_KEYS, MonitoringError

from tai42_kit.monitoring.otel.attributes import METADATA, TRACE_METADATA, TRACE_TAGS

__all__ = [
    "decode_payload",
    "decode_producer_metadata",
    "decode_trace_metadata",
    "decode_trace_tags",
    "producer_metadata_from_decoded",
]


def decode_payload(value: Any) -> Any:
    """A recorded input or output as its producer gave it: JSON text parsed, any other value kept as it is.

    A backend may hold records another producer wrote, so a string that is not JSON is that value itself.
    """
    if not isinstance(value, str):
        return value
    try:
        return meteorjson.loads(value)
    except meteorjson.JSONDecodeError:
        return value


def decode_producer_metadata(attributes: Mapping[str, Any], record_id: str) -> dict[str, Any] | None:
    """The record's producer metadata from its attributes as the writer wrote them, by the writer's names.

    Each metadata attribute is JSON text; one that does not decode raises ``MonitoringError``.
    """
    decoded: dict[str, Any] = {}
    for key in (METADATA, *PROMOTED_METADATA_KEYS):
        if key in attributes:
            try:
                decoded[key] = meteorjson.loads(attributes[key])
            except meteorjson.JSONDecodeError as exc:
                raise MonitoringError(f"undecodable {key} attribute on observation {record_id}") from exc
    if METADATA in decoded and not isinstance(decoded[METADATA], Mapping):
        raise MonitoringError(f"malformed {METADATA} attribute on observation {record_id}")
    return producer_metadata_from_decoded(decoded, record_id)


def producer_metadata_from_decoded(values: Mapping[str, Any], record_id: str) -> dict[str, Any] | None:
    """The record's producer metadata from its metadata attributes each decoded once, by the writer's names.

    Its ``tai42.metadata`` object plus the promoted keys; ``None`` when the record carries none. A ``tai42.metadata``
    still text did not decode, and one that is no object is malformed: each raises ``MonitoringError``.
    """
    producer: dict[str, Any] = {}
    obj = values.get(METADATA)
    if isinstance(obj, str):
        raise MonitoringError(f"undecodable {METADATA} attribute on observation {record_id}")
    if obj is not None:
        if not isinstance(obj, Mapping):
            raise MonitoringError(f"malformed {METADATA} attribute on observation {record_id}")
        producer.update(obj)
    for key in PROMOTED_METADATA_KEYS:
        if key in values:
            producer[key] = values[key]
    return producer or None


def _decoded_attribute(value: Any, name: str) -> Any:
    """An attribute value as JSON text decoded; a value a backend already decoded, as it is."""
    if not isinstance(value, str):
        return value
    try:
        return meteorjson.loads(value)
    except meteorjson.JSONDecodeError as exc:
        raise MonitoringError(f"undecodable {name} attribute") from exc


def decode_trace_metadata(attributes: Mapping[str, Any]) -> dict[str, Any] | None:
    """The run's attribution metadata a record carries: the ``tai42.trace.metadata`` object.

    Read as JSON text or as the object a backend already decoded; ``None`` when absent. A value that does not
    decode, or decodes to anything but an object, raises ``MonitoringError``.
    """
    value = attributes.get(TRACE_METADATA)
    if value is None:
        return None
    metadata = _decoded_attribute(value, TRACE_METADATA)
    if not isinstance(metadata, Mapping):
        raise MonitoringError(f"malformed {TRACE_METADATA} attribute")
    return dict(metadata)


def decode_trace_tags(attributes: Mapping[str, Any]) -> list[str]:
    """The run's attribution tags a record carries: the ``tai42.trace.tags`` list; ``[]`` when absent.

    A value that does not decode, or decodes to anything but a list, raises ``MonitoringError``.
    """
    value = attributes.get(TRACE_TAGS)
    if value is None:
        return []
    tags = _decoded_attribute(value, TRACE_TAGS)
    if not isinstance(tags, list):
        raise MonitoringError(f"malformed {TRACE_TAGS} attribute")
    return tags
