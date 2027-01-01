"""Response models for the media formats operations."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.media_formats import ConversionPlace, MediaConversion, MediaFormat


class MediaFormatListView(BaseModel):
    """The formats a person may choose."""

    items: list[MediaFormat]


class MediaConversionListView(BaseModel):
    """The conversions for everyone, then the caller's own."""

    items: list[MediaConversion]


class ConversionPlaceListView(BaseModel):
    """The places the caller may read."""

    items: list[ConversionPlace]


class MediaConversionRemoved(BaseModel):
    """The conversion a removal took out of its list."""

    from_format: str
    to_format: str
    tool: str
