"""What the runner makes of ``tool.py``: its tools, what they answer, and a file it cannot load."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from ._runner import load_failure, serving


async def test_the_public_functions_the_module_defines_are_the_tools(tmp_path: Path) -> None:
    code = """
        from textwrap import dedent

        def second() -> int:
            return 0

        def first() -> int:
            return 1

        def second() -> int:
            return 2

        def _helper() -> int:
            return 3

        class Thing:
            pass

        CONSTANT = 4
    """
    async with serving(tmp_path, code) as runner:
        assert [tool["name"] for tool in await runner.tools()] == ["second", "first"]
        assert await runner.value("second") == 2


async def test_a_tool_is_described_by_its_docstring_and_hints(tmp_path: Path) -> None:
    code = '''
        from __future__ import annotations
        from typing import Literal

        def count(text: str, unit: Literal["word", "line"] = "word", extra=None) -> int:
            """Count the words
            of a text.

            Longer words about it.

            Args:
                text: The text to count.
                unit: What to count.
            """
            return len(text.split())

        def bare(anything):
            return anything
    '''
    async with serving(tmp_path, code) as runner:
        count, bare = await runner.tools()
        assert count["description"] == "Count the words\nof a text."
        assert count["inputSchema"]["required"] == ["text"]
        assert count["inputSchema"]["additionalProperties"] is False
        properties = count["inputSchema"]["properties"]
        assert properties["text"] == {"type": "string", "description": "The text to count."}
        assert properties["unit"]["description"] == "What to count."
        assert properties["unit"]["enum"] == ["word", "line"]
        assert "type" not in properties["extra"]
        assert "description" not in bare
        assert bare["inputSchema"]["properties"] == {"anything": {}}
        assert "unknown" in await runner.error("count", {"text": "a", "unknown": 1})
        assert "ValidationError" in await runner.error("count", {})


async def test_a_result_is_what_the_library_makes_of_the_value(tmp_path: Path) -> None:
    code = """
        from dataclasses import dataclass
        from pydantic import BaseModel

        class Model(BaseModel):
            words: int
            note: str | None = None

        @dataclass
        class Record:
            words: int

        def model(given: Model) -> Model:
            return Model(words=given.words + 1)

        def record() -> Record:
            return Record(words=2)

        def numbers() -> list[int]:
            return [1, 2]

        def nothing() -> None:
            pass

        def text(value):
            return value

        async def waited() -> str:
            import asyncio
            await asyncio.sleep(0)
            return "waited"

        def own_loop() -> str:
            import asyncio
            return asyncio.run(waited())
    """
    async with serving(tmp_path, code) as runner:
        model = await runner.call("model", {"given": {"words": 1}})
        assert model["structuredContent"] == {"words": 2, "note": None}
        assert (await runner.call("record"))["structuredContent"] == {"words": 2}
        numbers = await runner.call("numbers")
        assert numbers["structuredContent"] == {"result": [1, 2]}
        assert numbers["_meta"]["fastmcp"]["wrap_result"] is True
        assert (await runner.call("nothing"))["content"] == []
        text = await runner.call("text", {"value": "plain"})
        assert text["content"] == [{"type": "text", "text": "plain"}]
        assert "structuredContent" not in text
        assert (await runner.call("text", {"value": {"a": None}}))["structuredContent"] == {"a": None}
        assert await runner.value("waited") == "waited"
        assert await runner.value("own_loop") == "waited"


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("def f(:\n    pass\n", "SyntaxError: invalid syntax (tool.py, line 1)"),
        (
            "import json\nimport no_such_package\n",
            "ModuleNotFoundError: No module named 'no_such_package' (tool.py line 2)",
        ),
        ("import json\n\njson.loads('{')\n", None),
        ("def _f():\n    raise ValueError('bad')\n\n_f()\n", "ValueError: bad (tool.py line 2)"),
        ("raise SystemExit(3)\n", "SystemExit: 3 (tool.py line 1)"),
        ("raise ValueError\n", "ValueError (tool.py line 1)"),
        (
            "from json import loads\n\ndef _f():\n    pass\n",
            "tool.py defines no tool: a tool is a top-level function whose name does not start with _",
        ),
        ("def f(*given):\n    pass\n", "ValueError: Functions with *args are not supported as tools"),
        (
            "from tai42_code_tool import call\ncall('a')\n",
            "ToolError: a was called outside a tool's call (tool.py line 2)",
        ),
    ],
)
async def test_a_module_that_does_not_load_answers_the_first_request_with_its_failure(
    tmp_path: Path, code: str, text: str | None
) -> None:
    failure = await load_failure(tmp_path, code)
    if text is None:
        assert failure.startswith("JSONDecodeError: ")
        assert failure.endswith(" (tool.py line 3)")
    else:
        assert failure == text


async def test_a_hint_that_is_no_schema_fails_the_load_with_the_librarys_text(tmp_path: Path) -> None:
    failure = await load_failure(tmp_path, "class Thing:\n    pass\n\ndef f(thing: Thing):\n    pass\n")
    assert failure.startswith("PydanticSchemaGenerationError: Unable to generate pydantic-core schema for ")
    assert "(tool.py line" not in failure


async def test_a_process_the_code_starts_imports_its_module_and_the_runner(tmp_path: Path) -> None:
    code = """
        import multiprocessing
        import subprocess
        import sys
        from concurrent.futures import ProcessPoolExecutor

        def _square(number: int) -> int:
            return number * number

        def squares() -> list[int]:
            with ProcessPoolExecutor(2, multiprocessing.get_context("spawn")) as pool:
                return list(pool.map(_square, range(4)))

        def imports() -> int:
            return subprocess.run([sys.executable, "-c", "import tool, tai42_code_tool"]).returncode
    """
    async with serving(tmp_path, code, placed=True) as runner:
        assert await runner.value("imports") == 0, runner.stderr
        assert await runner.value("squares") == [0, 1, 4, 9]


async def test_the_module_s_file_is_the_one_it_was_loaded_from(tmp_path: Path) -> None:
    code = """
        from pathlib import Path
        from pydantic import BaseModel, ConfigDict

        VERSION = len(Path(__file__).read_text())

        class Box(BaseModel):
            model_config = ConfigDict(use_attribute_docstrings=True)

            width: int
            \"\"\"How wide it is.\"\"\"

        def version() -> int:
            return VERSION

        def measure(box: Box) -> int:
            return box.width
    """
    async with serving(tmp_path, code, placed=True) as runner:
        assert await runner.value("version") == len(textwrap.dedent(code))
        [measure] = [tool for tool in await runner.tools() if tool["name"] == "measure"]
        assert "How wide it is." in json.dumps(measure["inputSchema"])


async def test_a_failure_names_the_module_s_line_wherever_its_file_is_kept(tmp_path: Path) -> None:
    code = "def raises():\n    raise ValueError('bad')\n"
    async with serving(tmp_path, code, placed=True) as runner:
        assert await runner.error("raises") == "ValueError: bad (tool.py line 2 in raises)"


async def test_a_load_s_failure_names_the_module_s_line_wherever_its_file_is_kept(tmp_path: Path) -> None:
    failure = await load_failure(tmp_path, "raise ValueError('bad')\n", placed=True)
    assert failure == "ValueError: bad (tool.py line 1)"
