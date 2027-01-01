"""A conversion that fails stops nothing: the turn answers, the file carries why, and the other files their results.

A locked PDF is sent beside a good one, at a tool target and at a session; a pair whose last conversion was removed
fails in its own words and starts no run.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.content_samples import NOTES_PDF, locked_pdf, locked_pdf_message
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import turn_reply
from tai42_e2e.session_route_targets import SESSION_TARGET_KINDS, route_session
from tai42_e2e.session_setup import person_key

from ..agent_templates._conversions_support import (  # noqa: TID252 the same conversions
    PDF_TO_TEXT,
    ended_conversions,
    listed_conversions,
)
from ..media_formats._media_formats_support import (  # noqa: TID252 the media formats' own names
    OWN,
    PDF,
    PNG,
    TEXT,
    declare,
    remove,
)
from ._bridge_support import BridgeHarness
from ._conversion_route_support import (
    PDF_TO_PNG,
    handed_files,
    recording_tool_route,
    send_files,
    served_link,
    session_route,
    uploaded_pdf,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:storage",
    "probe-tools",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations",
    "setting:router:media_formats",
    "setting:seeded-access-control",
    "setting:tool:document_link_to_text",
    "store:redis",
)

_NOTES = "Quarterly notes"
_NONE_DECLARED = "no conversion is declared for PDF to PNG image"


async def _runs_hold_the_failure(api: ApiClient, key: SeededKey, failure: str) -> None:
    """Runs holds the two conversions under the route's identity, the failed one with ``failure``."""
    failed, good = sorted(await ended_conversions(api, 2), key=lambda run: run["outcome"])
    assert (failed["outcome"], good["outcome"]) == ("error", "success")
    assert failure in failed["error"]
    assert {(run["key"], run["principal"]) for run in (failed, good)} == {(key.key_id, key.owner_id)}


async def test_a_locked_pdf_reaches_a_tool_target_with_the_error_and_the_good_one_with_its_text(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_TEXT])
    locked = await uploaded_pdf(api, locked_pdf(), "locked.pdf")
    failure = locked_pdf_message(served_link(bridge.stack, locked))

    answered = await send_files(api, route, locked, await uploaded_pdf(api, NOTES_PDF))

    assert (answered["answer"]["status"], answered["answer"]["answer"]) == ("answered", "ok")
    failed, good = [file["converted"] for file in await handed_files(bridge.stack, probe)]
    assert failure in failed["error"]
    assert (failed["format"], failed["url"], failed["text"]) == (TEXT, None, None)
    assert (good["text"], good["error"]) == (_NOTES, None)
    await _runs_hold_the_failure(api, key, failure)


@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
async def test_a_locked_pdf_stands_in_a_session_s_inbox_with_the_error_and_the_good_one_with_its_text(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, target = await session_route(api, uniq, key, target_kind, template_lines=[], conversions=[PDF_TO_TEXT])
    locked = await uploaded_pdf(api, locked_pdf(), "locked.pdf")
    failure = locked_pdf_message(served_link(bridge.stack, locked))

    await send_files(api, route, locked, await uploaded_pdf(api, NOTES_PDF), wait_seconds=0)

    session_id = await route_session(api, route, target_kind, target)
    reply = await turn_reply(api, session_id)
    shown_locked, shown_good = reply.removeprefix("echo: look ").split("] [")
    assert shown_locked.startswith("[.inbox/1/locked.pdf application/pdf not converted: ")
    assert failure in shown_locked
    assert shown_good == ".inbox/1/report.pdf application/pdf converted: .inbox/1/report.txt text/plain]"
    assert (await session_file(api, session_id, ".inbox/1/report.txt")).decode() == _NOTES
    await _runs_hold_the_failure(api, key, failure)


async def test_a_pair_whose_last_conversion_was_removed_fails_in_its_words_at_a_tool_target_and_starts_no_run(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    await declare(api, OWN, "e2e_convert_to_picture", PDF, PNG)
    route, probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_PNG])
    await remove(api, OWN, "e2e_convert_to_picture", PDF, PNG)

    answered = await send_files(api, route, await uploaded_pdf(api, NOTES_PDF))

    assert (answered["answer"]["status"], answered["answer"]["answer"]) == ("answered", "ok")
    (file,) = await handed_files(bridge.stack, probe)
    assert file["converted"] == {"format": PNG, "tool": None, "url": None, "text": None, "error": _NONE_DECLARED}
    assert await listed_conversions(api) == []


@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
async def test_a_pair_whose_last_conversion_was_removed_fails_in_its_words_in_a_session_and_starts_no_run(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    await declare(api, OWN, "e2e_convert_to_picture", PDF, PNG)
    route, target = await session_route(api, uniq, key, target_kind, template_lines=[], conversions=[PDF_TO_PNG])
    await remove(api, OWN, "e2e_convert_to_picture", PDF, PNG)

    await send_files(api, route, await uploaded_pdf(api, NOTES_PDF), wait_seconds=0)

    session_id = await route_session(api, route, target_kind, target)
    assert (
        await turn_reply(api, session_id)
        == f"echo: look [.inbox/1/report.pdf application/pdf not converted: {_NONE_DECLARED}]"
    )
    assert await listed_conversions(api) == []
