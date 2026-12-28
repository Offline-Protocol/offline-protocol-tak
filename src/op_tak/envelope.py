# SPDX-License-Identifier: AGPL-3.0-only
"""What one gateway sends another over the mesh.

The SDK carries text, so binary payloads are base64. Two kinds:

* ``OPTAK1 <base64>``: one CoT event. The bytes are a flags byte and a TAK
  Protocol Version 1 ``TakMessage`` (typed detail fields where the protocol
  allows them, the rest in ``xmlDetail``). Flags: 0 = uncompressed, 1 = zlib,
  2 = zlib with the preset dictionary ``ZDICT_V1`` below. The encoder picks
  the smallest. The dictionary is part of the wire format: never change it,
  add a ``ZDICT_V2`` with a new flag instead.
* ``OPTAKC1 <json>``: gateway control (the hello that lets gateways find each
  other).

Anything else on the mesh (another application's traffic) is ignored.
"""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from dataclasses import dataclass, field
from typing import Any

from .cot import CotEvent
from .takproto import ProtoError, decode_message, encode_message

COT_PREFIX = "OPTAK1 "
CONTROL_PREFIX = "OPTAKC1 "
FLAG_ZLIB = 0x01
FLAG_ZDICT_V1 = 0x02

#: Strings ATAK repeats in almost every GeoChat, marker, route and shape
#: event. Frozen: part of the wire format.
ZDICT_V1 = (
    b'<__chat parent="RootContactGroup" groupOwner="false" messageId="" chatroom="All Chat Rooms" '
    b'id="All Chat Rooms" senderCallsign=""><chatgrp uid0="" uid1="All Chat Rooms" id="All Chat Rooms" />'
    b'</__chat><link uid="" type="a-f-G-U-C" relation="p-p" /><remarks source="BAO.F.ATAK." '
    b'to="All Chat Rooms" time="" /><__serverdestination destinations="" /><marti><dest callsign="" />'
    b'</marti><uid Droid="" /><usericon iconsetpath="COT_MAPPING_SPOTMAP/b-m-p-s-m/-1" /><color argb="-1" />'
    b'<archive /><strokeColor value="" /><strokeWeight value="" /><fillColor value="" />'
    b'<labels_on value="false" /><precisionlocation altsrc="GPS" geopointsrc="GPS" />'
    b'<status readiness="true" /><link_attr planningmethod="Infil" color="-1" method="Driving" prefix="CP" '
    b'type="Vehicle" stroke="3" direction="Infil" routetype="Primary" order="Ascending Check Points" />'
    b'<__routeinfo><__navcues /></__routeinfo><shape><ellipse major="" minor="" angle="360" /></shape>'
    b'<emergency type="911 Alert"></emergency>'
    b"ATAK-CIVANDROID-GeoChat.h-g-i-g-om-gh-e9999999.0b-t-fa-f-G-U-Cb-m-p-s-m"
)
#: Smaller messages are not worth compressing.
_COMPRESS_FROM = 160
#: A decompressed payload larger than this is refused (zip-bomb guard).
MAX_INFLATED = 256 * 1024


class EnvelopeError(ValueError):
    pass


def _deflate(raw: bytes, zdict: bytes | None) -> bytes:
    c = zlib.compressobj(9, zdict=zdict) if zdict else zlib.compressobj(9)
    return c.compress(raw) + c.flush()


def encode_event(event: CotEvent) -> str:
    raw = encode_message(event, structured=True)
    best, flags = raw, 0
    if len(raw) >= _COMPRESS_FROM:
        for flag, zdict in ((FLAG_ZLIB, None), (FLAG_ZDICT_V1, ZDICT_V1)):
            packed = _deflate(raw, zdict)
            if len(packed) < len(best):
                best, flags = packed, flag
    return COT_PREFIX + base64.b64encode(bytes([flags]) + best).decode("ascii")


def decode_event(content: str) -> CotEvent:
    if not content.startswith(COT_PREFIX):
        raise EnvelopeError("not a CoT envelope")
    try:
        blob = base64.b64decode(content[len(COT_PREFIX) :], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EnvelopeError("bad base64") from exc
    if not blob:
        raise EnvelopeError("empty envelope")
    flags, body = blob[0], blob[1:]
    if flags not in (0, FLAG_ZLIB, FLAG_ZDICT_V1):
        raise EnvelopeError(f"unknown flags 0x{flags:02x}")
    if flags:
        try:
            inflater = zlib.decompressobj(zdict=ZDICT_V1) if flags == FLAG_ZDICT_V1 else zlib.decompressobj()
            body = inflater.decompress(body, MAX_INFLATED)
            if inflater.unconsumed_tail:
                raise EnvelopeError("payload inflates past the limit")
        except zlib.error as exc:
            raise EnvelopeError("bad zlib payload") from exc
    try:
        event, _ = decode_message(body)
    except ProtoError as exc:
        raise EnvelopeError(f"bad TakMessage: {exc}") from exc
    if event is None:
        raise EnvelopeError("envelope has no cotEvent")
    return event


@dataclass
class Hello:
    gateway_uid: str
    callsign: str = ""
    version: str = ""
    #: Other gateway addresses this one forwards to (a hint, not a proof).
    known: list[str] = field(default_factory=list)
    reply: bool = False
    #: The sender's wall clock when it made the hello (ms since the epoch),
    #: so the receiver can tell when the two clocks disagree. 0 = not sent
    #: (a gateway older than 0.1.2).
    sent_ms: int = 0

    def encode(self) -> str:
        body: dict[str, Any] = {"t": "hello", "gw": self.gateway_uid, "cs": self.callsign, "v": self.version}
        if self.known:
            body["known"] = self.known
        if self.reply:
            body["reply"] = True
        if self.sent_ms:
            body["ts"] = self.sent_ms
        return CONTROL_PREFIX + json.dumps(body, separators=(",", ":"))


def decode_control(content: str) -> Hello:
    if not content.startswith(CONTROL_PREFIX):
        raise EnvelopeError("not a control envelope")
    try:
        body = json.loads(content[len(CONTROL_PREFIX) :])
    except json.JSONDecodeError as exc:
        raise EnvelopeError("bad control JSON") from exc
    if not isinstance(body, dict) or body.get("t") != "hello":
        raise EnvelopeError("unknown control message")
    known = body.get("known") or []
    if not isinstance(known, list):
        known = []
    ts = body.get("ts")
    # bool is an int in Python; a hello time is a plain integer in a sane range.
    sent_ms = ts if isinstance(ts, int) and not isinstance(ts, bool) and 0 < ts < 2**53 else 0
    return Hello(
        gateway_uid=str(body.get("gw", ""))[:128],
        callsign=str(body.get("cs", ""))[:64],
        version=str(body.get("v", ""))[:32],
        known=[k for k in known if isinstance(k, str) and k.startswith("off1") and len(k) < 128][:64],
        reply=bool(body.get("reply")),
        sent_ms=sent_ms,
    )
