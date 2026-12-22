"""The platform's lookups answering the names the sign-in kind's way expands to, every other name as the host does.

A session's create resolves its way hosts and refuses one that does not resolve; the kind's names end in
the reserved ``.test`` domain, which no resolver answers. Each name here resolves to a documentation address
(TEST-NET-3), which is public; a name not listed here still does not resolve. A manifest activates it by naming
this module in ``lifecycle_modules``; the answers hold for the process's life, from the module's import.
"""

from __future__ import annotations

from typing import Final

from tai42_e2e_fixtures.platform_resolving import answer_for_the_process

SIGNIN_WAY_HOST_ADDRESSES: Final = {
    "api.eu.signin.e2e.test": "203.0.113.31",
    "api.us.signin.e2e.test": "203.0.113.32",
    "api.ap.signin.e2e.test": "203.0.113.33",
    "gw.signin.e2e.test": "203.0.113.34",
    "team.signin.e2e.test": "203.0.113.35",
    "solo.signin.e2e.test": "203.0.113.36",
}

answer_for_the_process(SIGNIN_WAY_HOST_ADDRESSES)
