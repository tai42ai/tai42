"""The fake kind with a connector's sign-in fall-back setting, written through the settings save: its value is a
credential of the kind's connector, ``{way, fields}``, refused otherwise with its text and nothing stored."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_fake_kinds_stack
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import SIGNIN_FALLBACK_SETTING

_SETTING = SIGNIN_FALLBACK_SETTING


@pytest.mark.needs("process", "setting:agent-kind:e2e-signin-kind")
async def test_the_fall_back_value_is_written_only_as_a_credential_of_the_kind_s_connector(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    stack = fresh_stack(build_fake_kinds_stack)
    api = stack.api()
    refused = [
        ("e2e-sign-in-fallback", f"{_SETTING} must be an object {{way, fields}}"),
        (
            json.dumps({"way": "paste", "fields": {"token": "t"}}),
            f"{_SETTING}: no way paste; the ways are form, pair, signin",
        ),
        (json.dumps({"way": "signin", "fields": {}}), f"{_SETTING}: way signin holds nothing the deployment can set"),
        (json.dumps({"way": "form", "fields": {}}), f"{_SETTING}: way form requires token"),
        (
            json.dumps({"way": "form", "fields": {"token": "t", "pair_key": "p"}}),
            f"{_SETTING}: pair_key is not a field of way form",
        ),
    ]
    for value, refusal in refused:
        answer = await api.post("/api/config/env", json={"env": {_SETTING: value}}, expect=400)
        assert answer == {"error": refusal}, value
        assert _SETTING not in (await api.get("/api/config/env"))["env"]

    credential = json.dumps({"way": "form", "fields": {"token": "e2e-sign-in-fallback"}})
    await api.post("/api/config/env", json={"env": {_SETTING: credential}})
    assert _SETTING in (await api.get("/api/config/env"))["env"]
