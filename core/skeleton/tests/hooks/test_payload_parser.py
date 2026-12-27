"""``parse_any_payload`` across content types: query merge, JSON object + non-
object, XML, form, raw text/binary fallback, and the malformed-body raises.
"""

from __future__ import annotations

import base64

import pytest
from starlette.requests import Request

from tai42_skeleton.hooks.payload_parser import parse_any_payload

from .._http_requests import http_request
from ._multipart_bodies import FIELD_PART, MULTIPART_CONTENT_TYPE, MULTIPART_WITH_FILE, multipart_body


def _request(body: bytes = b"", content_type: str | None = None, query: str = "") -> Request:
    headers = {} if content_type is None else {"content-type": content_type}
    return http_request("POST", "/webhook", body=body, query=query, headers=headers)


async def test_query_params_are_merged():
    data = await parse_any_payload(_request(query="a=1&b=two"))
    assert data == {"a": "1", "b": "two"}


async def test_json_object_body():
    data = await parse_any_payload(_request(body=b'{"order": 7, "ok": true}', content_type="application/json"))
    assert data == {"order": 7, "ok": True}


async def test_json_non_object_carried_under_body():
    data = await parse_any_payload(_request(body=b"[1, 2, 3]", content_type="application/json"))
    assert data == {"body": [1, 2, 3]}


async def test_malformed_json_raises():
    with pytest.raises(ValueError, match="malformed JSON"):
        await parse_any_payload(_request(body=b"{not json", content_type="application/json"))


async def test_xml_body_parsed_to_dict():
    data = await parse_any_payload(_request(body=b"<root><a>1</a></root>", content_type="application/xml"))
    assert data == {"root": {"a": "1"}}


async def test_xml_empty_body_is_skipped():
    data = await parse_any_payload(_request(body=b"", content_type="text/xml"))
    assert data == {}


async def test_malformed_xml_raises():
    with pytest.raises(ValueError, match="malformed XML"):
        await parse_any_payload(_request(body=b"<root>", content_type="application/xml"))


async def test_billion_laughs_xml_rejected_not_expanded():
    # A crafted internal-entity ("billion laughs") body must be rejected, never
    # expanded unbounded — entity resolution is disabled in the parser.
    bomb = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE lolz [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
        b"<lolz>&lol3;</lolz>"
    )
    with pytest.raises(ValueError, match="malformed XML"):
        await parse_any_payload(_request(body=bomb, content_type="application/xml"))


async def test_form_urlencoded_body():
    data = await parse_any_payload(_request(body=b"a=1&b=2", content_type="application/x-www-form-urlencoded"))
    assert data == {"a": "1", "b": "2"}


async def test_a_field_repeated_in_a_form_is_the_list_of_its_values():
    data = await parse_any_payload(
        _request(body=b"tag=a&name=x&tag=b", content_type="application/x-www-form-urlencoded")
    )
    assert data == {"tag": ["a", "b"], "name": "x"}


async def test_a_field_repeated_in_the_address_is_the_list_of_its_values():
    data = await parse_any_payload(_request(query="tag=a&name=x&tag=b&tag=a"))
    assert data == {"tag": ["a", "b", "a"], "name": "x"}


async def test_a_form_field_takes_the_place_of_the_address_field_of_its_name():
    data = await parse_any_payload(
        _request(body=b"tag=c", content_type="application/x-www-form-urlencoded", query="tag=a&tag=b")
    )
    assert data == {"tag": "c"}


async def test_multipart_plain_fields_are_carried():
    data = await parse_any_payload(_request(body=multipart_body(FIELD_PART), content_type=MULTIPART_CONTENT_TYPE))
    assert data == {"note": "hello"}


async def test_a_multipart_file_part_is_rejected_by_name():
    with pytest.raises(ValueError, match="file parts are not supported: doc"):
        await parse_any_payload(_request(body=MULTIPART_WITH_FILE, content_type=MULTIPART_CONTENT_TYPE))


async def test_malformed_form_raises():
    with pytest.raises(ValueError, match="malformed form"):
        await parse_any_payload(
            _request(
                body=b"garbage-not-multipart",
                content_type=MULTIPART_CONTENT_TYPE,
            )
        )


@pytest.mark.parametrize(
    "content_type",
    [
        "application/cloudevents+json",
        "application/cloudevents+json; charset=utf-8",
        "Application/Problem+JSON ;charset=utf-8",
        "text/json",
    ],
)
async def test_a_body_of_any_json_type_is_read_as_json(content_type: str):
    assert await parse_any_payload(_request(body=b'{"type": "x"}', content_type=content_type)) == {"type": "x"}
    with pytest.raises(ValueError, match="malformed JSON"):
        await parse_any_payload(_request(body=b"{not json", content_type=content_type))


@pytest.mark.parametrize(
    "named",
    [
        "a+json",
        "application/json",
        "application/xml",
        "text/xml",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    ],
)
async def test_a_type_named_only_in_a_parameter_does_not_decide_how_the_body_is_read(named: str):
    data = await parse_any_payload(_request(body=b"hello", content_type=f'text/plain; note="{named}"'))
    assert data == {"raw_body": "hello"}


async def test_a_type_whose_name_only_starts_as_xml_is_carried_raw():
    data = await parse_any_payload(_request(body=b"<!ELEMENT a (b)>", content_type="application/xml-dtd"))
    assert data == {"raw_body": "<!ELEMENT a (b)>"}


@pytest.mark.parametrize("content_type", ["Text/XML; charset=utf-8", "application/xml ;charset=utf-8"])
async def test_an_xml_type_with_a_parameter_is_read_as_xml(content_type: str):
    assert await parse_any_payload(_request(body=b"<a>1</a>", content_type=content_type)) == {"a": "1"}


@pytest.mark.parametrize("content_type", ["application/jsonl", "application/json-seq", "application/x-ndjson"])
async def test_a_body_of_several_json_records_is_carried_raw(content_type: str):
    data = await parse_any_payload(_request(body=b'{"a":1}\n{"a":2}\n', content_type=content_type))
    assert data == {"raw_body": '{"a":1}\n{"a":2}\n'}


async def test_raw_text_fallback():
    data = await parse_any_payload(_request(body=b"hello world"))
    assert data == {"raw_body": "hello world"}


async def test_raw_binary_fallback_is_base64():
    body = b"\xff\xfe\x00\x01"
    data = await parse_any_payload(_request(body=body))
    assert data == {"raw_body_base64": base64.b64encode(body).decode("ascii")}


async def test_empty_unknown_body_yields_nothing():
    data = await parse_any_payload(_request(body=b""))
    assert data == {}
