"""A published app over the fake sandbox provider: the first request starts it, a new live version and an older one are
each brought up by the next request, what it keeps outside its version's folder outlives them, a save of its settings
leaves its process running, and a start that never listens answers the plain page with its output kept for the owner.
Only a folder of a session is an app's source, and an agent puts on the app no tool beyond its own session's reach.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_APP_START_TIMEOUT_SECONDS
from tai42_e2e.publications import (
    APP_DID_NOT_START,
    EXITS_OUTPUT,
    EXITS_START,
    NEVER_LISTENS_OUTPUT,
    NEVER_LISTENS_START,
    app_lane,
    app_start,
    assert_page,
    go_live,
    publication_name,
    publication_path,
    publish,
    publish_app,
    put_folder,
    save_settings,
    upload_form,
    visit,
)
from tai42_e2e.sandbox_profiles import create_sandbox_profile
from tai42_e2e.session_log import turn_tool_call
from tai42_e2e.session_setup import calling_session, close, opened, person, person_key, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:publishing", "kind:versioning", "kind:storage", "setting:agent-kind:e2e-fake-kind")

#: The folder of the session every app here is published from.
FOLDER = "site"


def _recording_start(port: int) -> str:
    """The start command of an app that adds its process's id to a file outside its folder, serves what that file then
    holds at ``/starts.txt``, and goes on as :func:`app_start` in the same process."""
    return f"mkdir -p ../data && echo $$ >> ../data/starts && cp ../data/starts starts.txt && exec {app_start(port)}"


async def _served(stack: TaiStack, address: str, path: str = "/") -> str:
    """What the app at ``address`` serves at ``path``."""
    answer = await visit(stack, f"{address}{path}")
    assert answer.status_code == 200, answer.text
    return answer.text


async def _starts(stack: TaiStack, address: str) -> list[str]:
    """The process of each start of the app at ``address`` so far, the one that answers last."""
    return (await _served(stack, address, "/starts.txt")).split()


async def _session_with_app(api: ApiClient, uniq: Callable[[str], str]) -> str:
    """A session whose ``FOLDER`` holds an app's page; its id."""
    session_id = await opened(api, await template(api, uniq))
    await put_folder(api, session_id, FOLDER, {"index.html": b"the first page"})
    return session_id


async def test_the_first_request_starts_the_app_and_a_save_of_its_settings_leaves_the_process(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with_app(api, uniq)
    name, port = publication_name(uniq), app_port()
    published = await publish_app(api, name, session_id, FOLDER, port=port, start=_recording_start(port))
    address = published["address"]

    before = await app_lane(api, name)
    assert (before["state"], before["version"], before["held_version"]) == ("asleep", 1, None)
    assert before["started_at"] is None

    assert await _served(sessions_stack, address) == "the first page"
    up = await app_lane(api, name)
    assert (up["state"], up["held_version"], up["start_error"]) == ("up", 1, None)
    assert f"port {port} " in up["start_output"]
    starts = await _starts(sessions_stack, address)
    assert len(starts) == 1

    domain = f"{name}.localhost"
    saved = await save_settings(api, name, tools=["get_agent"], domain=domain)
    assert (saved["tools"], saved["domain"]) == (["get_agent"], domain)
    assert await _starts(sessions_stack, address) == starts
    assert (await app_lane(api, name))["started_at"] == up["started_at"]
    await close(api, session_id)


async def test_a_new_live_version_and_an_older_one_are_brought_up_with_what_the_app_kept(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with_app(api, uniq)
    name, port = publication_name(uniq), app_port()
    published = await publish_app(api, name, session_id, FOLDER, port=port, start=_recording_start(port))
    address = published["address"]
    first = await _starts(sessions_stack, address)
    assert len(first) == 1

    await put_folder(api, session_id, FOLDER, {"index.html": b"the second page", "new.txt": b"new"})
    # With no start command and no port the version takes the live one's.
    second = await publish(api, name, session=session_id, path=FOLDER)
    assert (second["version"], second["is_live"], second["body"]["port"]) == (2, True, port)
    waiting = await app_lane(api, name)
    assert (waiting["state"], waiting["version"], waiting["held_version"]) == ("up", 2, 1)

    assert await _served(sessions_stack, address) == "the second page"
    assert await _served(sessions_stack, address, "/new.txt") == "new"
    after_second = await _starts(sessions_stack, address)
    assert after_second[:-1] == first
    held = await app_lane(api, name)
    assert (held["state"], held["held_version"]) == ("up", 2)

    assert (await go_live(api, name, 1))["live"]["version"] == 1
    assert await _served(sessions_stack, address) == "the first page"
    assert (await visit(sessions_stack, f"{address}/new.txt")).status_code == 404
    assert (await _starts(sessions_stack, address))[:-1] == after_second
    held = await app_lane(api, name)
    assert (held["state"], held["version"], held["held_version"]) == ("up", 1, 1)
    await close(api, session_id)


@pytest.mark.parametrize(
    ("start", "output", "error"),
    [
        pytest.param(
            NEVER_LISTENS_START,
            NEVER_LISTENS_OUTPUT,
            f"port {{port}} did not answer within {SESSIONS_APP_START_TIMEOUT_SECONDS} seconds",
            id="never-listens",
        ),
        pytest.param(
            EXITS_START, EXITS_OUTPUT, "the start command ended without listening on port {port}", id="exits-at-once"
        ),
    ],
)
async def test_a_start_that_does_not_listen_is_the_plain_page_and_its_output_the_owner_s(
    sessions_stack: TaiStack,
    uniq: Callable[[str], str],
    app_port: Callable[[], int],
    start: str,
    output: str,
    error: str,
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with_app(api, uniq)
    name, port = publication_name(uniq), app_port()
    published = await publish_app(api, name, session_id, FOLDER, port=port, start=start)

    answer = await visit(sessions_stack, published["address"])
    assert_page(answer, APP_DID_NOT_START)
    assert output not in answer.text

    failed = await app_lane(api, name)
    assert (failed["state"], failed["start_error"]) == ("failed", error.format(port=port))
    assert output in failed["start_output"]
    await close(api, session_id)


async def test_an_app_is_published_from_a_folder_of_a_session_and_from_nothing_else(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with_app(api, uniq)
    stored = f"{uniq('app')}/index.html"
    await api.post("/api/storage/resources", json={"id": stored, "content_text": "a stored page"})
    name, port = publication_name(uniq), app_port()
    versions = publication_path(name, "/versions")
    app = {"kind": "app", "start": app_start(port), "port": port}

    one_file = {"session": session_id, "path": f"{FOLDER}/index.html", **app}
    assert await refusal_of(api, "POST", versions, json=one_file) == (
        400,
        "an app is published from a folder: put the app in a folder and publish that",
    )
    not_a_session = (400, "an app is published from a session")
    assert await refusal_of(api, "POST", versions, json={"stored": stored, **app}) == not_a_session
    content, headers = upload_form({"index.html": b"an uploaded page"}, **app)
    assert await refusal_of(api, "POST", versions, content=content, headers=headers) == not_a_session

    assert (await api.request_raw("GET", publication_path(name))).status_code == 404
    await close(api, session_id)


async def test_an_agent_puts_a_tool_of_its_template_on_the_app_and_none_beyond_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    owner = person_key(sessions_stack, uniq)
    api = owner.api(sessions_stack.base_url())
    calling = await calling_session(api, uniq, ["save_publication_settings", "get_agent"])
    await put_folder(api, calling, FOLDER, {"index.html": b"the first page"})
    name = publication_name(uniq)
    await publish_app(api, name, calling, FOLDER, port=app_port())
    profile = await create_sandbox_profile(sessions_stack.api(), uniq, shared_with=[owner.owner_id])
    await save_settings(api, name, domain=f"{name}.localhost", sandbox_profile=profile)
    before = await api.get(publication_path(name))
    assert (before["settings"]["domain"], before["settings"]["sandbox_profile"]) == (f"{name}.localhost", profile)

    saved = await turn_tool_call(api, calling, "save_publication_settings", name=name, tools=["get_agent"])
    assert saved["ok"] is True, saved
    after = {**before, "settings": {**before["settings"], "tools": ["get_agent"]}}
    assert await api.get(publication_path(name)) == after

    refused = await turn_tool_call(
        api, calling, "save_publication_settings", name=name, tools=["get_agent", "create_agent"]
    )
    assert (refused["ok"], refused["error"]) == (False, "tool create_agent is not in the calling session's reach")
    assert await api.get(publication_path(name)) == after
    await close(api, calling)
