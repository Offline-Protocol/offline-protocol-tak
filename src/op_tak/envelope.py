"""What one gateway sends another over the mesh.

The SDK carries text, so binary payloads are base64. Two kinds:

* ``OPTAK1 <base64>``: one CoT event. The bytes are a flags byte (bit 0:
  zlib) and a TAK Protocol Version 1 ``TakMessage`` with the whole detail in
  ``xmlDetail``, so the detail crosses exactly as it was heard.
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
#: Smaller messages are not worth compressing.
_COMPRESS_FROM = 160
#: A decompressed payload larger than this is refused (zip-bomb guard).
MAX_INFLATED = 256 * 1024


class EnvelopeError(ValueError):
    pass


def encode_event(event: CotEvent) -> str:
    raw = encode_message(event, structured=False)
    flags = 0
    if len(raw) >= _COMPRESS_FROM:
        packed = zlib.compress(raw, 9)
        if len(packed) < len(raw):
            raw, flags = packed, FLAG_ZLIB
    return COT_PREFIX + base64.b64encode(bytes([flags]) + raw).decode("ascii")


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
    if flags & ~FLAG_ZLIB:
        raise EnvelopeError(f"unknown flags 0x{flags:02x}")
    if flags & FLAG_ZLIB:
        try:
            inflater = zlib.decompressobj()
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

    def encode(self) -> str:
        body: dict[str, Any] = {"t": "hello", "gw": self.gateway_uid, "cs": self.callsign, "v": self.version}
        if self.known:
            body["known"] = self.known
        if self.reply:
            body["reply"] = True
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
    return Hello(
        gateway_uid=str(body.get("gw", ""))[:128],
        callsign=str(body.get("cs", ""))[:64],
        version=str(body.get("v", ""))[:32],
        known=[k for k in known if isinstance(k, str) and k.startswith("off1") and len(k) < 128][:64],
        reply=bool(body.get("reply")),
    )
