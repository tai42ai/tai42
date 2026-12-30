"""Client-input validators and the id token's claims (pure unit tests)."""

from __future__ import annotations

import base64
import json

import pytest

from tai42_skeleton.connectors.service.connection_service.complete import _id_token_claims
from tai42_skeleton.connectors.service.connection_service.validation import (
    MissingWayFieldError,
    UnknownWayFieldError,
    _validate_return_url,
    _validate_sub_services,
    resolve_way,
    validate_fields,
)

from ..conftest import make_form_stdio_descriptor, make_oauth_descriptor
from .conftest import two_way_descriptor


def test_validate_return_url_accepts_path():
    assert _validate_return_url("/connections?x=1") == "/connections?x=1"


@pytest.mark.parametrize("bad", ["//evil.com", "http://x", "no-slash", "/\nbad"])
def test_validate_return_url_rejects_bad(bad):
    with pytest.raises(ValueError, match="same-origin path"):
        _validate_return_url(bad)


def test_validate_sub_services_unknown_raises():
    with pytest.raises(ValueError, match="unknown sub-services"):
        _validate_sub_services(make_oauth_descriptor(), ["bogus"])


def test_resolve_way_takes_the_named_way():
    assert resolve_way(two_way_descriptor(), "token").id == "token"


def test_resolve_way_refuses_a_way_the_connector_does_not_declare():
    with pytest.raises(ValueError, match=r"^nope is not a way of connector acme$"):
        resolve_way(two_way_descriptor(), "nope")


def test_validate_fields_refuses_a_key_the_way_does_not_declare():
    way = make_form_stdio_descriptor().ways[0]
    with pytest.raises(UnknownWayFieldError, match=r"^nope is not a field of way key$") as refused:
        validate_fields(way, {"api_key": "k", "nope": "x"})
    assert (refused.value.key, refused.value.way) == ("nope", "key")


def test_validate_fields_refuses_a_missing_required_field():
    way = make_form_stdio_descriptor().ways[0]
    with pytest.raises(MissingWayFieldError, match=r"^api_key is required$") as refused:
        validate_fields(way, {})
    assert (refused.value.key, refused.value.way) == ("api_key", "key")


def test_validate_fields_refuses_any_field_on_an_oauth_way():
    way = make_oauth_descriptor().ways[0]
    with pytest.raises(ValueError, match="api_key is not a field of way signin"):
        validate_fields(way, {"api_key": "k"})


def test_validate_fields_answers_the_values_of_a_way_whole():
    assert validate_fields(make_form_stdio_descriptor().ways[0], {"api_key": "k"}) == {"api_key": "k"}


def test_validate_fields_counts_an_empty_required_value_as_missing():
    with pytest.raises(MissingWayFieldError, match=r"^api_key is required$"):
        validate_fields(make_form_stdio_descriptor().ways[0], {"api_key": ""})


def _id_token(payload: str) -> dict[str, str]:
    return {"id_token": f"header.{payload}.signature"}


def test_id_token_claims_are_the_token_s_payload():
    claims = {"sub": "u-1", "email": "u@x.test"}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    assert _id_token_claims(_id_token(payload)) == claims


@pytest.mark.parametrize("answer", [{}, {"id_token": "only.two"}, _id_token("!!!notb64json!!!")])
def test_an_answer_with_no_readable_id_token_names_no_account(answer):
    assert _id_token_claims(answer) == {}
