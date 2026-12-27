"""A state template's jq file, driven end to end over ``core_stack``.

A template installs as ``{"document", "jq"}`` through ``PUT /api/state-templates/{name}`` and reads
back in that shape through ``GET``, the jq file as the text it rendered to at the upload: its
``template_jq`` bodies are one-line calls of the defs its jq file defines, handing each def the
variables its door provides as arguments. The file joins the jq library at the place the
platform derives from the template's name, so the programs evaluate through
``…/template-jq/{program}``. A replace without the jq file is verified against the library
without that file and refused while the document still calls its defs, writing nothing; the
template's delete removes its file from the library with the document, so a template calling its
defs is refused after it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.stack import TaiStack


@pytest.mark.needs("kind:states", "kind:storage")
async def test_a_template_jq_file_installs_evaluates_and_leaves_with_its_template(
    core_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = core_stack.api()
    state = uniq("status")
    template = uniq("counted-tmpl").replace("_", "-")
    # A def name is global across the jq library, so each run's defs carry their own prefix.
    prefix = uniq("counted")
    jq_file = (
        f"def {prefix}_add($input): "
        f'[{{op: "set_by_key", path: ["items"], key_field: "id", value: $input}}];\n'
        f"def {prefix}_at_least($params): ((.items // []) | length) >= $params.min;\n"
    )
    document = {
        "kind": "state-template",
        "name": template,
        "schema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
            },
        },
        "regimes": [{"path": ["items"], "regime": "composing"}],
        "template_jq": {
            "add": {"purpose": "update", "writes": [["items"]], "jq": {"content": f"{prefix}_add($input)"}},
            "at_least": {"purpose": "input", "params": ["min"], "jq": {"content": f"{prefix}_at_least($params)"}},
        },
    }

    await api.put(
        f"/api/states/{state}",
        json={
            "declaration": {
                "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
                "subject_kinds": ["thread"],
                "default_subject_kind": "thread",
            }
        },
    )
    saved = await api.put(f"/api/state-templates/{template}", json={"document": document, "jq": jq_file})
    # A jq file is stored as it renders, and a render drops the text's last newline.
    stored_jq = jq_file.removesuffix("\n")
    # The response is the document; the read answers the upload's shape, its jq file read from its derived place.
    assert saved["template_jq"]["add"]["jq"] == {"content": f"{prefix}_add($input)"}
    read = await api.get(f"/api/state-templates/{template}")
    assert read["document"]["template_jq"] == saved["template_jq"]
    assert read["jq"] == stored_jq

    # -- the template's programs evaluate through the defs of its jq file -------
    await api.put(f"/api/states/{state}/attachments/{template}", json={"path": ["box"]})
    record = f"/api/states/{state}/records/agent/a-42/thread/t1"
    applied = await api.post(f"{record}/template-jq/add", json={"input": {"id": "a-42"}})
    assert applied["data"]["box"]["items"] == [{"id": "a-42"}]
    assert (await api.get(f"{record}/template-jq/at_least?min=1"))["value"] is True
    assert (await api.get(f"{record}/template-jq/at_least?min=2"))["value"] is False

    # -- a replace without the jq file is refused while the document calls its defs --
    refused = await api.request_raw("PUT", f"/api/state-templates/{template}?replace=true", json={"document": document})
    assert refused.status_code == 422, refused.text
    assert f"{prefix}_" in refused.text
    assert "is not defined" in refused.text
    # Nothing was written: the file stays and the programs still evaluate through it.
    assert (await api.get(f"/api/state-templates/{template}"))["jq"] == stored_jq
    assert (await api.get(f"{record}/template-jq/at_least?min=1"))["value"] is True

    # -- the template's delete removes its jq file with the document -------------
    await api.delete(f"/api/states/{state}/attachments/{template}", json={"migration": {"program": "del(.box)"}})
    await api.delete(f"/api/state-templates/{template}")
    await api.get(f"/api/state-templates/{template}", expect=404)
    calling = {**document, "name": uniq("calling-tmpl").replace("_", "-")}
    refused = await api.request_raw("PUT", f"/api/state-templates/{calling['name']}", json={"document": calling})
    assert refused.status_code == 422, refused.text
    assert f"{prefix}_" in refused.text
    assert "is not defined" in refused.text
