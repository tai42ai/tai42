"""A record's fire at a session or an agent: its start program's output the whole input, its failure the program's."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.sessions import SessionInput
from tai42_contract.template import TemplatedText

from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.interactions.record_fire import record_input_fire
from tai42_kit.interactions.start_program import StartProgramError

pytestmark = pytest.mark.usefixtures("empty_jq_library")


async def _no_parked(context: object) -> list:
    return []


@pytest.fixture
def bound_app() -> Iterator[None]:
    app = SimpleNamespace(
        storage=SimpleNamespace(resource_manager=StoredTemplates()),
        interactions=SimpleNamespace(list_parked_for=_no_parked),
    )
    with tai42_app.bound(app):
        yield


async def _fire(program: str | TemplatedText) -> object:
    start_expr = program if isinstance(program, TemplatedText) else TemplatedText(content=program)
    return await record_input_fire(
        "agent",
        "helper",
        origin=None,
        input_id="i-1",
        default_input=SessionInput(text="stored"),
        document={"text": "stored"},
        contract=ParkableDoorMixin(start_expr=start_expr),
        state_binding=None,
        binding_owner=None,
        context=None,
    )


async def test_a_start_program_s_output_is_the_fire_s_built_input(bound_app) -> None:
    fire = await _fire('{text: ("built from " + .text)}')

    assert getattr(fire, "built", None) == {"text": "built from stored"}


@pytest.mark.parametrize(
    ("program", "text"),
    [
        pytest.param('error("boom")', r"^start_expr error: .*boom", id="error"),
        pytest.param('"a text"', r"^start_expr error: start_expr must yield an object or null", id="not an object"),
        pytest.param(TemplatedText(id="gone"), r"^start_expr error: references stored id 'gone'", id="not stored"),
    ],
)
async def test_a_failing_start_program_raises_the_start_program_s_failure(
    bound_app, program: str | TemplatedText, text: str
) -> None:
    with pytest.raises(StartProgramError, match=text):
        await _fire(program)


async def test_a_store_failure_while_the_start_program_renders_raises_as_itself(
    bound_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    outage = ConnectionError("the store is unreachable")

    async def unreachable(text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        raise outage

    monkeypatch.setattr(tai42_app.storage.resource_manager, "render_templated_text", unreachable)

    with pytest.raises(ConnectionError) as raised:
        await _fire("{text: .text}")
    assert raised.value is outage
