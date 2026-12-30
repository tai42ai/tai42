"""A document's ``!ENV`` markers resolved against the settings env in force."""

from __future__ import annotations

import pytest
from tai42_kit.settings import judged_settings_env
from tai42_kit.utils.data import load_manifest

from tai42_skeleton.config.marker_resolution import resolved_document
from tai42_skeleton.manifest.refusals import InvalidManifestError


@pytest.mark.parametrize(
    ("marker", "value"),
    [
        ("!ENV ${P}", "judged"),
        ('"!ENV ${P}"', "judged"),
        ("!ENV ${P:}", "judged"),
        ("!ENV ${ABSENT:}", ""),
        ("!ENV ${ABSENT}", "N/A"),
    ],
)
def test_a_document_resolves_under_the_env_that_is_judged(
    monkeypatch: pytest.MonkeyPatch, marker: str, value: str
) -> None:
    monkeypatch.setenv("P", "process")
    document = load_manifest(f"a: {marker}\nb:\n  - {marker}\n  - kept\n")

    with judged_settings_env({"P": "judged"}):
        assert resolved_document(document, "the manifest") == {"a": value, "b": [value, "kept"]}


def test_a_value_its_tag_does_not_take_is_refused_without_the_value() -> None:
    document = load_manifest("a: !ENV tag:yaml.org,2002:int ${P}\n")

    with judged_settings_env({"P": "s3cret"}), pytest.raises(InvalidManifestError) as refused:
        resolved_document(document, "the manifest")

    assert str(refused.value) == "the manifest holds a value its YAML tag does not take (ValueError)"
