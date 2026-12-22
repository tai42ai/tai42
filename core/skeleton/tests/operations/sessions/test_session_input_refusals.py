"""A session input the input model refuses, sent through the operation's flat parameters."""

from __future__ import annotations

import pytest

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import send_session_input


async def test_an_empty_attachment_id_is_refused_naming_its_field() -> None:
    with pytest.raises(BadRequestError) as excinfo:
        await send_session_input("s-1", attachments=[""])
    message = excinfo.value.message
    assert message == "invalid session input: attachments.0: String should have at least 1 character"
    assert "input_value" not in message
    assert "errors.pydantic.dev" not in message
