"""The principal kinds and the api-key header the contract publishes for every reader."""

from __future__ import annotations

import inspect
from typing import get_args

import pytest

from tai42_contract.access_control import (
    API_KEY_HEADER,
    AddedPrincipalKind,
    Principal,
    PrincipalKind,
    reads_its_own_feed,
)
from tai42_contract.accounts.provider import AccountsAdminServices


def test_the_principal_kinds_are_human_service_and_deployment():
    assert get_args(PrincipalKind) == ("human", "service", "deployment")


def test_the_added_principal_kinds_are_human_and_service():
    assert get_args(AddedPrincipalKind) == ("human", "service")


def test_the_principal_model_uses_every_kind_and_the_accounts_admin_creates_the_added_ones():
    assert Principal.model_fields["kind"].annotation == PrincipalKind
    hints = inspect.get_annotations(AccountsAdminServices.create_principal, eval_str=True)
    assert hints["kind"] == AddedPrincipalKind


@pytest.mark.parametrize(("kind", "own_feed"), [("human", True), ("service", False), ("deployment", True)])
def test_a_service_principal_s_notifications_alone_are_read_off_its_own_feed(kind: PrincipalKind, own_feed: bool):
    assert reads_its_own_feed(kind) is own_feed


def test_the_principal_kind_schema_is_an_inline_enum():
    # A Literal alias keeps the exported schema an inline enum (no ``$defs`` reference).
    assert Principal.model_json_schema()["properties"]["kind"] == {
        "enum": ["human", "service", "deployment"],
        "title": "Kind",
        "type": "string",
    }


def test_the_api_key_header_is_lower_case_x_api_key():
    assert API_KEY_HEADER == "x-api-key"
