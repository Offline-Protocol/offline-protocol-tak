# SPDX-License-Identifier: AGPL-3.0-only
"""Shared by the interop tools. These tools never import the gateway: they
use PyTAK and takproto (independent open-source TAK implementations) and the
standard library, so they check the gateway from the outside."""

from __future__ import annotations

import configparser
import datetime as dt
import os
import xml.etree.ElementTree as ET
from pathlib import Path

VECTORS = Path(os.environ.get("IOP_VECTORS", "/vectors"))


def _parse(t: str) -> dt.datetime:
    return dt.datetime.fromisoformat(t.replace("Z", "+00:00"))


def _fmt(d: dt.datetime) -> str:
    return d.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def retimed(name: str, uid: str | None = None, stale_offset: float | None = None,
            etype: str | None = None, at: dt.datetime | None = None) -> bytes:
    """A vector with time moved to now, the time-to-stale gap kept (or set)."""
    root = ET.fromstring((VECTORS / name).read_bytes())
    time0 = _parse(root.get("time"))
    now = at or dt.datetime.now(dt.UTC)
    shift = now - time0
    for attr in ("time", "start", "stale"):
        root.set(attr, _fmt(_parse(root.get(attr)) + shift))
    if stale_offset is not None:
        root.set("stale", _fmt(now + dt.timedelta(seconds=stale_offset)))
    if uid:
        root.set("uid", uid)
    if etype:
        root.set("type", etype)
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + ET.tostring(root)


def pytak_config(url: str, **extra: str) -> configparser.SectionProxy:
    cp = configparser.ConfigParser()
    cp["t"] = {"COT_URL": url, **{k: str(v) for k, v in extra.items()}}
    return cp["t"]
