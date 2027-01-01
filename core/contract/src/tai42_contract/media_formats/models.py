"""The shapes of the media formats: a format, a conversion as declared and as read, a place and its lines.

A format is written as its media type; a person reads its label.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationInfo, field_validator

from tai42_contract.interactions.models.media import MediaKind
from tai42_contract.ownership import PrincipalId

#: A media type without parameters, ``type/subtype``, each a restricted name of RFC 6838.
MediaFormatType = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$",
    ),
]

#: The words a person reads for a format; one that is not here is shown as its media type.
MEDIA_FORMAT_LABELS: Final[Mapping[str, str]] = {
    "application/pdf": "PDF",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Excel",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PowerPoint",
    "text/csv": "CSV",
    "text/plain": "Text",
    "image/png": "PNG image",
    "image/jpeg": "JPEG image",
    "image/gif": "GIF image",
    "image/webp": "WebP image",
    "audio/ogg": "OGG audio",
    "audio/mpeg": "MP3 audio",
    "audio/mp4": "MP4 audio",
    "audio/aac": "AAC audio",
    "audio/amr": "AMR audio",
    "video/mp4": "MP4 video",
    "video/3gpp": "3GP video",
    "video/quicktime": "QuickTime video",
}


class MediaFormat(BaseModel):
    """One format a person may choose, with its label and the kind of media it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format: str
    label: str
    kind: MediaKind


class _FormatPair(BaseModel):
    """Two different formats: the one a file has and the one it is turned into."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_format: MediaFormatType
    to_format: MediaFormatType

    @field_validator("to_format")
    @classmethod
    def _differs_from_the_from_format(cls, value: str, info: ValidationInfo) -> str:
        if value == info.data.get("from_format"):
            raise ValueError("the two formats are the same")
        return value


class ConversionLine(_FormatPair):
    """One pair of formats set on a place; it names no tool."""


class MediaConversionDeclare(BaseModel):
    """A conversion as a person declares it, its two formats as they wrote them.

    ``file_argument`` names the tool's argument that takes the file, null where the tool has one that
    can. ``make_default`` makes the tool the pair's default where the list has another already.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_format: str
    to_format: str
    tool: str
    file_argument: str | None = None
    make_default: bool = False


class MediaConversionRecord(_FormatPair):
    """A conversion as it is stored; ``owner`` is null in the list for everyone.

    ``is_default`` says that the tool is the pair's default in its list. ``declared_by`` is a
    principal's id or ``platform``.
    """

    owner: PrincipalId | None
    tool: str
    file_argument: str
    is_default: bool
    declared_by: str
    declared_at: datetime


class MediaConversion(MediaConversionRecord):
    """A conversion as it is read.

    ``loaded`` says that its tool is registered in the deployment, ``in_reach`` that the tool is in
    the caller's reach.
    """

    loaded: bool
    in_reach: bool


class ConversionPlaceLine(ConversionLine):
    """A place's line as it is read.

    ``tool`` is the default that counts for the place's owner, null where the pair has no conversion;
    ``loaded`` says that this tool is registered in the deployment.
    """

    tool: str | None
    loaded: bool


class ConversionPlace(BaseModel):
    """A place that hands files on, with its lines.

    ``owner_display_name`` is the owner's name, or their id where no name is kept. ``editable`` says that
    the caller may set the lines. ``target`` is what the place hands its files to, null for a kind of
    place that names none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    name: str
    owner: PrincipalId
    owner_display_name: str
    conversions: list[ConversionPlaceLine]
    editable: bool
    target: str | None


class PlaceConversionsBody(BaseModel):
    """The lines a save sets on a place, all of them; an empty list takes the place's lines away."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    conversions: list[ConversionLine]


__all__ = [
    "MEDIA_FORMAT_LABELS",
    "ConversionLine",
    "ConversionPlace",
    "ConversionPlaceLine",
    "MediaConversion",
    "MediaConversionDeclare",
    "MediaConversionRecord",
    "MediaFormat",
    "MediaFormatType",
    "PlaceConversionsBody",
]
