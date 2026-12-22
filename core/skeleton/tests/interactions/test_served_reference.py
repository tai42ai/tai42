"""A served reference of this deployment: the relative media route or the same path on its public base."""

from __future__ import annotations

import pytest
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_skeleton.interactions.served_reference import deployment_media_id

from .._deployment_settings import set_public_base_url

_ID = "a" * 43


@pytest.fixture(autouse=True)
def _base(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://box.example/tai")


@pytest.mark.parametrize(
    "url",
    [
        f"{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}",
        f"HTTPS://Box.Example:443/tai{MEDIA_ROUTE_PREFIX}{_ID}",
    ],
)
def test_the_relative_form_and_the_same_path_on_the_public_base_name_the_media(url: str) -> None:
    assert deployment_media_id(url) == _ID


@pytest.mark.parametrize(
    "url",
    [
        f"https://other.example/tai{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://box.example{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://box.example/tai/x{MEDIA_ROUTE_PREFIX}{_ID}",
        f"http://box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://u@box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://box.example/tai?x=1{MEDIA_ROUTE_PREFIX}{_ID}",
        f"https://box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}?x=1",
        f"https://box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}#f",
        f"{MEDIA_ROUTE_PREFIX}{_ID[:-1]}",
        "https://cdn.example/p.png",
        "data:image/png;base64,iVBORw0KGgo=",
    ],
)
def test_any_other_url_names_no_media_of_this_deployment(url: str) -> None:
    assert deployment_media_id(url) is None


def test_with_no_public_base_only_the_relative_form_names_a_media(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, None)
    assert deployment_media_id(f"{MEDIA_ROUTE_PREFIX}{_ID}") == _ID
    assert deployment_media_id(f"https://box.example/tai{MEDIA_ROUTE_PREFIX}{_ID}") is None
