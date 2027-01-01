"""A fork's copy of a ``claude_code`` session's conversation carried into the new session's home: made on the
source's home and nowhere else, carried in pieces past the sandbox's output bound, its placed values redacted, the
copy's leftovers removed; the new home holding the copy's id and no turn of the source's, and its first turn going
on with the copy; a source whose engine never started; and the fork's first build over the copied workspace."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME
from tai42_kit.sandbox.settings import SandboxSettings

from tai42_e2e.connections import start_connect
from tai42_e2e.engine_code import conversation_files, copy_store
from tai42_e2e.engine_home_files import conversation_transcript, kept_conversation, transcripts
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_files import file_put
from tai42_e2e.session_log import input_reply
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

from ._claude_conversation import SAID, asked, conversing, forked, long_reply, reply, said
from ._claude_home import conversation, copied, copied_entries, kept_entries, ledger
from ._claude_support import (
    BASH_ALLOWED,
    CLAUDE_CODE,
    SCRIPTED_LEG,
    assert_engine_code_written,
    claude_code_running,
    engine_home,
    files_under,
    session_workspace,
    signed_in,
    stored_folder,
    tool_call,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]


async def test_a_copy_larger_than_the_sandbox_s_output_bound_is_carried_whole_in_pieces(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq)
    await long_reply(api, llm_stub, stack, source, "one")
    home = engine_home(stack, source)
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    bound = SandboxSettings.model_fields["exec_output_max_bytes"].default
    assert conversation_transcript(home, conversation_id).stat().st_size > bound
    fork = await forked(api, source)
    assert copied(stack, fork) == conversation(home)
    await close(api, fork)
    await close(api, source)


def _printed(entries: list[dict[str, Any]]) -> str:
    """What the tool results among ``entries`` hold."""
    contents = [entry["message"]["content"] for entry in entries if entry.get("type") == "user"]
    blocks = [block for content in contents if isinstance(content, list) for block in content]
    return json.dumps([block["content"] for block in blocks if block.get("type") == "tool_result"])


@pytest.mark.timeout(300)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_copy_taken_while_the_engine_is_up_holds_no_placed_value(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    with deployment_settings(stack, {"TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT": "true"}):
        api = person(stack, uniq)
        key = uniq("key")
        await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": key})
        source = await opened(
            api, await template(api, uniq, kind=CLAUDE_CODE, keep_running=True, kind_settings=BASH_ALLOWED)
        )
        await said(api, llm_stub, source, f"use {key}")
        assert conversation(engine_home(stack, source)) == [f"use {key}", f"reply to use {key}"]
        await file_put(api, source, "key.txt", key.encode())
        llm_stub.script([tool_call("Bash", command="cat key.txt", description="read"), reply("one")])
        assert await input_reply(api, source, "one") == "reply to one"
        assert key in _printed(kept_entries(engine_home(stack, source)))

        fork = await forked(api, source)
        assert copied(stack, fork) == ["use [REDACTED]", "reply to use [REDACTED]", "one", "reply to one"]
        assert "[REDACTED]" in _printed(copied_entries(stack, fork))
        for path in transcripts(engine_home(stack, fork)):
            assert key not in path.read_text(encoding="utf-8")
        await close(api, fork)
        await close(api, source)


def _workspace_files(stack: TaiStack, session_id: str) -> dict[str, str]:
    """The text of each file of the session's workspace, by its path there, but the platform's marker at its root,
    which names the session."""
    files = files_under(session_workspace(stack, session_id))
    return {path: text for path, text in files.items() if path != SESSION_MARKER_NAME}


async def test_a_copy_is_made_on_the_source_s_home_alone_and_leaves_nothing_there(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq)
    await said(api, llm_stub, source, "one", "two")
    claude_code_running(stack, source, 0)
    home = engine_home(stack, source)
    workspace = files_under(session_workspace(stack, source))
    store = {path: path.read_bytes() for path in transcripts(home)}
    leftover = copy_store.projects_path(home) / "-left" / conversation_files.transcript_name("left")
    leftover.parent.mkdir(parents=True)
    leftover.write_text("left by a copy that never ended\n", encoding="utf-8")

    fork = await forked(api, source)
    assert copied(stack, fork) == ["one", "reply to one", "two", "reply to two"]
    assert not copy_store.store_path(home).exists()
    assert {path: path.read_bytes() for path in transcripts(home)} == store
    assert files_under(session_workspace(stack, source)) == workspace
    assert _workspace_files(stack, fork) == _workspace_files(stack, source)
    await close(api, fork)
    await close(api, source)


async def test_the_new_home_keeps_the_copy_s_id_and_no_turn_and_its_first_turn_goes_on_with_the_copy(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq)
    await said(api, llm_stub, source, "one", "two")
    fork = await forked(api, source)
    home = engine_home(stack, fork)
    copy_id = kept_conversation(home)
    assert copy_id is not None
    assert copy_id != kept_conversation(engine_home(stack, source))
    assert [path.name for path in transcripts(home)] == [conversation_files.transcript_name(copy_id)]
    assert ledger(home) == []

    await said(api, llm_stub, fork, "three")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "two", "reply to two", "three"]
    assert (kept_conversation(home), conversation(home)[-2:]) == (copy_id, ["three", "reply to three"])
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_source_whose_engine_never_started_writes_the_engine_s_code_and_copies_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq)
    await said(api, llm_stub, source, "one")
    home = engine_home(stack, source)
    shutil.rmtree(home / "engine")
    fork = await forked(api, source)
    assert_engine_code_written(home)
    assert copied(stack, fork) == ["one", "reply to one"]
    await close(api, fork)
    await close(api, source)


@pytest.mark.needs("kind:storage")
async def test_a_fork_s_first_build_writes_the_template_s_files_over_the_copied_workspace(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    source = await opened(
        api,
        await template(
            api,
            uniq,
            kind=CLAUDE_CODE,
            instructions="v1",
            skills=[{"name": "notes", "source": await stored_folder(api, uniq, {"SKILL.md": "Write notes."})}],
            kind_folders=[{"name": "kept", "source": await stored_folder(api, uniq, {"plugin.json": "{}"})}],
            kind_settings={"slash_commands": {"tidy": "Tidy up."}},
        ),
    )
    await file_put(api, source, ".claude/commands/mine.md", b"My own command.")
    fork = await forked(api, source)

    assert _workspace_files(stack, fork) == _workspace_files(stack, source)
    assert files_under(session_workspace(stack, fork) / ".claude") == {
        "skills/notes/SKILL.md": "Write notes.",
        "commands/tidy.md": "Tidy up.",
        "commands/mine.md": "My own command.",
    }
    assert files_under(engine_home(stack, fork) / "plugins") == {"kept/plugin.json": "{}"}
    await close(api, fork)
    await close(api, source)
