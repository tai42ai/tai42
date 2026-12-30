"""One call in its child process: its error, its bounds, its end, and what it leaves alone."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tai42_kit.process_testing import process_is_gone
from tai42_kit.time_testing import poll_until

from ._runner import Runner, call_params, serving


async def _pid_in(path: Path) -> int:
    await poll_until(lambda: path.exists() and path.read_text().endswith("\n"))
    return int(path.read_text())


async def test_an_exception_names_the_innermost_line_of_the_module(tmp_path: Path) -> None:
    code = """\
        import json

        def _read(text):
            return json.loads(text)

        def reads(text: str):
            return _read(text)

        def exits():
            raise SystemExit("done")

        async def waits():
            raise KeyError("x")

        def undecodable():
            raise ValueError("a\\udcff")
    """
    async with serving(tmp_path, code) as runner:
        text = await runner.error("reads", {"text": "{"})
        assert text.startswith("JSONDecodeError: Expecting property name")
        assert text.endswith(" (tool.py line 4 in _read)")
        assert await runner.error("exits") == "SystemExit: done (tool.py line 10 in exits)"
        assert await runner.error("waits") == "KeyError: 'x' (tool.py line 13 in waits)"
        assert await runner.error("undecodable") == "ValueError: a? (tool.py line 16 in undecodable)"


async def test_what_the_code_and_its_processes_print_stays_off_the_protocol(tmp_path: Path) -> None:
    code = """
        import os, subprocess, sys
        print("at the load")
        subprocess.run(["echo", "from a process at the load"])

        def prints() -> str:
            print("from the call")
            os.write(1, b"from the descriptor\\n")
            subprocess.run(["echo", "from a process"])
            return sys.stdin.read()
    """
    async with serving(tmp_path, code) as runner:
        assert await runner.value("prints") == ""
        lines = ("at the load", "from a process at the load", "from the call", "from the descriptor", "from a process")
        await poll_until(lambda: all(f"{line}\n" in runner.stderr for line in lines))
        assert runner.stderr.count("at the load\n") == 2
        assert runner.not_messages == []


async def test_a_call_at_its_deadline_is_ended_with_every_process_of_its_group(tmp_path: Path) -> None:
    code = """
        import subprocess, time
        from pathlib import Path

        def hangs():
            started = subprocess.Popen(["sleep", "600"])
            Path("pid").write_text(f"{started.pid}\\n")
            time.sleep(600)

        def answers() -> int:
            return 1
    """
    async with serving(tmp_path, code) as runner:
        assert await runner.error("hangs", call_seconds=1.5) == "hangs did not finish within 1.5 s and was ended"
        assert await process_is_gone(await _pid_in(tmp_path / "pid"))
        assert await runner.value("answers") == 1


async def test_a_whole_deadline_is_shown_without_its_fraction(tmp_path: Path) -> None:
    async with serving(tmp_path, "import time\ndef hangs():\n    time.sleep(600)\n") as runner:
        assert await runner.error("hangs", call_seconds=1) == "hangs did not finish within 1 s and was ended"


async def test_a_process_a_call_started_ends_with_the_call(tmp_path: Path) -> None:
    code = """
        import asyncio, subprocess, time

        def starts() -> int:
            return subprocess.Popen(["sleep", "600"]).pid

        async def leaves_a_thread() -> int:
            asyncio.get_running_loop().run_in_executor(None, time.sleep, 600)
            return 1
    """
    async with serving(tmp_path, code) as runner:
        assert await process_is_gone(await runner.value("starts"))
        assert await runner.value("leaves_a_thread") == 1


async def test_a_result_over_the_bound_fails_the_call(tmp_path: Path) -> None:
    code = "def text(size: int):\n    return 'x' * size\n"
    async with serving(tmp_path, code, result_max_bytes=1000) as runner:
        frame = len('{"content":[{"type":"text","text":""}],"isError":false}')
        assert len((await runner.call("text", {"size": 1000 - frame}))["content"][0]["text"]) == 1000 - frame
        assert await runner.error("text", {"size": 1001 - frame}) == "the result is 1001 bytes; the bound is 1000"


async def test_a_large_result_and_large_arguments_arrive_whole(tmp_path: Path) -> None:
    async with serving(tmp_path, "def same(text: str):\n    return text\n", result_max_bytes=1 << 22) as runner:
        text = "é" * (1 << 20)
        assert (await runner.call("same", {"text": text}))["content"][0]["text"] == text


@pytest.mark.parametrize("ending", ["os.kill(os.getpid(), signal.SIGKILL)", "os._exit(0)"])
async def test_a_child_that_dies_fails_its_call_alone(tmp_path: Path, ending: str) -> None:
    code = f"""
        import os, signal, subprocess

        def dies():
            subprocess.Popen(["sleep", "600"])
            {ending}

        def answers() -> int:
            return 1
    """
    async with serving(tmp_path, code) as runner:
        assert await runner.error("dies") == "dies ended before it answered"
        assert await runner.value("answers") == 1


async def test_calls_run_side_by_side_and_share_nothing_but_the_directory(tmp_path: Path) -> None:
    code = """
        import time
        from pathlib import Path

        seen = []

        def waits(name: str) -> list[str]:
            seen.append(name)
            while not Path("go").exists():
                time.sleep(0.01)
            return seen

        def goes() -> list[str]:
            Path("go").touch()
            return seen
    """
    async with serving(tmp_path, code) as runner:
        waiting = [asyncio.create_task(runner.value("waits", {"name": name})) for name in ("a", "b")]
        assert await runner.value("goes") == []
        assert await asyncio.gather(*waiting) == [["a"], ["b"]]


async def _hanging(runner: Runner, directory: Path) -> tuple[int, int]:
    """The request id and the pid of a call that hangs."""
    number, _ = runner.start("tools/call", call_params("hangs"))
    return number, await _pid_in(directory / "pid")


_HANGS = """
    import os, time
    from pathlib import Path

    def hangs():
        Path("pid").write_text(f"{os.getpid()}\\n")
        time.sleep(600)

    def answers() -> int:
        return 1
"""


async def test_a_cancelled_call_ends_its_child(tmp_path: Path) -> None:
    async with serving(tmp_path, _HANGS) as runner:
        number, pid = await _hanging(runner, tmp_path)
        runner.notify("notifications/cancelled", {"requestId": number})
        assert await process_is_gone(pid)
        assert await runner.value("answers") == 1


async def test_a_call_ends_with_the_runner(tmp_path: Path) -> None:
    async with serving(tmp_path, _HANGS) as runner:
        _, pid = await _hanging(runner, tmp_path)
        runner.process.kill()
        assert await process_is_gone(pid)


async def test_the_runner_forks_with_no_other_thread(tmp_path: Path) -> None:
    code = """
        import os, threading

        _threads = []
        os.register_at_fork(before=lambda: _threads.append(threading.active_count()))

        def threads() -> list[int]:
            return _threads
    """
    async with serving(tmp_path, code) as runner:
        await runner.tools()
        assert await runner.value("threads") == [1]
        assert await runner.value("threads") == [1, 1]
