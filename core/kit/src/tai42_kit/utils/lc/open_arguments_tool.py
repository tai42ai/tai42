"""A LangChain tool whose arguments keep their own names, whatever the names are."""

from collections.abc import Awaitable, Callable
from typing import Any, cast, override

from langchain_core.tools import StructuredTool


class OpenArgumentsTool(StructuredTool):
    """A ``StructuredTool`` over a ``coroutine`` that takes any keyword: it gets every argument the tool is given.

    ``StructuredTool`` keeps ``config`` and ``run_manager`` for itself, in the parameters of its own ``_arun``. This
    one names none, so nothing is kept from the arguments and nothing of the library's is added to them.
    """

    @override
    async def _arun(self, /, *args: Any, **kwargs: Any) -> Any:
        return await cast("Callable[..., Awaitable[Any]]", self.coroutine)(*args, **kwargs)
