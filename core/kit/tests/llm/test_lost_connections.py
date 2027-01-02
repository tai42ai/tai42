"""A chat provider that cannot be reached, or hangs up, leaves it not known whether the request was run."""

import asyncio
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import import_module
from typing import Any

import pytest
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.tools.retry import FailureState, raised_state

from tai42_kit.llm import models

from ._provider_stub import PROVIDERS, VENDOR_IMPORT_WARNINGS

# Importing the module registers the error kinds.
import_module("tai42_kit.clients.error_kinds")

pytestmark = VENDOR_IMPORT_WARNINGS

# Hugging Face's and Ollama's clients take no number of tries.
_ONE_TRY = {provider: {"max_retries": 0} for provider in PROVIDERS if provider not in ("huggingface", "ollama")}


@asynccontextmanager
async def _nobody_listening() -> AsyncIterator[str]:
    with socket.socket() as held:
        # Bound and never listening: the port refuses, and nobody else can take it.
        held.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{held.getsockname()[1]}"


@asynccontextmanager
async def _hanging_up() -> AsyncIterator[str]:
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.close()

    async with await asyncio.start_server(hang_up, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


@asynccontextmanager
async def _hanging_up_inside_the_answer() -> AsyncIterator[str]:
    async def answer_in_part(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 500\r\n\r\n{")
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(answer_in_part, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


@pytest.mark.parametrize("server", [_nobody_listening, _hanging_up, _hanging_up_inside_the_answer])
@pytest.mark.parametrize("provider", sorted(PROVIDERS))
async def test_a_lost_connection_is_unavailable_and_leaves_the_run_not_known(provider: str, server: Any) -> None:
    async with server() as url:
        llm = models._build_llm(provider, model="m", **PROVIDERS[provider][0](url), **_ONE_TRY.get(provider, {}))
        with pytest.raises(Exception) as raised:  # noqa: PT011 - each provider's client raises its own class; its kind is read below
            await llm.ainvoke("go")
    assert error_kind(raised.value) is ErrorKind.UNAVAILABLE
    assert raised_state(raised.value) is FailureState.NOT_KNOWN


def test_the_error_kinds_import_without_the_optional_http_libraries() -> None:
    # A name that holds ``None`` is a module that is not installed.
    code = "import sys; sys.modules.update(httpx2=None, aiohttp=None); import tai42_kit.clients.error_kinds"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
