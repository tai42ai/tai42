"""The destructive operations' tool faces are the same whether a process mounts no router or every router."""

from __future__ import annotations

import json
import subprocess
import sys

_MOUNT_NONE = ""
_MOUNT_ALL = "load_all_routes()"

_SURFACE = """
import importlib
import json
from types import SimpleNamespace

from tai42_contract.app import tai42_app
from tai42_contract.manifest import ApiToolsConfig

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.route_registry import load_all_routes
from tai42_skeleton.operations import operation_leaf_modules, operation_registry, project_operations
from tests._fakes.projected_tools import ProjectedToolsRecorder

tai42_app.bind(app)
for module in operation_leaf_modules():
    importlib.import_module(module)
{mount}


def faces(config):
    tools = ProjectedToolsRecorder()
    project_operations(SimpleNamespace(tools=tools), config, registry=operation_registry)
    return tools.registered


everything = ApiToolsConfig(include=sorted(operation_registry.face_names()))
print(
    json.dumps(
        {{
            "routed": sorted(op.face_name for op in operation_registry.all() if op.route_template is not None),
            "deletes": sorted(op.face_name for op in operation_registry.all() if op.http_method == "DELETE"),
            "withheld_surface": sorted(faces(ApiToolsConfig(expose_destructive=False))),
            "hinted": sorted(
                name
                for name, tool in faces(everything).items()
                if tool["annotations"] is not None and tool["annotations"].destructiveHint
            ),
        }}
    )
)
"""


def _surface_in_a_clean_process(mount: str) -> dict[str, list[str]]:
    result = subprocess.run(
        [sys.executable, "-c", _SURFACE.format(mount=mount)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_a_destructive_operation_is_withheld_and_hinted_whichever_routers_are_mounted() -> None:
    unmounted = _surface_in_a_clean_process(_MOUNT_NONE)
    mounted = _surface_in_a_clean_process(_MOUNT_ALL)
    assert unmounted["routed"] == []
    deletes = set(mounted["deletes"])
    assert "unregister_hook" in deletes

    assert sorted(deletes & set(unmounted["withheld_surface"])) == []
    assert unmounted["withheld_surface"] == mounted["withheld_surface"]

    assert sorted(deletes - set(unmounted["hinted"])) == []
    assert unmounted["hinted"] == mounted["hinted"]
