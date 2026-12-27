"""The text of the trace export file, in pieces.

The pieces joined are ``json.dumps(map_trace(trace), default=str)``, encoded. The file is written as it is sent and
never held whole; a piece holds several spans, since handing over and sending each piece has its own cost.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from tai42_skeleton.routers.observability_views import map_trace

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tai42_contract.monitoring import MonitoringTrace

_ENCODER = json.JSONEncoder(default=str)
_SPANS_PER_PIECE = 16


def write_trace_export(trace: MonitoringTrace) -> Iterator[bytes]:
    """The file's head, its spans, and its tail."""
    view = map_trace(trace)
    spans = view.pop("spans")
    head = _ENCODER.encode(view).removesuffix("}")
    yield (head + _ENCODER.item_separator + '"spans"' + _ENCODER.key_separator + "[").encode()
    for start in range(0, len(spans), _SPANS_PER_PIECE):
        piece = _ENCODER.item_separator.join(_ENCODER.encode(span) for span in spans[start : start + _SPANS_PER_PIECE])
        yield (_ENCODER.item_separator + piece if start else piece).encode()
    yield b"]}"
