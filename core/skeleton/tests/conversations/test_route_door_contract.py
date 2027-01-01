"""The conversation route driving its target through the door contract: a ``start_expr`` yielding null starts
nothing, and the turn is a silent outcome; the route's programs are written and run in its owner's view of the jq
library, and through the stored library they save, start and reply as they always do."""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ConversationRoute
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.jq_library_provider import bind_library_provider, current_library

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.route_writes import RouteWriteRefusedError, write_route
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.jq_library import StoredJqLibrary
from tai42_skeleton.jq_library.places import uploaded_file_id
from tai42_skeleton.jq_library.sources import LibrarySources
from tai42_skeleton.jq_library.store import JqLibraryFile
from tai42_skeleton.template import ResourceManager

from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _none_held_alone
from .conftest import (
    FakeChannel,
    FakeManager,
    RoutingRowsManager,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
)

pytestmark = pytest.mark.usefixtures("conversations_env")


async def test_tool_route_start_expr_null_starts_nothing(monkeypatch):
    # a ``start_expr`` yielding null starts no dispatch; the turn is a silent outcome.
    route = _tool_channel_route(start_expr="null")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "must not run")

    record = await _turn_on("hi")
    assert tools.calls == []
    assert record.delivery_status is DeliveryStatus.SILENT


async def _turn_on(text: str) -> ConversationRecord:
    """The settled record of the turn on a message saying ``text``."""
    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        text,
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.parametrize("field", ["start_expr", "cancel_expr", "resume_expr", "extras_expr", "reply_expr"])
async def test_a_route_s_program_is_written_in_its_owner_s_view(field):
    serve_owner_views(svc="def marked: null;")
    route = _tool_channel_route().model_copy(update={field: TemplatedText(content="marked")})
    rows = RoutingRowsManager()

    assert (await write_route(route, manager=rows)).created
    with pytest.raises(RouteWriteRefusedError, match=rf"^{field} is refused: .*marked/0 is not defined"):
        await write_route(route.model_copy(update={"owner": "bob", "route_name": "other"}), manager=rows)
    assert list(rows.rows) == [route.route_name]


async def test_a_tool_turn_s_programs_run_in_the_route_owner_s_view_and_its_tool_outside_it(monkeypatch):
    serve_owner_views(svc='def marked: "marked " + .;')
    route = _tool_channel_route(start_expr="{word: (.message | marked)}", reply_expr="marked")
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    async def run(kwargs):
        with pytest.raises(RuntimeError, match="no view of the jq library is bound"):
            await current_library()
        return kwargs["word"]

    _wire_tool(monkeypatch, run)

    record = await _turn_on("hi")

    assert record.answer == "marked marked hi"


async def test_a_library_that_does_not_build_fails_no_turn_of_a_route_without_a_program(monkeypatch):
    serve_broken_library()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "done")

    assert (await _turn_on("hi")).answer == "done"


async def test_a_library_that_does_not_build_fails_the_turn_of_a_route_with_a_program(monkeypatch):
    serve_broken_library()
    _wire(monkeypatch, FakeManager(_tool_channel_route(start_expr="{}")), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "must not run")

    record = await _turn_on("hi")

    assert record.error == "door contract error (JqLibraryError)"
    assert tools.calls == []


def _serve_stored_library(files: dict[str, str]) -> None:
    """Bind the stored jq library over a store holding ``files``, each the deployment's, until the test ends."""

    async def sources() -> LibrarySources:
        rows = [JqLibraryFile(key=key, source=text, owner=DEPLOYMENT_PRINCIPAL) for key, text in files.items()]
        return LibrarySources({uploaded_file_id(row.key): row for row in rows}, {}, [])

    holder = StoredJqLibrary(lambda: manager, sources)
    manager = ResourceManager(
        _InMemoryStorage({uploaded_file_id(key): text for key, text in files.items()}),  # type: ignore[arg-type]
        on_evicted=holder.evicted,
        held_templates=_no_holders,
        held_alone=_none_held_alone,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    bind_library_provider(holder)


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.parametrize("owner", ["svc", "bob"])
async def test_through_the_stored_library_a_route_saves_starts_and_replies_whoever_owns_it(monkeypatch, owner):
    _serve_stored_library({"words.jq": 'def shout: ascii_upcase + "!";'})
    route: ConversationRoute = _tool_channel_route(
        start_expr="{word: (.message | shout)}", reply_expr='"said " + (. | shout)'
    ).model_copy(update={"owner": owner})
    rows = RoutingRowsManager()
    stored = (await write_route(route, manager=rows)).route
    _wire(monkeypatch, FakeManager(stored), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: kw["word"])

    record = await _turn_on("hi")

    assert len(tools.calls) == 1
    assert record.answer == "said HI!!"
