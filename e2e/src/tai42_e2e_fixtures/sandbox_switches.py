"""The refusals, failures and held transfers an image's name orders of the fake sandbox provider.

An image named ``fake-switch/<act>-<outcome>[-after-<n>|-for-<n>]:<tag>`` makes the provider's ``<act>`` (``prepare``,
``create``, or ``sleep`` — a session's sleep over the environment) end as ``<outcome>``: ``refused`` raises a
:class:`~tai42_contract.sandbox.SandboxRefusedError`, ``failed`` a :class:`~tai42_contract.sandbox.SandboxError` of no
refusal's kind, and ``held`` (a create's or a sleep's) holds the act until the test releases its tag, every later one
over the environment going through; a held sleep waits once the compute is down and its row ``asleep``, before the
sleep returns. ``after-<n>`` (a create's alone) lets the first ``n`` creates over the environment
through, so a wake, a fork's open or a version move meets the switch after the open did not; ``for-<n>`` (a sleep's
alone) ends the first ``n`` sleeps and lets every later one through, as a provider that was down and came back. Both
count in the prepared environment's directory. ``fake-switch/get-held:<tag>`` holds each read of a file named
``HELD_TRANSFER_FILE`` from a session over the environment open ``HELD_TRANSFER_SECONDS`` before it is served;
``fake-switch/get-held-to-release:<tag>`` holds the first such read until the test releases its tag. An act held to
its release marks itself held under the provider's root and goes on once the test wrote the tag's release there. The
tag keeps each spec's environment its own. Any other image orders nothing.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tai42_contract.sandbox import SandboxError, SandboxRefusedError

#: An act a switch ends.
SwitchAct = Literal["prepare", "create", "sleep"]

#: How a switch ends its act.
SwitchOutcome = Literal["refused", "failed", "held"]

_ACTS: dict[str, SwitchAct] = {"prepare": "prepare", "create": "create", "sleep": "sleep"}

_OUTCOMES: dict[str, SwitchOutcome] = {"refused": "refused", "failed": "failed", "held": "held"}

_SWITCH = re.compile(
    r"^fake-switch/(?P<act>prepare|create|sleep)-(?P<outcome>refused|failed|held)"
    r"(?:-after-(?P<after>\d+)|-for-(?P<ends>\d+))?:"
)

_HELD_GET = re.compile(r"^fake-switch/get-held:")

_RELEASED_GET = re.compile(r"^fake-switch/get-held-to-release:")

#: The name of the file whose reads the ``get-held`` switch holds open.
HELD_TRANSFER_FILE = "held-transfer.bin"

#: How long the ``get-held`` switch holds a read open, in seconds.
HELD_TRANSFER_SECONDS = 10.0

#: The directory under the provider's root an act held to its release marks itself in and finds its release in.
HELD_ACTS_DIR = ".held-acts"

#: How often an act held to its release looks for it, in seconds.
RELEASE_POLL_SECONDS = 0.2

# The file a prepared environment's directory counts each counted act in, by the act.
_COUNTED: dict[SwitchAct, str] = {"create": "creates", "sleep": "sleeps-ended"}


@dataclass(frozen=True)
class ImageSwitch:
    """The act an image's name ends, how, the creates it lets through first, and the sleeps it ends (every one
    where ``None``)."""

    act: SwitchAct
    outcome: SwitchOutcome
    after: int
    ends: int | None

    def end(self, image: str) -> None:
        """Raise the outcome of the act on ``image``."""
        if self.outcome == "refused":
            raise SandboxRefusedError(f"the fake provider refuses to {self.act} {image}")
        raise SandboxError(f"the fake provider failed to {self.act} {image}")


def image_switch(image: str | None) -> ImageSwitch | None:
    """The switch ``image`` names, or ``None`` for an image that orders nothing."""
    matched = None if image is None else _SWITCH.match(image)
    if matched is None:
        return None
    after, ends = matched["after"], matched["ends"]
    if after is not None and matched["act"] != "create":
        raise SandboxError(
            f"the image {image} counts a {matched['act']}: only a create is let through a count of times"
        )
    if ends is not None and matched["act"] != "sleep":
        raise SandboxError(f"the image {image} counts a {matched['act']}: only a sleep is ended a count of times")
    if matched["outcome"] == "held" and matched["act"] == "prepare":
        raise SandboxError(f"the image {image} holds a prepare: only a create or a sleep is held")
    if matched["outcome"] == "held" and ends is not None:
        raise SandboxError(f"the image {image} counts a held sleep: a held sleep waits for its release, never a count")
    return ImageSwitch(
        act=_ACTS[matched["act"]],
        outcome=_OUTCOMES[matched["outcome"]],
        after=int(after or 0),
        ends=None if ends is None else int(ends),
    )


def switch_image(switch: str, tag: str) -> str:
    """The image whose name orders ``switch`` over the environment ``tag`` names."""
    return f"fake-switch/{switch}:{tag}"


def check_prepare(image: str | None) -> None:
    """End the prepare of ``image`` where its switch names the prepare."""
    switch = image_switch(image)
    if switch is not None and switch.act == "prepare":
        switch.end(str(image))


def check_create(image: str | None, prepared_dir: str) -> None:
    """End a create over ``image`` where its switch names the create and its count of creates is reached."""
    switch = image_switch(image)
    if switch is None or switch.act != "create" or switch.outcome == "held":
        return
    if _counted(prepared_dir, "create") >= switch.after:
        switch.end(str(image))


def create_hold(image: str | None, prepared_dir: str) -> str | None:
    """The tag of the hold a create over ``image`` waits in, where its switch holds this create; else ``None``."""
    switch = image_switch(image)
    if (
        switch is None
        or switch.act != "create"
        or switch.outcome != "held"
        or _counted(prepared_dir, "create") < switch.after
    ):
        return None
    return _tag(str(image))


def sleep_hold(image: str | None) -> str | None:
    """The tag of the hold a sleep of a session whose compute runs ``image`` waits in, once the compute is down and
    before the sleep returns, where its switch holds the sleep; else ``None``."""
    switch = image_switch(image)
    if switch is None or switch.act != "sleep" or switch.outcome != "held":
        return None
    return _tag(str(image))


def read_hold(image: str | None, path: str) -> str | None:
    """The tag of the hold a read of ``path`` from a session over ``image`` waits in until released; else ``None``."""
    if image is None or _RELEASED_GET.match(image) is None or Path(path).name != HELD_TRANSFER_FILE:
        return None
    return _tag(image)


def _tag(image: str) -> str:
    return image.split(":", 1)[1]


def _held_mark(root: str, tag: str) -> Path:
    return Path(root, HELD_ACTS_DIR, f"{tag}.held")


def _release_mark(root: str, tag: str) -> Path:
    return Path(root, HELD_ACTS_DIR, f"{tag}.release")


async def hold_until_released(root: str, tag: str) -> None:
    """Mark the act of ``tag`` held under ``root``, then return once the test released the tag; at once after it."""
    release = _release_mark(root, tag)
    if release.is_file():
        return
    try:
        _held_mark(root, tag).parent.mkdir(parents=True, exist_ok=True)
        _held_mark(root, tag).write_text("held", encoding="utf-8")
    except OSError as exc:
        raise SandboxError(f"the fake provider could not mark the act of {tag} held: {exc}") from exc
    while not release.is_file():
        await asyncio.sleep(RELEASE_POLL_SECONDS)  # noqa: TID251 — the act held under test waits on the test


def act_held(root: str, tag: str) -> bool:
    """Whether an act of ``tag`` is held under ``root``, waiting for its release."""
    return _held_mark(root, tag).is_file() and not _release_mark(root, tag).is_file()


def release_held(root: str, tag: str) -> None:
    """Let the held act of ``tag`` and every later one go on."""
    _release_mark(root, tag).parent.mkdir(parents=True, exist_ok=True)
    _release_mark(root, tag).write_text("release", encoding="utf-8")


def check_sleep(image: str | None, prepared_dir: str) -> None:
    """End the sleep of a session whose compute runs ``image`` where its switch ends the sleep, while the sleeps
    it ended over the environment are fewer than its count."""
    switch = image_switch(image)
    if switch is None or switch.act != "sleep" or switch.outcome == "held":
        return
    if switch.ends is not None:
        ended = _counted(prepared_dir, "sleep")
        if ended >= switch.ends:
            return
        _count(prepared_dir, "sleep", ended + 1)
    switch.end(str(image))


def holds_read(image: str | None, path: str) -> bool:
    """Whether a read of ``path`` from a session over ``image`` is held open ``HELD_TRANSFER_SECONDS``."""
    return image is not None and _HELD_GET.match(image) is not None and Path(path).name == HELD_TRANSFER_FILE


def count_create(prepared_dir: str) -> None:
    """Count one create made over the environment prepared in ``prepared_dir``."""
    _count(prepared_dir, "create", _counted(prepared_dir, "create") + 1)


def _count(prepared_dir: str, act: SwitchAct, number: int) -> None:
    try:
        Path(prepared_dir, _COUNTED[act]).write_text(str(number), encoding="utf-8")
    except OSError as exc:
        raise SandboxError(f"the fake provider could not count a {act} in {prepared_dir!r}: {exc}") from exc


def _counted(prepared_dir: str, act: SwitchAct) -> int:
    counted = Path(prepared_dir, _COUNTED[act])
    return int(counted.read_text(encoding="utf-8")) if counted.is_file() else 0


__all__ = [
    "HELD_ACTS_DIR",
    "HELD_TRANSFER_FILE",
    "HELD_TRANSFER_SECONDS",
    "RELEASE_POLL_SECONDS",
    "ImageSwitch",
    "SwitchAct",
    "SwitchOutcome",
    "act_held",
    "check_create",
    "check_prepare",
    "check_sleep",
    "count_create",
    "create_hold",
    "hold_until_released",
    "holds_read",
    "image_switch",
    "read_hold",
    "release_held",
    "sleep_hold",
    "switch_image",
]
