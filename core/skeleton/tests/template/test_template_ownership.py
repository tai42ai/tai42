"""``app.storage.template_ownership``: whose a stored template is, read by a plugin that keeps the template's text."""

from __future__ import annotations

import re

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_library_testing import OwnerViews, provider_bound
from tai42_kit.utils.data.jq_util import run_jq_first

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership

pytestmark = pytest.mark.usefixtures("process_app_bound")

_PROGRAM = "programs/who.jq"


class _KeptProgram:
    """A plugin's copy of a stored template's program, run again later in the right of the template's owner."""

    def __init__(self, template_id: str, program: str) -> None:
        self._template_id = template_id
        self._program = program

    @classmethod
    async def of(cls, template_id: str) -> _KeptProgram:
        return cls(
            template_id,
            await tai42_app.storage.resource_manager.render_templated_text(TemplatedText(id=template_id)),
        )

    async def run(self) -> object:
        record = await tai42_app.storage.template_ownership(self._template_id)
        async with bound_view(record.owner):
            return await run_jq_first(self._program, None)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """A program of alice's, shared with bob."""
    staged = stage_gated_stored_files(monkeypatch)
    stage_stored_file(staged, _PROGRAM, "who", owner="alice", visibility="shared", shared_with=["bob"])
    return staged


async def test_a_kept_program_runs_as_the_owner_its_template_has_at_each_run(
    records: MemoryStoredFileOwnership,
) -> None:
    views = OwnerViews(alice='def who: "alice";', bob='def who: "bob";', carol='def who: "carol";')
    with provider_bound(views), bound_caller_identity("bob"):
        kept = await _KeptProgram.of(_PROGRAM)
        first = await kept.run()
        records.own(_PROGRAM, "carol")
        second = await kept.run()

    assert (first, second) == ("alice", "carol")


async def test_a_template_that_is_gone_reads_as_a_held_name_that_is_gone(records: MemoryStoredFileOwnership) -> None:
    del records.records[_PROGRAM]

    with pytest.raises(TemplateNotFoundError, match=rf"^file {re.escape(_PROGRAM)} does not exist \(deleted\)$"):
        await tai42_app.storage.template_ownership(_PROGRAM)
