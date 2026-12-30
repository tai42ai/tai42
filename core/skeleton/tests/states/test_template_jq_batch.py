"""The states service's batch evaluation of ``input``-purpose ``template_jq`` programs, and the
``reads`` regime a stored template carries into its rendering — driven against the in-memory
``FakeStatesStore`` (no live database)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError
from tai42_contract.states.models import AttachBody, StateTemplateDocument, TemplateJqCall, WriteOrigin
from tai42_contract.template import TemplatedText

from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.template.stored_uses import TextHolder

from .fake_service_store import _STATE, FakeStatesStore, _subject

pytestmark = pytest.mark.usefixtures("door_context", "acting_deployment")

_ORIGIN = WriteOrigin(consumer="c")


class _InlineResourceManager:
    """Renders an inline program body verbatim; the template below names no stored id."""

    epoch = 1
    generation = 0
    cache_enabled = True

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        assert text.content is not None
        return text.content

    async def render_held_text(self, text: TemplatedText, holder: TextHolder) -> str:
        return await self.render_templated_text(text)


class _Storage:
    resource_manager = _InlineResourceManager()


class _App:
    storage = _Storage()


def _template(reads: str = "free") -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "name": "rows-view",
            "reads": reads,
            "schema": {
                "type": "object",
                "properties": {
                    "rows": {"type": "array", "items": {"type": "object"}},
                    "cursor": {"type": "integer"},
                },
            },
            "template_jq": {
                "rows": {"purpose": "input", "jq": {"content": "[(.rows // [])[] | .id]"}},
                "window": {
                    "purpose": "input",
                    "params": ["alpha", "beta"],
                    "jq": {"content": "(.rows // [])[$params.alpha:$params.beta] | map(.id)"},
                },
                "total": {"purpose": "input", "jq": {"content": "(.rows // []) | length"}},
            },
        }
    )


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    with tai42_app.bound(_App()):
        yield StatesService(store=FakeStatesStore())  # type: ignore[arg-type]


async def _attached(svc: StatesService, *, reads: str = "free") -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template(reads), replace=False)
    await svc.attach(_STATE.name, "rows-view", AttachBody(path=[]))
    rows = [{"id": "A-40"}, {"id": "A-41"}, {"id": "A-42"}]
    await svc.replace(_STATE.name, _subject(), {"rows": rows, "cursor": 1}, origin=_ORIGIN)


class _Counts:
    """Counts the admissions, name resolutions and record reads one batch makes."""

    def __init__(self, svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
        self.admits = 0
        self.resolved: list[tuple[int, str]] = []
        self.reads = 0
        admit, resolve, read = svc._validate_subject_admitted, svc._resolve_template_jq, svc._record_data

        async def counting_admit(*args: Any, **kwargs: Any) -> Any:
            self.admits += 1
            return await admit(*args, **kwargs)

        async def counting_resolve(state: str, version: int, name: str, **kwargs: Any) -> Any:
            self.resolved.append((version, name))
            return await resolve(state, version, name, **kwargs)

        async def counting_read(*args: Any, **kwargs: Any) -> Mapping[str, Any] | None:
            self.reads += 1
            return await read(*args, **kwargs)

        monkeypatch.setattr(svc, "_validate_subject_admitted", counting_admit)
        monkeypatch.setattr(svc, "_resolve_template_jq", counting_resolve)
        monkeypatch.setattr(svc, "_record_data", counting_read)


async def test_a_batch_admits_once_resolves_each_name_once_and_reads_the_record_once(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(svc)
    counts = _Counts(svc, monkeypatch)
    calls = [
        TemplateJqCall(name="total"),
        TemplateJqCall(name="window", args={"alpha": 1, "beta": 3}),
        TemplateJqCall(name="rows"),
    ]
    results = await svc.eval_template_jq_batch(_STATE.name, _subject(), calls)
    assert [(r.name, r.value) for r in results] == [
        ("total", 3),
        ("window", ["A-41", "A-42"]),
        ("rows", ["A-40", "A-41", "A-42"]),
    ]
    assert counts.admits == 1
    assert [name for _version, name in counts.resolved] == ["total", "window", "rows"]
    assert len({version for version, _name in counts.resolved}) == 1
    assert counts.reads == 1


async def test_a_params_program_takes_its_call_args_as_params(svc: StatesService) -> None:
    await _attached(svc)
    (result,) = await svc.eval_template_jq_batch(
        _STATE.name, _subject(), [TemplateJqCall(name="window", args={"alpha": 0, "beta": 1})]
    )
    assert result.value == ["A-40"]


async def test_an_undeclared_args_key_refuses_the_batch(svc: StatesService) -> None:
    await _attached(svc)
    calls = [TemplateJqCall(name="total"), TemplateJqCall(name="rows", args={"count": 1})]
    with pytest.raises(ValueValidationError, match=r"'rows'.*got unknown \['count'\]"):
        await svc.eval_template_jq_batch(_STATE.name, _subject(), calls)


async def test_a_missing_declared_args_key_refuses_the_batch(svc: StatesService) -> None:
    await _attached(svc)
    calls = [TemplateJqCall(name="window", args={"alpha": 0})]
    with pytest.raises(ValueValidationError, match=r"'window'.*missing \['beta'\]"):
        await svc.eval_template_jq_batch(_STATE.name, _subject(), calls)


async def test_an_unknown_name_refuses_the_batch_naming_the_state(svc: StatesService) -> None:
    await _attached(svc)
    calls = [TemplateJqCall(name="total"), TemplateJqCall(name="cursor")]
    with pytest.raises(StateNotFoundError, match=rf"no template_jq 'cursor'.*{_STATE.name!r}"):
        await svc.eval_template_jq_batch(_STATE.name, _subject(), calls)


async def test_an_empty_batch_admits_and_reads_nothing(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    await _attached(svc)
    counts = _Counts(svc, monkeypatch)
    assert await svc.eval_template_jq_batch(_STATE.name, _subject(), []) == []
    assert (counts.admits, counts.resolved, counts.reads) == (0, [], 0)


async def test_the_single_evaluation_is_the_batch_of_one(svc: StatesService) -> None:
    await _attached(svc)
    single = await svc.eval_template_jq(_STATE.name, _subject(), "window", {"alpha": 1, "beta": 2})
    (batched,) = await svc.eval_template_jq_batch(
        _STATE.name, _subject(), [TemplateJqCall(name="window", args={"alpha": 1, "beta": 2})]
    )
    assert single == batched


@pytest.mark.parametrize("reads", ["programs", "free"])
async def test_a_stored_template_serves_its_read_regime_from_the_rendering(svc: StatesService, reads: str) -> None:
    await _attached(svc, reads=reads)
    rendered = await svc.get_rendered_template("rows-view")
    assert rendered is not None
    assert rendered.reads == reads
    (attachment,) = await svc.rendered_attachments(_STATE.name)
    assert attachment.template.reads == reads
