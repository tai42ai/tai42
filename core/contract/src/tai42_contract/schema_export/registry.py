"""The served-document registry, the bundle builder, and the bundle's on-disk form.

:data:`SERVED_DOCUMENTS` is EXPLICIT — an ordered published-name → model mapping —
rather than "every model in the contract", so an internal or private model can never
leak into the public artifact. :func:`build_document_schemas` turns it into the
versioned bundle; :func:`bundle_json` is the canonical serialization the exporter
writes; :func:`bundle_drift` judges freshness on the parsed structure — the documents
the shared ``$defs``, the constants and the vectors — with the ``contract_version`` envelope field checked
separately, so a version-only bump never reports as a shape change.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from tai42_contract.access_control.models import (
    PATH_COVERAGE_VECTORS,
    PATTERN_OPEN_PREFIX_VECTORS,
    AccessPolicy,
    RoleDefinition,
)
from tai42_contract.backend.callback import CallbackSchema
from tai42_contract.backend.scheduling import ScheduleCreate, ScheduleListRow, ScheduleRecord
from tai42_contract.channels import ChannelTemplate
from tai42_contract.conversations import (
    ConversationRouteBody,
    ConversationRouteCreateBody,
    TargetConversationConfig,
)
from tai42_contract.hooks.models import HookParams, HookRegister, HookSubject
from tai42_contract.interactions.models import FormReactionEventBody
from tai42_contract.interactions.models.form_choices import BOOLEAN_WORDS, RADIO_OPTION_THRESHOLD
from tai42_contract.interactions.models.media import MEDIA_ID_RE, MEDIA_ROUTE_PREFIX
from tai42_contract.media_formats import (
    ConversionPlace,
    MediaConversion,
    MediaConversionDeclare,
    MediaFormat,
    PlaceConversionsBody,
)
from tai42_contract.presets.models import PresetBody, PresetSeed
from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_contract.settings_profiles.names import PreviousProfileName, SettingsProfileName
from tai42_contract.states.binding import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.states.models import PERSON_KIND, THREAD_KIND, StateDeclaration, StateTemplateDocument

#: The published served documents: an explicit, ordered ``published name -> contract
#: model`` mapping for exactly the documents the operator surface serves and an editor
#: reads and writes. Each key is the stable published name; a document's wire shape is
#: the model's ``model_json_schema()``, markers included.
SERVED_DOCUMENTS: dict[str, type[BaseModel]] = {
    "PresetBody": PresetBody,
    "PresetSeed": PresetSeed,
    "HookSubject": HookSubject,
    "HookRegister": HookRegister,
    "HookParams": HookParams,
    "AccessPolicy": AccessPolicy,
    "RoleDefinition": RoleDefinition,
    "ConversationRouteCreate": ConversationRouteCreateBody,
    "ConversationRoute": ConversationRouteBody,
    "TargetConversationConfig": TargetConversationConfig,
    "ChannelTemplate": ChannelTemplate,
    "StateDeclaration": StateDeclaration,
    "StateTemplateDocument": StateTemplateDocument,
    "StateInjection": StateInjection,
    "StateUpdate": StateUpdate,
    "StateAttach": StateAttach,
    "StateBinding": StateBinding,
    "CallbackSchema": CallbackSchema,
    "ScheduleCreate": ScheduleCreate,
    "ScheduleListRow": ScheduleListRow,
    "ScheduleRecord": ScheduleRecord,
    "FormReactionEvent": FormReactionEventBody,
    "MediaFormat": MediaFormat,
    "MediaConversion": MediaConversion,
    "MediaConversionDeclare": MediaConversionDeclare,
    "ConversionPlace": ConversionPlace,
    "PlaceConversions": PlaceConversionsBody,
    "SettingsProfileName": SettingsProfileName,
    "PreviousProfileName": PreviousProfileName,
    "PublicationVersionBody": PublicationVersionBody,
    "PublicationSettings": PublicationSettings,
}

#: The served constants a consumer reads instead of re-spelling: the person and thread subject kinds,
#: the same-origin served-media route prefix, the stored-media id grammar (a regular expression
#: matched against the whole id), the most choices drawn as a radio group, and the words a boolean is
#: drawn in.
SERVED_CONSTANTS: Final[Mapping[str, str | int | list[str]]] = {
    "PERSON_KIND": PERSON_KIND,
    "THREAD_KIND": THREAD_KIND,
    "MEDIA_ROUTE_PREFIX": MEDIA_ROUTE_PREFIX,
    "MEDIA_ID_PATTERN": MEDIA_ID_RE.pattern,
    "RADIO_OPTION_THRESHOLD": RADIO_OPTION_THRESHOLD,
    "BOOLEAN_WORDS": list(BOOLEAN_WORDS),
}

#: The bundle's committed location relative to the package root, and the JSON-schema
#: ``$ref`` target every shared definition resolves against.
BUNDLE_RESOURCE = ("schemas", "contract-schema.json")
_REF_TEMPLATE = "#/$defs/{model}"


def build_document_schemas() -> dict[str, Any]:
    """The served-document JSON-schema bundle.

    For each entry in :data:`SERVED_DOCUMENTS` the model's ``model_json_schema()`` is
    dumped with a stable ``$ref`` template; every model's shared definitions (chiefly
    :class:`~tai42_contract.template.TemplatedText`) are hoisted into ONE top-level
    ``$defs`` block so a ``$ref`` resolves once. Two documents that define the SAME
    ``$def`` name with DIFFERENT schemas raise loudly — a silent overwrite would publish
    one document's shape under another's reference.

    The envelope carries the exact ``contract_version`` it was cut from, so a consumer
    pins the shape to a released contract, the ``vectors`` conformance tables a
    consumer mirroring a served rule checks itself against, and the served ``constants``.
    """
    defs: dict[str, Any] = {}
    documents: dict[str, Any] = {}
    for name, model in SERVED_DOCUMENTS.items():
        schema = model.model_json_schema(ref_template=_REF_TEMPLATE)
        for def_name, def_schema in schema.pop("$defs", {}).items():
            existing = defs.get(def_name)
            if existing is not None and existing != def_schema:
                raise ValueError(
                    f"shared $def {def_name!r} maps to two distinct schemas across served documents — "
                    "a definition-name collision"
                )
            defs[def_name] = def_schema
        documents[name] = schema
    return {
        "contract_version": version("tai42-contract"),
        "$defs": defs,
        "documents": documents,
        "constants": dict(SERVED_CONSTANTS),
        "vectors": {
            "path_coverage": [dict(row) for row in PATH_COVERAGE_VECTORS],
            "pattern_open_prefix": [dict(row) for row in PATTERN_OPEN_PREFIX_VECTORS],
        },
    }


def bundle_json(bundle: dict[str, Any]) -> str:
    """The canonical on-disk form of a bundle — sorted keys, two-space indent, non-ASCII un-escaped, trailing newline.

    The form is a pure function of the bundle, so a release, which emits the bundle again at its
    new version, touches only the ``contract_version`` line.
    """
    return json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def bundle_drift(fresh: dict[str, Any], committed: dict[str, Any]) -> list[str]:
    """The loud, distinct reasons the committed bundle is stale against a fresh rebuild, or empty when it is fresh.

    Freshness is judged on the parsed STRUCTURE, never on bytes: each served document,
    the shared ``$defs`` block, the ``constants`` and the ``vectors`` tables of the committed bundle must
    equal the fresh build's. The
    ``contract_version`` envelope is a SEPARATE equality — the committed field must match
    the version the fresh build was cut from (the running package version) — so a
    version-only bump (which the release tooling applies to ``contract_version``) is
    reported as a version mismatch, distinct from any shape drift, and formatting never
    enters the judgment.
    """
    lines: list[str] = []
    fresh_version = fresh.get("contract_version")
    committed_version = committed.get("contract_version")
    if committed_version != fresh_version:
        lines.append(
            f"contract_version {committed_version!r} in the committed bundle does not match "
            f"the running package version {fresh_version!r}"
        )
    fresh_docs = fresh.get("documents", {})
    committed_docs = committed.get("documents", {})
    for name in sorted(set(fresh_docs) | set(committed_docs)):
        if name not in committed_docs:
            lines.append(f"document {name!r} is new")
        elif name not in fresh_docs:
            lines.append(f"document {name!r} was removed")
        elif fresh_docs[name] != committed_docs[name]:
            lines.append(f"document {name!r} changed shape")
    if fresh.get("$defs") != committed.get("$defs"):
        lines.append("the shared $defs block changed")
    if fresh.get("constants") != committed.get("constants"):
        lines.append("the published constants changed")
    if fresh.get("vectors") != committed.get("vectors"):
        lines.append("the published vectors changed")
    return lines


def committed_bundle_path() -> Path:
    """The committed bundle inside the installed package.

    The repo source under an editable install, the wheel's package data otherwise.
    """
    resource = files("tai42_contract")
    for part in BUNDLE_RESOURCE:
        resource = resource.joinpath(part)
    return Path(str(resource))
