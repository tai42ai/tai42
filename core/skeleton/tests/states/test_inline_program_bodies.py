"""A state template's inline program bodies at its save: each is rendered, then compiled once.

A body whose rendered text is no jq program refuses the save; one whose jinja control renders to a program is
saved. Driven through the template door against a REAL :class:`ResourceManager` over an in-memory provider and a
:class:`StatesService` over the fake states store.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.compute import compute_pool
from tai42_kit.utils.data import jq_util
from tai42_kit.utils.data.jq_worker import compile_job

from tai42_skeleton.operations import state_templates as state_templates_ops
from tai42_skeleton.operations.errors import ValidationRejectedError

from .._fakes.stored_programs import InstalledPrograms, install_stored_programs

pytestmark = pytest.mark.usefixtures("admin_caller")

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """No stored text, a real manager over the store, and a states service over it."""
    return install_stored_programs(monkeypatch, {})


_PART_X = "parts/x.jq"
_INCLUDES_PART_X = f'. # {{% include "{_PART_X}" %}}'
# The first line lands in the including body's jq comment; the second is jq code.
_BAD_SECOND_LINE = "true\n.ledger | ("
_INLINE_BODY_TEMPLATES: dict[str, dict[str, Any]] = {
    "declarations.check": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}, "check": {"content": _INCLUDES_PART_X}},
    },
    "template_jq.x.jq": {
        "schema": _SCHEMA,
        "template_jq": {"x": {"purpose": "input", "jq": {"content": _INCLUDES_PART_X}}},
    },
    "reconcile.orphans": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}},
        "reconcile": {
            "orphans": {"content": f'[] # {{% include "{_PART_X}" %}}'},
            "close": {"content": "[]"},
        },
    },
    "reconcile.input.check": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}},
        "reconcile": {
            "orphans": {"content": "[]"},
            "close": {"content": "[]"},
            "input": {"schema": {"type": "object"}, "check": {"content": _INCLUDES_PART_X}},
        },
    },
}


@pytest.mark.parametrize("site", list(_INLINE_BODY_TEMPLATES))
async def test_a_template_whose_inline_program_body_renders_to_bad_jq_is_not_saved(
    installed: InstalledPrograms, site: str
) -> None:
    installed.store.items[_PART_X] = _BAD_SECOND_LINE.encode("utf-8")

    with pytest.raises(ValidationRejectedError, match="template 'i'"):
        await state_templates_ops.put_state_template("i", _INLINE_BODY_TEMPLATES[site])

    with pytest.raises(RecordOutOfReachError):
        await installed.service.get_template("i")


_RENDERED_BODIES = {
    "declarations.check": ". != null",
    "template_jq.x.jq": "(.ledger // []) | length >= 0",
    "reconcile.orphans": "[] | map(.)",
    "reconcile.input.check": ".reason != null",
}


def _inline_body_template(site: str, body: str) -> dict[str, Any]:
    """A template whose only body at ``site`` is the inline ``body``."""
    if site == "declarations.check":
        return {"schema": _SCHEMA, "declarations": {"schema": {"type": "object"}, "check": {"content": body}}}
    if site == "template_jq.x.jq":
        return {"schema": _SCHEMA, "template_jq": {"x": {"purpose": "input", "jq": {"content": body}}}}
    reconcile: dict[str, Any] = {"orphans": {"content": "[]"}, "close": {"content": "[]"}}
    if site == "reconcile.input.check":
        reconcile["input"] = {"schema": {"type": "object"}, "check": {"content": body}}
    else:
        reconcile["orphans"] = {"content": body}
    return {"schema": _SCHEMA, "declarations": {"schema": {"type": "object"}}, "reconcile": reconcile}


@pytest.mark.parametrize("site", list(_RENDERED_BODIES))
async def test_a_template_whose_inline_body_uses_jinja_control_and_renders_to_valid_jq_is_saved(
    installed: InstalledPrograms, site: str
) -> None:
    body = f"{{% if true %}}{_RENDERED_BODIES[site]}{{% else %}}.ledger | ({{% endif %}}"

    await state_templates_ops.put_state_template("i", _inline_body_template(site, body))

    assert await installed.service.get_template("i") is not None


@pytest.mark.parametrize("site", list(_RENDERED_BODIES))
async def test_the_template_save_compiles_each_inline_body_once(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    compiled: list[str] = []

    class _CountingPool:
        async def run(self, fn: Any, /, *args: Any, timeout: float | None = None) -> Any:
            # The library is named by its digest first; a worker holding another is handed it in a second run.
            if isinstance(args[0], str) and args[1:2] == (compile_job,):
                compiled.append(args[3].expression)
            return await compute_pool().run(fn, *args, timeout=timeout)

    monkeypatch.setattr(jq_util, "compute_pool", _CountingPool)
    body = _RENDERED_BODIES[site]

    await state_templates_ops.put_state_template("i", _inline_body_template(site, body))

    assert compiled.count(body) == 1
