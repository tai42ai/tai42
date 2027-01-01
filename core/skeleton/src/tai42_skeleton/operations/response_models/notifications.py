"""Response models for the notifications operations: the internal notifications feed and the notify result."""

from __future__ import annotations

import warnings

from pydantic import BaseModel, ConfigDict, JsonValue, RootModel
from tai42_contract.channels import ChannelTemplate, Option, OptionSection
from tai42_contract.interactions.models import FormData, FormPage, LocationElement, MediaItem, Wording


class NotificationAboutRecord(BaseModel):
    """A notice about a record of a registered kind: the kind's key and the record's name."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    name: str


class NotificationAboutRun(BaseModel):
    """A notice about a run: the runs index's row id."""

    model_config = ConfigDict(extra="forbid")

    run: str


with warnings.catch_warnings():
    # ``schema`` intentionally shadows pydantic's deprecated ``BaseModel.schema``
    # alias: it is the stored record's wire key (an ask-less form's answer schema),
    # so the field name must match. Suppressed narrowly at the definition site, the
    # same pattern the ``NotifyUser`` request model uses for its ``schema`` field.
    warnings.filterwarnings("ignore", message='Field name "schema"', category=UserWarning)

    class NotificationRecord(BaseModel):
        """One stored internal-sink notification.

        ``audience`` is the principal it is addressed to, ``owner`` the acting principal of its
        write and ``key`` the key the write acted as — both ``null`` on the platform's own
        notices — and ``about`` the thing it names, ``null`` where it names none.
        ``recipient`` and the richer-send forms
        (``media``/``template``/``options``/``location``/``sections``/``header``/
        ``footer``/``schema``/``data``/``pages``/``wording``) are ``null`` on a plain
        record; ``schema`` (an open answer-schema object) and the form's ``data`` and
        ``pages`` ride only from the channel path's feed write.
        ``created_at`` is server-minted, and ``id`` too unless the writer gave one.
        """

        id: str
        message: str
        recipient: str | None = None
        audience: str | None = None
        owner: str | None = None
        key: str | None = None
        about: NotificationAboutRecord | NotificationAboutRun | None = None
        media: list[MediaItem] | None = None
        template: ChannelTemplate | None = None
        options: list[Option] | None = None
        location: LocationElement | None = None
        sections: list[OptionSection] | None = None
        header: MediaItem | None = None
        footer: str | None = None
        schema: JsonValue = None  # pyright: ignore[reportIncompatibleMethodOverride] - the wire's name; the deprecated method it hides is never called on a record
        data: FormData | None = None
        pages: list[FormPage] | None = None
        wording: Wording | None = None
        created_at: str


class NotificationListing(BaseModel):
    """What the caller may read of the internal notifications feed, newest-first (empty on an unconfigured store)."""

    notifications: list[NotificationRecord]


class NotifyResult(RootModel[str]):
    """The notify-user body: a bare confirmation STRING.

    The adapter envelopes it as ``{"data": <str>}``. Typed as a string rather
    than wrapped, so the wire body is unchanged.
    """
