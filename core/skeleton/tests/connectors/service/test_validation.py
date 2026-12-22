"""Client-input validators and account-identity extraction (pure unit tests)."""

from __future__ import annotations

import pytest

from tai42_skeleton.connectors.service.connection_service.complete import _extract_account_identity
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


def test_resolve_way_takes_the_one_way_when_none_is_named():
    assert resolve_way(make_form_stdio_descriptor(), None).id == "key"


def test_resolve_way_takes_the_named_way():
    assert resolve_way(two_way_descriptor(), "token").id == "token"


def test_resolve_way_refuses_a_way_the_connector_does_not_declare():
    with pytest.raises(ValueError, match="connector acme declares no way nope"):
        resolve_way(two_way_descriptor(), "nope")


def test_resolve_way_refuses_no_way_named_where_several_are_declared():
    with pytest.raises(ValueError, match=r"connector acme declares 2 ways; name one in way: signin \(Sign in\), token"):
        resolve_way(two_way_descriptor(), None)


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


def test_validate_fields_accepts_the_way_whole():
    validate_fields(make_form_stdio_descriptor().ways[0], {"api_key": "k"})


def test_extract_account_identity_none_without_id_token():
    assert _extract_account_identity({}) is None


def test_extract_account_identity_from_id_token():
    import base64
    import json

    claims = base64.urlsafe_b64encode(json.dumps({"email": "u@x.test"}).encode()).rstrip(b"=").decode()
    id_token = f"header.{claims}.sig"
    assert _extract_account_identity({"id_token": id_token}) == "u@x.test"


def test_extract_account_identity_wrong_part_count():
    assert _extract_account_identity({"id_token": "only.two"}) is None


def test_extract_account_identity_bad_payload():
    assert _extract_account_identity({"id_token": "h.!!!notb64json!!!.s"}) is None
