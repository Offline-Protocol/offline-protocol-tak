# SPDX-License-Identifier: AGPL-3.0-only
"""Shared test helpers: load a vector and move its times to the present."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from op_tak.cot import CotEvent, now_ms, parse_xml

VECTORS = Path(__file__).parent / "vectors"


def vector_bytes(name: str) -> bytes:
    return (VECTORS / name).read_bytes()


def vector(name: str, *, at_ms: int | None = None, uid: str | None = None) -> CotEvent:
    """The vector, re-timed so that ``time`` is now (or ``at_ms``)."""
    event = parse_xml(vector_bytes(name))
    target = now_ms() if at_ms is None else at_ms
    shift = target - event.time_ms
    out = replace(
        event,
        time_ms=event.time_ms + shift,
        start_ms=event.start_ms + shift,
        stale_ms=event.stale_ms + shift,
    )
    if uid is not None:
        out = replace(out, uid=uid)
    out.wire_size = event.wire_size
    return out
