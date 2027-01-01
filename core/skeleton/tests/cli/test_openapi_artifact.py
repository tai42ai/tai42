"""The committed OpenAPI artifact equals a fresh build.

A route or response-model change that forgets to regenerate ``schemas/openapi.json`` reds
here, and so does an ``info.version`` other than the running package version.
"""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.resources import files

from tai42_skeleton.cli.openapi import build_openapi_spec, openapi_json


def _committed() -> dict:
    return json.loads(files("tai42_skeleton").joinpath("schemas/openapi.json").read_text(encoding="utf-8"))


def _fresh_in_a_clean_process() -> dict:
    """A fresh build in its own interpreter, so no route a test registered reaches the comparison."""
    code = (
        "import sys\n"
        "from tai42_skeleton.cli.openapi import build_openapi_spec, openapi_json\n"
        "sys.stdout.write(openapi_json(build_openapi_spec()))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_committed_artifact_matches_a_fresh_build() -> None:
    assert _fresh_in_a_clean_process() == _committed(), (
        "the committed OpenAPI artifact is stale — regenerate with "
        "`tai openapi --out core/skeleton/src/tai42_skeleton/schemas/openapi.json`"
    )


def test_the_artifact_is_canonical_json() -> None:
    spec = build_openapi_spec()
    text = openapi_json(spec)
    assert text == json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_the_spec_states_its_scope() -> None:
    assert build_openapi_spec()["info"]["description"].endswith(
        "The platform's core routes. Plugin routes are published by each plugin."
    )


def test_the_record_writes_say_the_whole_body_is_the_document_or_the_patch() -> None:
    record = build_openapi_spec()["paths"]["/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"]
    assert "whole body is the document itself" in record["put"]["description"]
    assert "whole body is the patch itself" in record["patch"]["description"]


def test_the_resource_read_says_which_method_renders() -> None:
    doors = build_openapi_spec()["paths"]["/api/resources/get"]
    for method in ("get", "post"):
        text = " ".join(doors[method]["description"].split())
        assert "The ``POST /api/resources/get`` door renders." in text
        assert "answers the loaded content unrendered. Text is what the loader reads from the stored file" in text
