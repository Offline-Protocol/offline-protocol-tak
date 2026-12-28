# SPDX-License-Identifier: AGPL-3.0-only
"""Turning wire messages into events and back, for every TAK framing."""

from __future__ import annotations

from .cot import CotError, CotEvent, make_event, parse_xml
from .takproto import (
    ProtoError,
    TakControl,
    decode_message,
    encode_message,
    frame_mesh,
    frame_stream,
    unframe_mesh,
)

CONTROL_TYPES = ("t-x-takp-v", "t-x-takp-q", "t-x-takp-r")
PING_TYPE = "t-x-c-t"
PONG_TYPE = "t-x-c-t-r"


class DecodeError(ValueError):
    pass


def decode_datagram(data: bytes) -> CotEvent | None:
    """One UDP datagram (XML or TAK mesh protobuf) to an event.

    Returns None for a protobuf message that carries only TakControl.
    """
    if not data:
        raise DecodeError("empty datagram")
    try:
        if data[0] == 0xBF:
            event, _ = decode_message(unframe_mesh(data))
            if event is not None:
                event.wire_size = len(data)
            return event
        return parse_xml(data)
    except (CotError, ProtoError) as exc:
        raise DecodeError(str(exc)) from exc


def decode_stream_item(kind: str, body: bytes) -> CotEvent | None:
    try:
        if kind == "proto":
            event, _ = decode_message(body)
            if event is not None:
                event.wire_size = len(body)
            return event
        return parse_xml(body)
    except (CotError, ProtoError) as exc:
        raise DecodeError(str(exc)) from exc


def encode_for_mesh_lan(event: CotEvent, fmt: str) -> bytes:
    if fmt == "protobuf":
        return frame_mesh(encode_message(event))
    return event.to_xml()


def encode_for_stream(event: CotEvent, protobuf: bool) -> bytes:
    if protobuf:
        return frame_stream(encode_message(event))
    return event.to_xml()


# -- streaming protocol negotiation (TakControl over CoT) ----------------------


def protocol_support(uid: str) -> CotEvent:
    return make_event(
        uid, "t-x-takp-v", 0.0, 0.0, stale_s=60, how="m-g",
        detail_xml='<TakControl><TakProtocolSupport version="1"/></TakControl>',
    )


def protocol_request(uid: str, version: int = 1) -> CotEvent:
    return make_event(
        uid, "t-x-takp-q", 0.0, 0.0, stale_s=60, how="m-g",
        detail_xml=f'<TakControl><TakRequest version="{version}"/></TakControl>',
    )


def protocol_response(uid: str, ok: bool) -> CotEvent:
    return make_event(
        uid, "t-x-takp-r", 0.0, 0.0, stale_s=60, how="m-g",
        detail_xml=f'<TakControl><TakResponse status="{"true" if ok else "false"}"/></TakControl>',
    )


def ping(uid: str) -> CotEvent:
    return make_event(f"{uid}-ping", PING_TYPE, 0.0, 0.0, stale_s=20, how="h-g-i-g-o", detail_xml="")


def pong(uid: str) -> CotEvent:
    return make_event(f"{uid}-pong", PONG_TYPE, 0.0, 0.0, stale_s=20, how="h-g-i-g-o", detail_xml="")


def requested_version(event: CotEvent) -> int | None:
    detail = event.detail_element()
    req = detail.find("TakControl/TakRequest")
    if req is None:
        return None
    try:
        return int(req.get("version", ""))
    except ValueError:
        return None


def supported_versions(event: CotEvent) -> set[int]:
    out: set[int] = set()
    for elem in event.detail_element().iter("TakProtocolSupport"):
        try:
            out.add(int(elem.get("version", "")))
        except ValueError:
            continue
    return out


def response_ok(event: CotEvent) -> bool:
    resp = event.detail_element().find("TakControl/TakResponse")
    return resp is not None and resp.get("status", "").lower() == "true"


__all__ = [
    "TakControl",
    "DecodeError",
    "decode_datagram",
    "decode_stream_item",
    "encode_for_mesh_lan",
    "encode_for_stream",
]
