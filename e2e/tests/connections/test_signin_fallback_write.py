"""The fake kind with a connector's sign-in fall-back setting, written through the settings save: its value is a
credential of the kind's connector, ``{way, fields}``, refused otherwise with its text and nothing stored."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_fake_kinds_stack
from tai42_e2e.signin_fallback import fallback_credential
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
            fallback_credential("paste", {"token": "t"}),
            f"{_SETTING}: no way paste; the ways are form, pair, signin",
        ),
        (fallback_credential("signin", {}), f"{_SETTING}: way signin holds nothing the deployment can set"),
        (fallback_credential("form", {}), f"{_SETTING}: way form requires token"),
        (
            fallback_credential("form", {"token": "t", "pair_key": "p"}),
            f"{_SETTING}: pair_key is not a field of way form",
        ),
    ]
    for value, refusal in refused:
        answer = await api.post("/api/config/env", json={"env": {_SETTING: value}}, expect=400)
        assert answer == {"error": refusal}, value
        assert _SETTING not in (await api.get("/api/config/env"))["env"]

    credential = fallback_credential("form", {"token": "e2e-sign-in-fallback"})
    await api.post("/api/config/env", json={"env": {_SETTING: credential}})
    assert _SETTING in (await api.get("/api/config/env"))["env"]
