"""The publication as an owned kind, the body of its versions and its settings."""

from __future__ import annotations

from typing import Annotated, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.sandbox.models import PreparedEnvironment

#: The publication as an owned kind, a team thing named by its ``name``.
PUBLICATION_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM,
    key="publications",
    feature="publications",
    noun=KindNoun(one="publication", many="publications"),
)


class PublicationOwnership(OwnedRecord):
    """A publication's ownership fields: one record per publication, shared by every version."""

    ownership_kind: ClassVar[OwnedKind] = PUBLICATION_KIND


class PublishedFiles(BaseModel):
    """The measure of what a publish took: how many files, and their sizes in bytes summed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    count: int = Field(ge=0)
    bytes: int = Field(ge=0)


class SessionSource(BaseModel):
    """Content copied from ``path``, a folder or a file of a session's workspace, and the agent that session ran."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["session"] = "session"
    session: str
    agent: str
    agent_version: int = Field(ge=1)
    path: str


class StoredSource(BaseModel):
    """Content copied from storage: ``stored`` is a stored file's id, or a folder of them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["stored"] = "stored"
    stored: str


class UploadSource(BaseModel):
    """Content sent in the publish request itself."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["upload"] = "upload"


PublicationSource = Annotated[SessionSource | StoredSource | UploadSource, Field(discriminator="kind")]


class PublicationVersionBody(BaseModel):
    """The record of one publish.

    ``kind`` is ``files``, ``app`` or a page kind's name, and ``store`` the key of the place of the
    publication's bytes; both are the same in every version. ``preview``, the version's own token,
    ``files`` and ``source`` are absent on a version with no content. ``environment``, ``start`` and
    ``port`` are an app version's alone.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(min_length=1)
    store: str = Field(min_length=1)
    preview: str | None = Field(default=None, pattern="^[a-z0-9]{8}$")
    files: PublishedFiles | None = None
    source: PublicationSource | None = None
    environment: PreparedEnvironment | None = None
    start: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)


class PublicationSettings(BaseModel):
    """What a person changes of a publication without publishing.

    ``tools`` are the names a published page may call. ``sandbox_profile``, an app's alone, absent is the
    deployment's default profile; ``target`` is a page kind's alone; ``domain`` is the custom domain.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: list[str] = Field(default_factory=list[str])
    sandbox_profile: str | None = None
    target: str | None = None
    domain: str | None = None


__all__ = [
    "PUBLICATION_KIND",
    "PublicationOwnership",
    "PublicationSettings",
    "PublicationSource",
    "PublicationVersionBody",
    "PublishedFiles",
    "SessionSource",
    "StoredSource",
    "UploadSource",
]
