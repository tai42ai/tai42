"""Which collected tests this run's settings select: what a test declares of the run it belongs in.

A test declares, through a marker, the leg of a ``TAI_E2E_REAL`` seam it is (``leg``), the
variants it runs on (``variants``) and the harness setting that opts it in (``opt_in``). Each
declaration is checked against its vocabulary, and decided from the run's settings before any
test runs: a test the run does not select is left out of it with its reason, never skipped.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

import pytest

from tai42_e2e.settings import REAL_SERVICES, HarnessSettings
from tai42_e2e.variants import BACKENDS, IDENTITIES, STORAGES

#: Each declaration's marker line, as pytest registers it.
MARKERS = (
    "leg(kind, *seams): the test is the 'mock' or the 'real' leg of each named TAI_E2E_REAL seam; "
    "the declaration closest to the test decides a seam's leg; the run leaves the test out unless "
    "every named seam runs that leg",
    "variants(reason, **axes): the test runs on the named backend/identity/storage variants, or where "
    "a predicate on the axis's variant holds; the run leaves it out on every other, with the reason",
    "opt_in(setting, reason): the test is in the run only while the named harness setting is set; "
    "otherwise it is left out with the reason",
)

_LEG_KINDS = ("mock", "real")

#: Each variant axis, by its harness setting's name, and its variants by name.
_AXES: Mapping[str, Mapping[str, object]] = {"backend": BACKENDS, "identity": IDENTITIES, "storage": STORAGES}


class SelectionError(Exception):
    """A test's declaration outside its vocabulary."""


def check_declarations(item: pytest.Item) -> None:
    """Raise :class:`SelectionError` naming the first of ``item``'s declarations outside its vocabulary."""
    for marker in item.iter_markers("leg"):
        _check_leg(marker)
    for marker in item.iter_markers("variants"):
        _check_variants(marker)
    for marker in item.iter_markers("opt_in"):
        _check_opt_in(marker)


def _check_leg(marker: pytest.Mark) -> None:
    if not marker.args:
        raise SelectionError("leg names no leg")
    kind, *seams = marker.args
    if kind not in _LEG_KINDS:
        raise SelectionError(f"a leg is 'mock' or 'real', not {kind!r}")
    if not seams:
        raise SelectionError("leg names no seam")
    unknown = sorted(str(seam) for seam in seams if seam not in REAL_SERVICES)
    if unknown:
        raise SelectionError(
            f"unknown seam(s) {', '.join(unknown)} in leg; valid seams: {', '.join(sorted(REAL_SERVICES))}"
        )


def _check_variants(marker: pytest.Mark) -> None:
    axes = dict(marker.kwargs)
    if not axes.pop("reason", None):
        raise SelectionError("variants needs a reason")
    if not axes:
        raise SelectionError("variants names no axis")
    for axis, wanted in axes.items():
        if axis not in _AXES:
            raise SelectionError(f"unknown variant axis {axis}; valid axes: {', '.join(_AXES)}")
        if callable(wanted):
            continue
        unknown = sorted(str(name) for name in wanted if name not in _AXES[axis])
        if unknown:
            raise SelectionError(
                f"unknown {axis} variant(s) {', '.join(unknown)}; valid: {', '.join(sorted(_AXES[axis]))}"
            )


def _check_opt_in(marker: pytest.Mark) -> None:
    if len(marker.args) != 1:
        raise SelectionError("opt_in names one setting")
    (setting,) = marker.args
    if setting not in HarnessSettings.model_fields:
        raise SelectionError(f"unknown setting {setting} in opt_in")
    if not marker.kwargs.get("reason"):
        raise SelectionError("opt_in needs a reason")


def left_out_reason(item: pytest.Item, settings: HarnessSettings) -> str | None:
    """Why this run leaves ``item`` out, or ``None`` when the run selects it."""
    for reason in (_leg_reason(item, settings), _variants_reason(item, settings), _opt_in_reason(item, settings)):
        if reason is not None:
            return reason
    return None


def _leg_reason(item: pytest.Item, settings: HarnessSettings) -> str | None:
    legs: dict[str, str] = {}
    for marker in item.iter_markers("leg"):
        kind, *seams = marker.args
        for seam in seams:
            legs.setdefault(seam, kind)
    real = settings.real_services
    mock_run_real = sorted(seam for seam, kind in legs.items() if kind == "mock" and seam in real)
    if mock_run_real:
        return f"the mock leg of {', '.join(mock_run_real)}, which TAI_E2E_REAL runs real"
    real_unselected = sorted(seam for seam, kind in legs.items() if kind == "real" and seam not in real)
    if real_unselected:
        return f"the real leg of {', '.join(real_unselected)}, which TAI_E2E_REAL does not select"
    return None


def _variants_reason(item: pytest.Item, settings: HarnessSettings) -> str | None:
    for marker in item.iter_markers("variants"):
        axes = dict(marker.kwargs)
        reason = axes.pop("reason")
        for axis, wanted in axes.items():
            name = getattr(settings, axis)
            if not _runs_on(_AXES[axis], name, wanted):
                return f"{reason} ({_env_name(axis)}={name})"
    return None


def _runs_on(variants: Mapping[str, object], name: str, wanted: Callable[[Any], bool] | Collection[str]) -> bool:
    if not callable(wanted):
        return name in wanted
    if name not in variants:
        raise SelectionError(f"unknown variant {name}; valid: {', '.join(sorted(variants))}")
    return bool(wanted(variants[name]))


def _opt_in_reason(item: pytest.Item, settings: HarnessSettings) -> str | None:
    for marker in item.iter_markers("opt_in"):
        (setting,) = marker.args
        if not getattr(settings, setting):
            return f"{marker.kwargs['reason']} ({_env_name(setting)} unset)"
    return None


def _env_name(setting: str) -> str:
    return f"{HarnessSettings.model_config.get('env_prefix', '')}{setting}".upper()
