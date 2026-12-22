"""Fixture tool module: a tool whose reply the test releases, and one with a reply of a given size.

``held_reply`` sets ``ENTERED`` once its body runs and answers only after the test sets
``RELEASE``, so a test can act while the call is in flight; it sets ``ANSWERED`` as its body
returns. ``sized_reply`` sets ``SIZED_ENTERED`` as its body runs and answers at once with a
text of the size asked. A boot re-imports this module, so a test reads the events from
``sys.modules`` after the served app has booted.
"""

import asyncio

from tai42_contract.app import tai42_app
from tai42_kit.time_testing import park_until

ENTERED = asyncio.Event()
RELEASE = asyncio.Event()
ANSWERED = asyncio.Event()
SIZED_ENTERED = asyncio.Event()


@tai42_app.tools.tool
async def held_reply(text: str) -> str:
    """Answer ``text`` once the test releases the call."""
    ENTERED.set()
    await park_until(RELEASE)
    ANSWERED.set()
    return text


@tai42_app.tools.tool
async def sized_reply(size: int) -> str:
    """Answer a text of ``size`` characters."""
    SIZED_ENTERED.set()
    return "x" * size
