"""The exact reader of a JSON text, at meteorjson's speed.

``platform_json_loads`` returns exactly what ``json.loads`` returns for every input:
it parses with meteorjson and sends to ``json.loads`` every input meteorjson would read
differently. meteorjson turns an integer outside ``[-2**63, 2**64 - 1]`` into a float
with no error, and every such integer has at least 19 digits, so an input holding
a run of 19 or more digits is parsed by ``json.loads``; an input meteorjson refuses
(``NaN``, ``1e400``, a lone surrogate escape, nesting deeper than 1024) is parsed by
``json.loads`` too, which returns its value or raises its own error.
"""

import json
from typing import Any

import meteorjson

from tai42_kit.utils.json_bytes import may_hold_wide_int


def platform_json_loads(data: str | bytes) -> Any:
    """Parse one JSON text exactly as ``json.loads`` does."""
    raw = data.encode("utf-8", "surrogatepass") if isinstance(data, str) else data
    if may_hold_wide_int(raw):
        return json.loads(data)
    try:
        return meteorjson.loads(data)
    except meteorjson.JSONDecodeError:
        return json.loads(data)
