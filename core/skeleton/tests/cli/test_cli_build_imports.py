"""Building the ``tai`` command with the server installed loads none of the server.

The ``tai.commands`` entry point mounts every server command when the CLI is built, so
every ``tai`` invocation, the remote ones and ``--help`` included, pays whatever the
command modules import at their top. The server itself is imported only by the command
that runs it.
"""

from __future__ import annotations

import json
import subprocess
import sys

# Modules that make up the running server: the app singleton and its builder, the ASGI
# factory, the serve and backend runtimes, and the web stack they bring in.
_SERVER_MODULES = (
    "tai42_skeleton.app.instance",
    "tai42_skeleton.app.build",
    "tai42_skeleton.app.server",
    "tai42_skeleton.asgi",
    "tai42_skeleton.cli.mcp_app",
    "tai42_skeleton.cli.backend_runtime",
    "fastmcp",
    "uvicorn",
)


def test_building_the_cli_imports_no_server_module() -> None:
    probe = (
        "import json, sys\n"
        "import tai42_cli.app\n"
        f"print(json.dumps([m for m in {list(_SERVER_MODULES)!r} if m in sys.modules]))\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)

    assert json.loads(result.stdout.strip().splitlines()[-1]) == []
