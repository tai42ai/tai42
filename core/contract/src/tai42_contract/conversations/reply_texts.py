"""The texts a person reads in a conversation that no sender wrote for one send, each named by its code.

A :class:`ReplyTextDeclaration` states one code: when a person reads its text, the built-in text and the
``{token}`` marks a text of it carries. A conversation route holds the caller's own texts by code and
language (:class:`ReplyTexts`); :class:`ResolvedReplyTexts` is what a surface draws from.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Final, Literal, Protocol, Self, runtime_checkable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, RootModel, field_validator, model_validator

from tai42_contract.interactions.reply_text import NON_BLANK_PATTERN, ReplyText
from tai42_contract.locale import canonical_locale

#: The shape of a reply's code.
REPLY_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]*")

# A ``{token}`` mark in a text: whatever stands between two braces.
_MARK_RE: Final = re.compile(r"\{([^{}]*)\}")


def _require_reply_code(value: str) -> str:
    if REPLY_CODE_RE.fullmatch(value) is None:
        raise ValueError(f"a reply's code must match {REPLY_CODE_RE.pattern!r}, got {value!r}")
    return value


#: The name of one reply: a slug of lower-case letters, digits and underscores.
ReplyCode = Annotated[str, AfterValidator(_require_reply_code)]

#: A CLDR plural category.
PluralCategory = Literal["zero", "one", "two", "few", "many", "other"]


class PluralForms(RootModel[dict[PluralCategory, ReplyText]]):
    """One text in the forms its language counts in, by CLDR plural category; ``other`` is required. Frozen.

    A category the language uses and the forms leave out reads as ``other``.
    """

    model_config = ConfigDict(frozen=True, json_schema_extra={"required": ["other"]})

    @model_validator(mode="after")
    def _other_is_there(self) -> Self:
        if "other" not in self.root:
            raise ValueError("plural forms must hold the form 'other'")
        return self

    def form(self, category: PluralCategory) -> str:
        """The text for a number of ``category``."""
        return self.root.get(category, self.root["other"])


class LocalizedReplyText(RootModel[Annotated[dict[str, ReplyText | PluralForms], Field(min_length=1)]]):
    """One reply in each language it is written in: BCP 47 tag to its text or plural forms, at least one. Frozen.

    A tag is stored in its canonical spelling; two spellings of one tag are refused.
    """

    model_config = ConfigDict(frozen=True)

    @field_validator("root")
    @classmethod
    def _canonical_tags(cls, value: dict[str, str | PluralForms]) -> dict[str, str | PluralForms]:
        texts: dict[str, str | PluralForms] = {}
        for tag, text in value.items():
            canonical = canonical_locale(tag)
            if canonical in texts:
                raise ValueError(f"two texts are given for the language {canonical!r}")
            texts[canonical] = text
        return texts


class ReplyTexts(RootModel[Annotated[dict[ReplyCode, LocalizedReplyText], Field(min_length=1)]]):
    """The caller's own texts for the replies of one route: a reply's code to its text per language. Frozen.

    The codes are those the route's door admits, each stated by its :class:`ReplyTextDeclaration`; which they
    are, and which ``{token}`` marks a text may carry, is the route write's check. A person reads the text of
    the conversation's language, falling back as the platform orders its languages; where the code is absent
    or holds none of them, the declaration's built-in text. An empty catalogue names nothing and is refused.
    """

    model_config = ConfigDict(frozen=True)

    def held(self, code: str, locales: Sequence[str]) -> tuple[str, str | PluralForms] | None:
        """The first of ``locales`` the text of ``code`` is written in, with that text; ``None`` where none is."""
        texts = self.root.get(code)
        if texts is None:
            return None
        return next(((locale, texts.root[locale]) for locale in locales if locale in texts.root), None)


class ReplyTextDeclaration(BaseModel):
    """One reply: its code, when a person reads it, its built-in English text and the marks a text carries. Frozen.

    ``tokens`` names every ``{token}`` a text may carry, ``required_tokens`` those it must. With a
    ``plural_token`` the reply counts something: a text may then be :class:`PluralForms`, whose form is picked
    by that token's number. A text of a reply with no ``tokens`` is literal: a ``{`` in it is drawn as written.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ReplyCode
    description: str = Field(pattern=NON_BLANK_PATTERN)
    default: ReplyText | PluralForms
    tokens: tuple[str, ...] = ()
    required_tokens: tuple[str, ...] = ()
    plural_token: str | None = None

    @model_validator(mode="after")
    def _is_whole(self) -> Self:
        named = {*self.required_tokens, *(() if self.plural_token is None else (self.plural_token,))}
        if unknown := sorted(named.difference(self.tokens)):
            raise ValueError(f"the reply {self.code!r} names {unknown}, which its tokens do not hold")
        self.check_text(self.default)
        return self

    def check_text(self, text: str | PluralForms) -> None:
        """Refuse, with :class:`ValueError`, a ``text`` this reply could not be drawn with."""
        if isinstance(text, PluralForms):
            if self.plural_token is None:
                raise ValueError("takes one text, not plural forms: it counts nothing")
            forms: Sequence[str] = tuple(text.root.values())
        else:
            forms = (text,)
        if not self.tokens:
            return
        for form in forms:
            marks = set(_MARK_RE.findall(form))
            if foreign := sorted(marks.difference(self.tokens)):
                raise ValueError(f"may carry only {_marks(self.tokens)}, got {_marks(foreign)}")
            if missing := [token for token in self.required_tokens if token not in marks]:
                raise ValueError(f"must carry {_marks(missing)}")

    def fill(self, text: str, values: Mapping[str, str]) -> str:
        """``text``, one of this reply's, with each ``{token}`` mark replaced by its value in ``values``.

        The blank an empty value leaves at the text's end is taken off.
        """
        return _MARK_RE.sub(lambda mark: values[mark[1]], text).rstrip() if self.tokens else text


def _marks(tokens: Sequence[str]) -> str:
    return ", ".join(f"{{{token}}}" for token in tokens)


class ReplyTemplate(BaseModel):
    """The text a reply is drawn from in one conversation, its ``{token}`` marks unfilled. Frozen.

    ``locale`` is the language of ``text``; where ``text`` is plural forms, ``plural_token`` names the token
    whose number picks the form by that language's CLDR rule.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str | PluralForms
    locale: str
    plural_token: str | None = None


@runtime_checkable
class ResolvedReplyTexts(Protocol):
    """The replies of one conversation, each in the route's own text for its language, else the built-in one.

    It holds the platform's codes and those the conversation's channel declares. A code it does not hold
    raises :class:`KeyError`.
    """

    def text(self, code: str, **tokens: str | float) -> str:
        """The text of ``code`` as a person reads it, its marks filled from ``tokens``.

        ``tokens`` gives every token the reply declares and no other, else :class:`ValueError`. A number is
        written as a person reads it (``1`` for 1.0, ``9.5``), and that number picks the plural form.
        """
        ...

    def template(self, code: str) -> ReplyTemplate:
        """What :meth:`text` draws ``code`` from, for a surface that fills it on its own page."""
        ...


__all__ = [
    "REPLY_CODE_RE",
    "LocalizedReplyText",
    "PluralCategory",
    "PluralForms",
    "ReplyCode",
    "ReplyTemplate",
    "ReplyTextDeclaration",
    "ReplyTexts",
    "ResolvedReplyTexts",
]
