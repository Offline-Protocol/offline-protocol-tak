# SPDX-License-Identifier: AGPL-3.0-only
"""Our protobuf codec against an independent one (takproto on Google protobuf)."""

import pytest
from helpers import vector, vector_bytes

from op_tak import takproto as tp
from op_tak.cot import parse_xml

takproto = pytest.importorskip("takproto")
from takproto.proto import TakMessage  # noqa: E402

ALL = ["pli-atak.xml", "geochat-all.xml", "marker-spot.xml", "route.xml", "emergency-911.xml", "drawing-circle.xml"]


def test_varint():
    for n in (0, 1, 127, 128, 300, 2**32, 2**63 - 1):
        enc = tp.encode_varint(n)
        assert tp.decode_varint(enc, 0) == (n, len(enc))
    with pytest.raises(tp.ProtoError):
        tp.decode_varint(b"\x80\x80", 0)


@pytest.mark.parametrize("name", ALL)
def test_google_protobuf_reads_what_we_write(name):
    e = parse_xml(vector_bytes(name))
    msg = TakMessage()
    msg.ParseFromString(tp.encode_message(e))
    ev = msg.cotEvent
    assert ev.uid == e.uid and ev.type == e.type and ev.how == e.how
    assert ev.sendTime == e.time_ms and ev.startTime == e.start_ms and ev.staleTime == e.stale_ms
    assert ev.lat == pytest.approx(e.lat) and ev.lon == pytest.approx(e.lon)
    assert ev.hae == pytest.approx(e.hae) and ev.ce == pytest.approx(e.ce)


def test_typed_detail_fields_for_the_atak_example():
    e = parse_xml(vector_bytes("pli-atak.xml"))
    msg = TakMessage()
    msg.ParseFromString(tp.encode_message(e))
    d = msg.cotEvent.detail
    assert d.contact.callsign == "Cool Bear" and d.contact.endpoint == "192.168.1.10:4242:tcp"
    assert d.group.name == "Cyan" and d.group.role == "Sniper"
    assert d.precisionLocation.geopointsrc == "GPS" and d.precisionLocation.altsrc == "GPS"
    assert d.status.battery == 78
    assert d.takv.platform == "ATAK-CIV" and d.takv.os == "29"
    assert d.track.course == pytest.approx(80.24833892285461) and d.track.speed == 0.0
    # Only the element without a typed field stays as XML.
    assert d.xmlDetail.strip() == '<uid Droid="Cool Bear" />'


def test_an_element_with_extra_attributes_stays_in_xml_detail():
    e = parse_xml(vector_bytes("marker-spot.xml"))
    msg = TakMessage()
    msg.ParseFromString(tp.encode_message(e))
    d = msg.cotEvent.detail
    # <status readiness="true"/> is not the typed Status (battery only).
    assert not d.HasField("status")
    assert "readiness" in d.xmlDetail
    # <contact callsign="R 1"/> is.
    assert d.contact.callsign == "R 1"


@pytest.mark.parametrize("name", ALL)
def test_we_read_what_takproto_writes_mesh_and_stream(name):
    raw = vector_bytes(name)
    for ver in (takproto.TAKProtoVer.MESH, takproto.TAKProtoVer.STREAM):
        framed = bytes(takproto.xml2proto(raw, ver))
        if ver == takproto.TAKProtoVer.MESH:
            body = tp.unframe_mesh(framed)
        else:
            length, pos = tp.decode_varint(framed, 1)
            body = framed[pos : pos + length]
            assert len(body) == length
        event, _ = tp.decode_message(body)
        ref = parse_xml(raw)
        assert event.uid == ref.uid and event.type == ref.type
        assert event.time_ms == ref.time_ms and event.stale_ms == ref.stale_ms
        assert event.lat == pytest.approx(ref.lat) and event.lon == pytest.approx(ref.lon)


def test_takproto_parses_our_mesh_and_stream_framing():
    e = vector("pli-atak.xml")
    mesh = tp.event_to_mesh(e)
    assert mesh[:3] == b"\xbf\x01\xbf"
    parsed = takproto.parse_proto(bytearray(mesh))
    assert parsed.cotEvent.uid == e.uid
    stream = tp.event_to_stream(e)
    parsed = takproto.parse_proto(bytearray(stream))
    assert parsed.cotEvent.uid == e.uid and parsed.cotEvent.detail.contact.callsign == "Cool Bear"


@pytest.mark.parametrize("name", ALL)
def test_round_trip_structured_and_unstructured(name):
    e = parse_xml(vector_bytes(name))
    for structured in (True, False):
        back, _ = tp.decode_message(tp.encode_message(e, structured=structured))
        assert (back.uid, back.type, back.time_ms, back.start_ms, back.stale_ms) == (
            e.uid, e.type, e.time_ms, e.start_ms, e.stale_ms,
        )
        assert back.lat == e.lat and back.lon == e.lon and back.hae == e.hae
        if not structured:
            assert back.detail_xml == e.detail_xml
        # Either way the detail is well-formed XML holding the same elements.
        tags = sorted(c.tag for c in back.detail_element())
        assert tags == sorted(c.tag for c in e.detail_element())


def test_control_message():
    raw = tp.encode_message(None, tp.TakControl(1, 1, "abc"))
    msg = TakMessage()
    msg.ParseFromString(raw)
    assert msg.takControl.minProtoVersion == 1 and msg.takControl.contactUid == "abc"
    event, ctl = tp.decode_message(raw)
    assert event is None and ctl.max_proto_version == 1


@pytest.mark.parametrize(
    "bad",
    [b"\xbf", b"\xbf\x01", b"\xbf\x02\xbf\x12\x00", b"\x00\x01\xbf"],
)
def test_bad_mesh_headers(bad):
    with pytest.raises(tp.ProtoError):
        tp.decode_message(tp.unframe_mesh(bad))


@pytest.mark.parametrize("bad", [b"\x12\x05abc", b"\x0f", b"\x12\x02\x0a\x05", b"\x08"])
def test_malformed_protobuf_raises(bad):
    with pytest.raises(tp.ProtoError):
        tp.decode_message(bad)
