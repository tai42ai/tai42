"""Every value written as JSON text the platform's readers take back, and every refusal a ``TypeError``."""

import json
import math
import subprocess
import sys

import pytest

from tai42_kit.utils.json_bytes import json_bytes, nested_past

_NESTED = """
{write}
for zeros in range(200, 340, 2):
    for _ in range(10):
        value = 0
        for _ in range(200):
            value = [value]
        write([0] * zeros + [value])
"""

_REDIS_WRITE = """
from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
from tai42_kit.llm.checkpoint.redis_codec import RedisFaithfulCodec
codec, serializer = RedisFaithfulCodec(None), FaithfulRedisSerializer()
def write(value):
    codec.dumps_typed(serializer, value)
"""


@pytest.mark.parametrize(
    "write",
    [
        "from tai42_kit.utils.json_bytes import json_bytes as write",
        "from tai42_kit.monitoring.encode import encode_payload as write",
        "from tai42_kit.utils.data.jq_util import _envelope_text as write",
        _REDIS_WRITE,
    ],
    ids=["json_bytes", "trace", "jq", "redis_checkpoint"],
)
def test_a_deep_list_behind_many_numbers_leaves_the_process_alive(write):
    done = subprocess.run(
        [sys.executable, "-c", _NESTED.format(write=write)], capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stderr) == (0, "")


def test_the_text_is_compact_utf_8():
    assert json_bytes({"a": [1, 2.5, None, True], 3: "é"}) == '{"a":[1,2.5,null,true],"3":"é"}'.encode()


def test_a_non_finite_float_is_null_and_its_name_in_a_text_is_kept():
    value = {"NaN": "Infinity", "n": [math.nan, math.inf, -math.inf], "wide": "1" * 25}
    assert json.loads(json_bytes(value)) == {"NaN": "Infinity", "n": [None, None, None], "wide": "1" * 25}


@pytest.mark.parametrize("number", [-(2**63), 2**64 - 1])
def test_a_64_bit_integer_is_written(number):
    assert json_bytes([number]) == f"[{number}]".encode()


@pytest.mark.parametrize("number", [-(2**63) - 1, 2**64])
def test_a_wider_integer_is_refused_unless_any_is_taken(number):
    with pytest.raises(TypeError, match="exceeds the 64-bit range"):
        json_bytes([number])
    assert json_bytes([number, math.nan], any_int=True) == f"[{number},null]".encode()


def _own_failure(_value):
    raise ValueError("own")


def _cycle():
    value = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (["\ud800"], "surrogates not allowed"),
        (_cycle(), "Circular reference detected"),
        ([object()], "own"),
        ({(1, 2): 1}, "keys must be str"),
    ],
    ids=["surrogate", "cycle", "default_raises", "key"],
)
def test_every_refusal_is_a_type_error(value, text):
    with pytest.raises(TypeError, match=text):
        json_bytes(value, default=_own_failure)


@pytest.mark.parametrize(
    ("text", "depth"),
    [
        ("1", 0),
        ("[]", 1),
        ("{}", 1),
        ('[[],{},{"a":[]},[1]]', 3),
        ('{"a":[1,{"b":2}],"c":[]}', 3),
        ('[ [ 1 , { "a" : [ ] } ]\n, { } ]', 4),
        ('["[[[{{{",[1]]', 2),
        ('{"]}[[":"}}]]"}', 1),
        (r'["\"[[[",[1]]', 2),
        (r'["\\",[[1]],"\\"]', 3),
        (r'["\\\"[[[","\\\\",[1]]', 2),
        (r'["\n\u005b[[",{"\\":[1]}]', 3),
    ],
    ids=[
        "number",
        "empty_list",
        "empty_object",
        "empties_inside",
        "mixed",
        "spaced",
        "brackets_in_a_string",
        "brackets_in_a_key",
        "escaped_quote",
        "closing_backslash",
        "backslash_then_quote",
        "other_escapes",
    ],
)
def test_nested_past_answers_both_sides_of_the_depth(text, depth):
    json.loads(text)
    assert [nested_past(text.encode(), levels) for levels in range(depth + 3)] == [
        levels < depth for levels in range(depth + 3)
    ]
