# SPDX-License-Identifier: AGPL-3.0-only
"""TAK Protocol Version 1: the protobuf ``TakMessage`` and its two framings.

A small hand-written protobuf codec for the eleven messages the TAK protocol
defines (field numbers from the published ``takmessage.proto`` family under
``atakmap.commoncommo.protobuf.v1``), so the gateway needs no protobuf
runtime. CI checks it against an independent implementation (``takproto``,
built on Google's protobuf) in both directions.

Framing:

* Mesh (UDP): ``0xbf <version varint> 0xbf`` then one ``TakMessage``.
* Stream (TCP): ``0xbf <length varint>`` then one ``TakMessage`` of that length.
"""

from __future__ import annotations

import math
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from defusedxml import ElementTree as SafeET

from .cot import (
    XML_SPACE,
    CotError,
    CotEvent,
    _inner_xml,
    check_detail_xml,
    check_identity,
    check_point,
    check_times,
    check_xml_text,
)

MAGIC = 0xBF
PROTO_VERSION = 1


class ProtoError(ValueError):
    """The bytes are not a TAK Protocol Version 1 message."""


# -- protobuf wire primitives --------------------------------------------------


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ProtoError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ProtoError("varint too long")


def _key(field: int, wire: int) -> bytes:
    return encode_varint((field << 3) | wire)


def _str(field: int, value: str | None) -> bytes:
    if not value:
        return b""
    raw = value.encode("utf-8")
    return _key(field, 2) + encode_varint(len(raw)) + raw


def _msg(field: int, body: bytes, always: bool = False) -> bytes:
    if not body and not always:
        return b""
    return _key(field, 2) + encode_varint(len(body)) + body


def _uint(field: int, value: int) -> bytes:
    if not value:
        return b""
    return _key(field, 0) + encode_varint(value)


def _double(field: int, value: float) -> bytes:
    if value == 0.0:
        return b""
    return _key(field, 1) + struct.pack("<d", value)


def _fields(data: bytes) -> dict[int, list[object]]:
    """Every field of one message, by number. Unknown fields are kept and ignored."""
    out: dict[int, list[object]] = {}
    pos = 0
    while pos < len(data):
        key, pos = decode_varint(data, pos)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise ProtoError("field number 0")
        if wire == 0:
            value, pos = decode_varint(data, pos)
        elif wire == 1:
            if pos + 8 > len(data):
                raise ProtoError("truncated fixed64")
            value = data[pos : pos + 8]
            pos += 8
        elif wire == 2:
            length, pos = decode_varint(data, pos)
            if pos + length > len(data):
                raise ProtoError("truncated length-delimited field")
            value = data[pos : pos + length]
            pos += length
        elif wire == 5:
            if pos + 4 > len(data):
                raise ProtoError("truncated fixed32")
            value = data[pos : pos + 4]
            pos += 4
        else:
            raise ProtoError(f"unsupported wire type {wire}")
        out.setdefault(field, []).append((wire, value))
    return out


def _nested(fields: dict[int, list[object]], num: int) -> dict[int, list[object]] | None:
    """Merge singular embedded messages so earlier handling fields cannot be lost."""
    if num not in fields:
        return None
    merged = {}
    for wire, value in fields[num]:
        if wire != 2:
            raise ProtoError(f"field {num}: expected a message")
        for key, entries in _fields(value).items():
            merged.setdefault(key, []).extend(entries)
    return merged


def _get(fields: dict[int, list[object]], num: int, kind: str):
    items = fields.get(num)
    if not items:
        return None
    wire, value = items[-1]  # protobuf: last one wins
    if kind == "str":
        if wire != 2:
            raise ProtoError(f"field {num}: expected a string")
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtoError(f"field {num}: not UTF-8") from exc
    if kind == "msg":
        if wire != 2:
            raise ProtoError(f"field {num}: expected a message")
        return bytes(value)
    if kind == "uint":
        if wire != 0:
            raise ProtoError(f"field {num}: expected a varint")
        return value
    if kind == "double":
        if wire != 1:
            raise ProtoError(f"field {num}: expected a double")
        return struct.unpack("<d", value)[0]
    raise AssertionError(kind)


# -- TakMessage ----------------------------------------------------------------

#: Structured detail elements: XML tag -> (Detail field, [(attribute, subfield, kind)]).
_STRUCTURED = {
    "contact": (2, [("endpoint", 1, "str"), ("callsign", 2, "str")]),
    "__group": (3, [("name", 1, "str"), ("role", 2, "str")]),
    "precisionlocation": (4, [("geopointsrc", 1, "str"), ("altsrc", 2, "str")]),
    "status": (5, [("battery", 1, "uint")]),
    "takv": (6, [("device", 1, "str"), ("platform", 2, "str"), ("os", 3, "str"), ("version", 4, "str")]),
    "track": (7, [("speed", 1, "double"), ("course", 2, "double")]),
}
_BY_FIELD = {num: (tag, attrs) for tag, (num, attrs) in _STRUCTURED.items()}


@dataclass
class TakControl:
    min_proto_version: int = 0
    max_proto_version: int = 0
    contact_uid: str = ""


def _structurable(elem: ET.Element, attrs: list[tuple[str, int, str]]) -> bool:
    """Per the protocol: an element moves to its typed field only when it holds
    nothing the typed field cannot (no children, no text, no other attribute,
    and numbers that are numbers)."""
    if len(elem) or (elem.text and elem.text.strip(XML_SPACE)):
        return False
    allowed = {a for a, _, _ in attrs}
    if not set(elem.attrib) <= allowed:
        return False
    for name, _, kind in attrs:
        raw = elem.get(name)
        if raw is None:
            continue
        try:
            if kind == "uint" and (int(raw) < 0 or str(int(raw)) != raw.strip()):
                return False
            if kind == "double" and not math.isfinite(float(raw)):
                return False
        except ValueError:
            return False
    return True


def _split_detail(detail_xml: str | None, structured: bool) -> tuple[str, dict[int, bytes]]:
    if not detail_xml:
        return "", {}
    if not structured:
        return detail_xml, {}
    try:
        detail = SafeET.fromstring(f"<detail>{detail_xml}</detail>")
    except ET.ParseError as exc:
        raise CotError(f"detail is not well-formed XML: {exc}") from exc
    typed: dict[int, bytes] = {}
    seen_tags: dict[str, int] = {}
    for child in detail:
        seen_tags[child.tag] = seen_tags.get(child.tag, 0) + 1
    for child in list(detail):
        spec = _STRUCTURED.get(child.tag)
        if spec is None or seen_tags[child.tag] != 1:
            continue
        num, attrs = spec
        if not _structurable(child, attrs):
            continue
        body = b""
        for name, sub, kind in attrs:
            raw = child.get(name)
            if raw is None:
                continue
            if kind == "str":
                body += _str(sub, raw) if raw else b""
            elif kind == "uint":
                body += _uint(sub, int(raw))
            else:
                body += _double(sub, float(raw))
        typed[num] = body
        detail.remove(child)
    return _inner_xml(detail), typed


def encode_message(
    event: CotEvent | None,
    control: TakControl | None = None,
    *,
    structured: bool = True,
) -> bytes:
    """A ``TakMessage``. ``structured=False`` keeps the whole detail in
    ``xmlDetail`` (valid per the protocol, and exact for the mesh hop)."""
    out = b""
    if control is not None:
        ctl = (
            _uint(1, control.min_proto_version)
            + _uint(2, control.max_proto_version)
            + _str(3, control.contact_uid)
        )
        out += _msg(1, ctl, always=True)
    if event is not None:
        xml_detail, typed = _split_detail(event.detail_xml, structured)
        detail = _str(1, xml_detail)
        for num in sorted(typed):
            detail += _msg(num, typed[num], always=True)
        ev = (
            _str(1, event.type)
            + _str(2, event.access)
            + _str(3, event.qos)
            + _str(4, event.opex)
            + _str(5, event.uid)
            + _uint(6, event.time_ms)
            + _uint(7, event.start_ms)
            + _uint(8, event.stale_ms)
            + _str(9, event.how)
            + _double(10, event.lat)
            + _double(11, event.lon)
            + _double(12, event.hae)
            + _double(13, event.ce)
            + _double(14, event.le)
            + _msg(15, detail, always=event.detail_xml is not None)
        )
        out += _msg(2, ev, always=True)
    return out


def _fmt(kind: str, value) -> str:
    if kind == "uint":
        return str(value)
    if kind == "double":
        v = float(value)
        if not math.isfinite(v):
            raise ProtoError(f"detail number {v!r} is not finite")
        return f"{v:.1f}" if abs(v) < 1e15 and v == int(v) else repr(v)
    return value


def decode_message(data: bytes) -> tuple[CotEvent | None, TakControl | None]:
    """A ``TakMessage`` to an event (detail rebuilt as XML) and its control."""
    top = _fields(bytes(data))
    control = None
    ctl_raw = _get(top, 1, "msg")
    if ctl_raw is not None:
        f = _fields(ctl_raw)
        control = TakControl(
            min_proto_version=_get(f, 1, "uint") or 0,
            max_proto_version=_get(f, 2, "uint") or 0,
            contact_uid=_get(f, 3, "str") or "",
        )
    f = _nested(top, 2)
    if f is None:
        return None, control
    if 16 in f or 17 in f:  # CotEvent.caveat and CotEvent.releasableTo
        raise ProtoError("unsupported event handling field")
    uid = _get(f, 5, "str")
    etype = _get(f, 1, "str")
    if not uid or not etype:
        raise ProtoError("cotEvent has no uid or type")
    send = _get(f, 6, "uint") or 0
    detail_xml: str | None = None
    d = _nested(f, 15)
    if d is not None:
        if 8 in d:  # Detail.extensionDetails needs a registered decoder.
            raise ProtoError("unsupported encoded detail extension")
        parts = [_get(d, 1, "str") or ""]
        for num in sorted(_BY_FIELD):
            sub_raw = _get(d, num, "msg")
            if sub_raw is None:
                continue
            tag, attrs = _BY_FIELD[num]
            s = _fields(sub_raw)
            elem = ET.Element(tag)
            for name, sub, kind in attrs:
                value = _get(s, sub, kind)
                if value is None:
                    if kind == "str":
                        continue
                    value = 0
                elem.set(name, _fmt(kind, value))
            parts.append(ET.tostring(elem, encoding="unicode"))
        detail_xml = "".join(parts)
    event = CotEvent(
        uid=uid,
        type=etype,
        access=_get(f, 2, "str"),
        qos=_get(f, 3, "str"),
        opex=_get(f, 4, "str"),
        time_ms=send,
        start_ms=_get(f, 7, "uint") or send,
        stale_ms=_get(f, 8, "uint") or 0,
        how=_get(f, 9, "str") or "m-g",
        lat=_get(f, 10, "double") or 0.0,
        lon=_get(f, 11, "double") or 0.0,
        hae=_get(f, 12, "double") or 0.0,
        ce=_get(f, 13, "double") or 0.0,
        le=_get(f, 14, "double") or 0.0,
        detail_xml=detail_xml,
        wire_size=len(data),
    )
    if event.stale_ms == 0:
        raise ProtoError("cotEvent has no staleTime")
    try:
        for name in ("uid", "type", "how", "access", "qos", "opex"):
            check_xml_text(getattr(event, name), name)
        check_identity(event)
        check_times(event.time_ms, event.start_ms, event.stale_ms)
        check_point(event.lat, event.lon, event.hae, event.ce, event.le)
        check_detail_xml(event.detail_xml)
    except CotError as exc:
        raise ProtoError(str(exc)) from exc
    return event, control


# -- framing -------------------------------------------------------------------


def frame_mesh(message: bytes, version: int = PROTO_VERSION) -> bytes:
    return bytes([MAGIC]) + encode_varint(version) + bytes([MAGIC]) + message


def unframe_mesh(datagram: bytes) -> bytes:
    if len(datagram) < 3 or datagram[0] != MAGIC:
        raise ProtoError("not a TAK mesh datagram")
    version, pos = decode_varint(datagram, 1)
    if pos >= len(datagram) or datagram[pos] != MAGIC:
        raise ProtoError("mesh header has no second magic byte")
    if version != PROTO_VERSION:
        raise ProtoError(f"TAK protocol version {version} is not supported")
    return bytes(datagram[pos + 1 :])


def frame_stream(message: bytes) -> bytes:
    return bytes([MAGIC]) + encode_varint(len(message)) + message


def event_to_mesh(event: CotEvent) -> bytes:
    return frame_mesh(encode_message(event))


def event_to_stream(event: CotEvent) -> bytes:
    return frame_stream(encode_message(event))
