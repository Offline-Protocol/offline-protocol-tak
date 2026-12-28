# SPDX-License-Identifier: AGPL-3.0-only
import base64
import zlib

import pytest
from helpers import vector

from op_tak.envelope import (
    COT_PREFIX,
    EnvelopeError,
    Hello,
    decode_control,
    decode_event,
    encode_event,
)

NAMES = ["pli-atak.xml", "geochat-all.xml", "route.xml", "drawing-circle.xml"]


def _elements(event):
    return sorted((c.tag, tuple(sorted(c.attrib.items())), (c.text or "").strip()) for c in event.detail_element().iter())


@pytest.mark.parametrize("name", NAMES)
def test_round_trip_keeps_every_element_and_attribute(name):
    e = vector(name)
    back = decode_event(encode_event(e))
    assert _elements(back) == _elements(e)
    assert (back.uid, back.type, back.time_ms, back.stale_ms, back.lat, back.lon) == (
        e.uid, e.type, e.time_ms, e.stale_ms, e.lat, e.lon,
    )


@pytest.mark.parametrize("name", NAMES)
def test_envelope_is_much_smaller_than_xml(name):
    e = vector(name)
    assert len(encode_event(e)) < 0.6 * len(e.to_xml())


def test_every_flag_decodes():
    import op_tak.envelope as env
    from op_tak.takproto import encode_message

    e = vector("geochat-all.xml")
    raw = encode_message(e)
    for flag, body in ((0, raw), (env.FLAG_ZLIB, zlib.compress(raw)), (env.FLAG_ZDICT_V1, env._deflate(raw, env.ZDICT_V1))):
        content = COT_PREFIX + base64.b64encode(bytes([flag]) + body).decode()
        assert decode_event(content).uid == e.uid


@pytest.mark.parametrize(
    "content",
    [
        "hello",
        COT_PREFIX + "!!!",
        COT_PREFIX + base64.b64encode(b"\x80abc").decode(),
        COT_PREFIX + base64.b64encode(b"\x01notzlib").decode(),
        COT_PREFIX + base64.b64encode(b"\x00\x12\x00").decode(),
    ],
)
def test_bad_envelopes(content):
    with pytest.raises(EnvelopeError):
        decode_event(content)


def test_zip_bomb_is_refused():
    bomb = zlib.compress(b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(EnvelopeError):
        decode_event(COT_PREFIX + base64.b64encode(b"\x01" + bomb).decode())


def test_hello():
    h = Hello("op-tak-1", "ALPHA", "0.1.0", known=["off1abc", "junk"])
    back = decode_control(h.encode())
    assert back.gateway_uid == "op-tak-1" and back.callsign == "ALPHA"
    assert back.known == ["off1abc"]
    with pytest.raises(EnvelopeError):
        decode_control("OPTAKC1 {\"t\":\"other\"}")
