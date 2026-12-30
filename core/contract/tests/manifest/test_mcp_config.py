"""Validator tests for the manifest ``MCPConfig`` — value normalization, the
exactly-one-transport rule and the header value rule."""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest
from pydantic import BaseModel, ValidationError

from tai42_contract.manifest import Manifest, MCPConfig, TaiMCPConfig, ToolsConfig, clean_header_value

# === manifest — MCPConfig ===================================================


# -- normalize_dict_values (before) ------------------------------------------


def test_mcpconfig_dict_none_becomes_empty():
    cfg = MCPConfig(command="run", env=cast("dict[str, str]", None))
    assert cfg.env == {}


def test_mcpconfig_dict_stringifies_values():
    # Intentionally passes non-str values; the validator stringifies them.
    cfg = MCPConfig(command="run", env=cast("dict[str, str]", {"A": 1, "B": 2}))
    assert cfg.env == {"A": "1", "B": "2"}


@pytest.mark.parametrize(("given", "sent"), [(True, "true"), (False, "false")])
def test_an_unquoted_boolean_reaches_the_server_as_true_or_false(given: bool, sent: str):
    assert MCPConfig.model_validate({"command": "run", "env": {"DEBUG": given}}).env == {"DEBUG": sent}
    assert MCPConfig.model_validate({"url": "https://x", "headers": {"X-Debug": given}}).headers == {"X-Debug": sent}


@pytest.mark.parametrize("nested", [{"level": "k3y"}, ["k3y"], {"k3y"}, b"k3y"])
@pytest.mark.parametrize(("field", "address"), [("env", {"command": "run"}), ("headers", {"url": "https://x"})])
def test_a_nested_value_is_refused_by_its_key_and_never_shown(field: str, address: dict[str, str], nested: object):
    row = {"title": "srv", "config": {**address, field: {"X-Level": nested}}}
    with pytest.raises(
        ValidationError, match="value for key 'X-Level' must be a text, a number, a boolean or a date"
    ) as refusal:
        TaiMCPConfig.model_validate(row)
    assert "k3y" not in str(refusal.value)


def test_a_date_is_carried_as_its_text():
    assert MCPConfig.model_validate({"command": "run", "env": {"SINCE": date(2026, 1, 2)}}).env == {
        "SINCE": "2026-01-02"
    }


def test_mcpconfig_dict_none_value_raises_naming_key():
    # A None value is malformed: fail loud naming the key, never silently drop it.
    with pytest.raises(ValueError, match="'B' must not be None"):
        MCPConfig(command="run", env=cast("dict[str, str]", {"A": 1, "B": None}))


def test_mcpconfig_dict_non_dict_raises():
    with pytest.raises(ValueError, match="Expected a dictionary"):
        # Intentionally passes a non-dict to exercise the validator's type guard.
        MCPConfig(command="run", env=cast("dict[str, str]", "not-a-dict"))


# -- empty-transport normalization + args None-normalization -----------------


def test_mcpconfig_empty_transport_normalizes_to_none():
    # An empty transport string is "not set": normalized to None so the gate and
    # the is_* predicates agree.
    cfg = MCPConfig(uds="")
    assert cfg.uds is None
    assert MCPConfig(url="").url is None
    assert MCPConfig(command="").command is None


def test_mcpconfig_args_none_normalizes_to_empty_list():
    cfg = MCPConfig(command="run", args=cast("list[str]", None))
    assert cfg.args == []


# -- _exactly_one_transport --------------------------------------------------


def test_mcpconfig_zero_transport_valid():
    assert MCPConfig().url is None


def test_mcpconfig_single_transport_valid():
    assert MCPConfig(url="https://x").url == "https://x"


def test_mcpconfig_two_transports_raise():
    with pytest.raises(ValueError, match="exactly one of url/uds/command"):
        MCPConfig(url="https://x", command="run")


@pytest.mark.parametrize("model", [Manifest, TaiMCPConfig])
def test_start_arguments_beside_a_url_are_refused_without_their_values(model: type[BaseModel]):
    row = {"title": "srv", "config": {"url": "https://x", "args": ["--key", _KEY]}}
    with pytest.raises(ValidationError, match="``args`` is launcher-only") as refusal:
        model.model_validate({"mcp": [row]} if model is Manifest else row)
    assert _KEY not in str(refusal.value)


def test_mcpconfig_url_with_env_raises():
    with pytest.raises(ValueError, match="``env`` is launcher-only"):
        MCPConfig(url="https://x", env={"A": "1"})


def test_mcpconfig_command_with_headers_raises():
    with pytest.raises(ValueError, match="``headers`` is HTTP-only"):
        MCPConfig(command="run", headers={"H": "v"})


def test_mcpconfig_command_with_args_env_valid():
    cfg = MCPConfig(command="run", args=["a"], env={"A": "1"})
    assert cfg.command == "run"


def test_mcpconfig_url_with_headers_valid():
    cfg = MCPConfig(url="https://x", headers={"H": "v"})
    assert cfg.headers == {"H": "v"}


# -- type agrees with the transport address ----------------------------------


@pytest.mark.parametrize(
    ("address", "expected_type"),
    [
        ({"url": "https://x/mcp"}, "http"),
        ({"uds": "/tmp/s.sock"}, "uds"),
        ({"command": "run"}, "stdio"),
    ],
)
def test_mcpconfig_type_matching_the_address_is_accepted(address: dict[str, str], expected_type: str):
    cfg = MCPConfig.model_validate({"type": expected_type, **address})
    assert cfg.type == expected_type


@pytest.mark.parametrize(
    ("address", "wrong_type", "expected_type"),
    [
        ({"url": "https://x/mcp"}, "stdio", "http"),
        ({"uds": "/tmp/s.sock"}, "http", "uds"),
        ({"command": "run"}, "uds", "stdio"),
    ],
)
def test_mcpconfig_type_disagreeing_with_the_address_is_refused(
    address: dict[str, str], wrong_type: str, expected_type: str
):
    (field,) = address
    with pytest.raises(ValueError, match="type") as excinfo:
        MCPConfig.model_validate({"type": wrong_type, **address})
    message = str(excinfo.value)
    assert f"type={wrong_type!r}" in message
    assert f"``{field}``" in message
    assert f"{expected_type!r}" in message


@pytest.mark.parametrize("unknown", ["sse", "streamable_http", "streamable-http", "websocket", ""])
def test_mcpconfig_type_outside_the_closed_set_is_refused(unknown: str):
    with pytest.raises(ValueError, match="type"):
        MCPConfig.model_validate({"type": unknown, "url": "https://x/mcp"})


@pytest.mark.parametrize("address", [{"url": "https://x/mcp"}, {"uds": "/tmp/s.sock"}, {"command": "run"}])
def test_mcpconfig_type_is_optional_and_the_address_decides(address: dict[str, str]):
    assert MCPConfig.model_validate(address).type is None


def test_mcpconfig_type_without_an_address_is_accepted():
    # Zero-transport is permitted at construction; with no address there is nothing to disagree with.
    assert MCPConfig.model_validate({"type": "stdio"}).type == "stdio"


# -- header values -----------------------------------------------------------

_KEY = "k3y-0f-acme"


@pytest.mark.parametrize("given", [f"{_KEY}\n", f" {_KEY} ", f"\r\n\t{_KEY}\r\n"])
def test_a_header_value_loses_the_spaces_and_line_breaks_at_its_edges(given: str):
    assert MCPConfig(url="https://x", headers={"X-Key": given}).headers == {"X-Key": _KEY}


@pytest.mark.parametrize("given", ["", "Bearer a b", "a\tb", "~!@#$%^&*()"])
def test_a_legal_header_value_is_kept_as_it_is(given: str):
    assert MCPConfig(url="https://x", headers={"X-Key": given}).headers == {"X-Key": given}


@pytest.mark.parametrize(
    "given", [f"{_KEY}\n{_KEY}", f"{_KEY}\r{_KEY}", f"{_KEY}\x00", f"{_KEY}\x7f", f"{_KEY}\x0b", f"é{_KEY}"]
)
def test_an_illegal_header_value_is_refused_naming_the_header_and_never_shown(given: str):
    other = "0ther-k3y"
    entry = {"title": "srv", "config": {"url": "https://x", "headers": {"X-Other": other, "X-Key": given}}}
    with pytest.raises(ValidationError) as refusal:
        TaiMCPConfig.model_validate(entry)
    [error] = refusal.value.errors()
    assert error["loc"] == ("config", "headers", "X-Key")
    assert "header 'X-Key' is not a legal header value" in error["msg"]
    for shown in (str(refusal.value), repr(refusal.value), repr(refusal.value.errors()), refusal.value.json()):
        assert _KEY not in shown
        assert other not in shown


def test_a_header_without_a_value_is_refused_without_showing_another_one():
    with pytest.raises(ValidationError, match="'X-Key' must not be None") as refusal:
        MCPConfig.model_validate({"url": "https://x", "headers": {"X-Other": _KEY, "X-Key": None}})
    assert _KEY not in repr(refusal.value.errors())


def test_every_illegal_header_value_is_named_at_once():
    with pytest.raises(ValidationError) as refusal:
        MCPConfig.model_validate({"url": "https://x", "headers": {"X-One": "a\nb", "X-Two": "a\nb"}})
    assert [error["loc"] for error in refusal.value.errors()] == [("headers", "X-One"), ("headers", "X-Two")]


def test_the_header_rule_names_the_source_it_is_given():
    with pytest.raises(ValueError, match=r"^the field api_key is not a legal header value") as refusal:
        clean_header_value(f"{_KEY}\n{_KEY}", "the field api_key")
    assert _KEY not in str(refusal.value)


@pytest.mark.parametrize("model", [Manifest, TaiMCPConfig])
def test_another_fault_of_the_row_shows_no_header_value(model: type[BaseModel]):
    row = {"config": {"url": "https://x", "headers": {"X-Key": f"{_KEY}\n{_KEY}"}}}
    with pytest.raises(ValidationError) as refusal:
        model.model_validate({"mcp": [row]} if model is Manifest else row)
    text = str(refusal.value)
    at = "mcp.0." if model is Manifest else ""
    assert f"{at}title\n  Field required" in text
    assert f"{at}config.headers.X-Key\n" in text
    assert _KEY not in text


# === manifest — TaiMCPConfig ================================================


@pytest.mark.parametrize("title", ["acme__mail", "acme_"])
def test_a_title_that_breaks_the_rule_of_a_chosen_name_is_refused(title: str):
    with pytest.raises(ValidationError) as refusal:
        TaiMCPConfig.model_validate({"title": title, "config": {"url": "https://x"}})
    [error] = refusal.value.errors()
    assert error["loc"] == ("title",)
    assert error["msg"] == f"Value error, manifest entry name {title} must not hold __ or end in _"


@pytest.mark.parametrize("title", ["acme", "acme_mail", "Acme-Mail"])
def test_a_title_is_kept_as_typed(title: str):
    assert TaiMCPConfig.model_validate({"title": title, "config": {"url": "https://x"}}).title == title


def test_the_title_of_a_tools_block_is_no_chosen_name():
    assert ToolsConfig(title="acme__mail", module="acme.tools").title == "acme__mail"


_OWN_SETTINGS = {"call_timeout_seconds": 600.5, "probe_timeout_seconds": 60.0, "schema_max_depth": 80}


def test_an_entry_sets_no_value_of_its_own_unless_it_says_one():
    entry = TaiMCPConfig.model_validate({"title": "acme", "config": {"url": "https://x"}})
    assert (entry.call_timeout_seconds, entry.probe_timeout_seconds, entry.schema_max_depth) == (None, None, None)


def test_an_entry_keeps_its_own_timeouts_and_schema_depth():
    entry = TaiMCPConfig.model_validate({"title": "acme", "config": {"url": "https://x"}, **_OWN_SETTINGS})
    assert entry.model_dump(include=set(_OWN_SETTINGS)) == _OWN_SETTINGS


@pytest.mark.parametrize("name", _OWN_SETTINGS)
def test_an_own_value_of_zero_is_refused(name: str):
    with pytest.raises(ValidationError) as refusal:
        TaiMCPConfig.model_validate({"title": "acme", "config": {"url": "https://x"}, name: 0})
    [error] = refusal.value.errors()
    assert (error["loc"], error["type"]) == ((name,), "greater_than")
