"""The platform's lookups answering the engine and way hosts of the ``claude_code`` kind's headless set.

A session's create resolves its engine hosts and its way hosts and refuses one that does not resolve; no case of the
set may wait on a vendor's name or on a placeholder's. Each name here, the sign-in kind's way hosts among them,
resolves to a documentation address (TEST-NET-3), which is public; every other name resolves as the host does. A
manifest activates it by naming this module in ``lifecycle_modules`` after the sign-in kind's, whose answers these
take the place of; the answers hold for the process's life, from the module's import.
"""

from __future__ import annotations

from typing import Final

from tai42_e2e_fixtures.platform_resolving import answer_for_the_process
from tai42_e2e_fixtures.signin_way_hosts_resolving import SIGNIN_WAY_HOST_ADDRESSES

CLAUDE_CODE_HOST_ADDRESSES: Final = {
    **SIGNIN_WAY_HOST_ADDRESSES,
    "api.anthropic.com": "203.0.113.51",
    "platform.claude.com": "203.0.113.52",
    "oauth2.googleapis.com": "203.0.113.53",
    "www.googleapis.com": "203.0.113.54",
    "claude.googleapis.com": "203.0.113.55",
    "login.microsoftonline.com": "203.0.113.56",
    "models.acme.test": "203.0.113.57",
    "gateway.acme.test": "203.0.113.58",
    "acme.services.ai.azure.com": "203.0.113.59",
    "bedrock-runtime.eu-west-1.amazonaws.com": "203.0.113.60",
    "bedrock-mantle.eu-west-1.api.aws": "203.0.113.61",
    "aiplatform.googleapis.com": "203.0.113.62",
    "aiplatform.us.rep.googleapis.com": "203.0.113.63",
    "us-east5-aiplatform.googleapis.com": "203.0.113.64",
    "europe-west1-aiplatform.googleapis.com": "203.0.113.65",
}

answer_for_the_process(CLAUDE_CODE_HOST_ADDRESSES)
