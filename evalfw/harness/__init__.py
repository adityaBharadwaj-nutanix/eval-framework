"""Harness registry. Add new harnesses here."""

from __future__ import annotations

from typing import Callable

from evalfw.harness.base import Harness, HarnessError

_REGISTRY: dict[str, Callable[[], Harness]] = {}


def register(name: str, factory: Callable[[], Harness]) -> None:
    _REGISTRY[name] = factory


def available() -> list[str]:
    return sorted(_REGISTRY)


def get_harness(name: str) -> Harness:
    try:
        return _REGISTRY[name]()
    except KeyError:
        raise HarnessError(f"unknown harness {name!r}; available: {', '.join(available())}") from None


def _cursor() -> Harness:
    from evalfw.harness.cursor import CursorHarness

    return CursorHarness()


register("cursor", _cursor)


def _opencode() -> Harness:
    from evalfw.harness.opencode import OpenCodeHarness

    return OpenCodeHarness()


register("opencode", _opencode)


def _niva() -> Harness:
    from evalfw.harness.niva import NivaAgentHarness

    return NivaAgentHarness()


register("niva-agent", _niva)


def _replay() -> Harness:
    from evalfw.harness.replay import ReplayHarness

    return ReplayHarness()


register("replay", _replay)
