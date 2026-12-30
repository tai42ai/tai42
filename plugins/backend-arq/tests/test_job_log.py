"""What arq's own log says of a dispatched tool's job, through a real worker and the kit's record redaction."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.connections import ArqRedis
from tai42_contract.secrets import SecretText
from tai42_kit.logging import install_record_redaction, redaction

from tai42_backend_arq.settings import arq_settings

from .conftest import StubApp, built_worker

_VALUE = "s3cr3t-value"
_WORKER_LOGGER = "arq.worker"

# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
pytestmark = pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")


@pytest.fixture(autouse=True)
def _process_redaction(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Redact every record of the process, as a backend process does, with the redactors a test's worker registers."""
    saved_factory = logging.getLogRecordFactory()
    monkeypatch.setattr(redaction, "_SCOPE", redaction._SCOPE)
    monkeypatch.setattr(redaction, "_RECORD_REDACTORS", redaction._Registry())
    install_record_redaction(scope="process")
    caplog.set_level(logging.DEBUG, logger=_WORKER_LOGGER)
    try:
        yield
    finally:
        logging.setLogRecordFactory(saved_factory)


def _replace_variable(name: str, value: SecretText) -> str:
    raise NotImplementedError


async def _drain_burst() -> None:
    async with built_worker("--burst") as runtime:
        await asyncio.wait_for(runtime.run_on_loop(), 5)


def _lines(caplog: pytest.LogCaptureFixture, job_id: str) -> list[str]:
    """arq's lines on the job, each without the seconds it starts with."""
    messages = [record.getMessage() for record in caplog.records if record.name == _WORKER_LOGGER]
    return [re.sub(r"^ *\d+\.\d\ds ", "", message) for message in messages if job_id in message]


async def test_the_start_line_of_a_tool_job_hides_its_arguments_and_the_tool_receives_them(
    stub_app: StubApp, queue: ArqRedis, bind_pool: Any, caplog: pytest.LogCaptureFixture
) -> None:
    bind_pool(queue)
    stub_app.tools.reply.return_value = "saved"
    async_task: Any = next(
        extension
        for extension in stub_app.extensions.registered["async_task"]
        if getattr(extension, "__name__", None) == "async_task"
    )
    branch = async_task(_replace_variable, "replace_variable", "Replace a variable.")
    job_id = (await branch(name="KEY", value=_VALUE))["task_id"]

    await _drain_burst()

    assert _lines(caplog, job_id) == [
        f"→ {job_id}:tool_execution([secret])",
        f"← {job_id}:tool_execution ● 'saved'",
    ]
    assert _VALUE not in caplog.text
    stub_app.tools.reply.assert_awaited_once_with("replace_variable", {"name": "KEY", "value": _VALUE})


@pytest.mark.parametrize("value", [_VALUE, f"{_VALUE}) try=7", _VALUE * 20], ids=["short", "tail in it", "cut by arq"])
async def test_the_start_line_keeps_its_try_and_its_delay(
    queue: ArqRedis, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    arguments: dict[str, Any] = {arq_settings().tool_name_arg: "t", "value": value}
    job = await queue.enqueue_job(
        "tool_execution",
        _job_try=2,
        _defer_until=datetime.now(UTC) - timedelta(seconds=5),
        **arguments,
    )
    assert job is not None

    await _drain_burst()

    start, failed = _lines(caplog, job.job_id)
    assert re.fullmatch(rf"→ {job.job_id}:tool_execution\(\[secret\]\) try=2 delayed=\d+\.\d\ds", start)
    assert failed.startswith(f"! {job.job_id}:tool_execution failed, JobRunCutError: ")
    assert _VALUE not in caplog.text


async def test_the_start_line_of_another_job_function_shows_its_arguments(
    queue: ArqRedis, caplog: pytest.LogCaptureFixture
) -> None:
    job = await queue.enqueue_job("task_scheduler", "every-minute")
    assert job is not None

    await _drain_burst()

    assert _lines(caplog, job.job_id)[0] == f"→ {job.job_id}:task_scheduler('every-minute')"
