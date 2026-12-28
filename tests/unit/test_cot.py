# SPDX-License-Identifier: AGPL-3.0-only
import pytest
from helpers import vector, vector_bytes

from op_tak import codec, takproto
from op_tak.cot import MAX_DEPTH, CotError, format_time, parse_time, parse_xml


def test_parses_the_atak_position_vector():
    e = parse_xml(vector_bytes("pli-atak.xml"))
    assert e.uid == "ANDROID-589520ccfcd20f01"
    assert e.type == "a-f-G-U-C"
    assert e.how == "h-e"
    assert e.time_ms == parse_time("2020-02-08T18:10:44.000Z", "time")
    assert e.stale_ms - e.time_ms == 27_000
    assert e.lat == pytest.approx(43.97957317)
    assert e.hae == pytest.approx(26.767999197695)
    assert e.ce == 9999999.0
    assert 'callsign="Cool Bear"' in e.detail_xml


def test_time_round_trip_and_forms():
    ms = parse_time("2020-02-08T18:10:44.123Z", "time")
    assert format_time(ms) == "2020-02-08T18:10:44.123Z"
    assert parse_time("2020-02-08T18:10:44Z", "t") == ms - 123
    assert parse_time("2020-02-08T18:10:44.1234567Z", "t") == ms - 123 + 123  # 7 digits truncated
    assert parse_time("2020-02-08T20:10:44.123+02:00", "t") == ms


@pytest.mark.parametrize(
    "xml",
    [
        b"<notevent/>",
        b"<event type='a-f' time='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z'><point lat='1' lon='2'/></event>",
        b"<event uid='x' time='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z'><point lat='1' lon='2'/></event>",
        b"<event uid='x' type='a' time='garbage' stale='2020-01-01T00:01:00Z'><point lat='1' lon='2'/></event>",
        b"<event uid='x' type='a' time='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z'></event>",
        b"<event uid='x' type='a' time='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z'><point lat='n' lon='2'/></event>",
        b"<event",
    ],
)
def test_refuses_unusable_events(xml):
    with pytest.raises(CotError):
        parse_xml(xml)


def test_refuses_entity_expansion():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
        b"<event uid='&lol2;' type='a' time='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z'>"
        b"<point lat='1' lon='2'/></event>"
    )
    with pytest.raises(CotError):
        parse_xml(bomb)


def test_xml_round_trip_keeps_every_field():
    e = vector("geochat-all.xml")
    again = parse_xml(e.to_xml())
    assert again.uid == e.uid and again.type == e.type and again.how == e.how
    assert (again.time_ms, again.start_ms, again.stale_ms) == (e.time_ms, e.start_ms, e.stale_ms)
    assert again.lat == e.lat and again.lon == e.lon and again.hae == e.hae
    assert again.detail_xml == e.detail_xml
    assert "Rally point moved north 200 m" in again.detail_xml


def test_flow_tag_marks_and_detects():
    e = vector("pli-atak.xml")
    assert not e.crossed_gateway()
    tagged = e.with_flow_tag("op-tak-abc")
    assert tagged.crossed_gateway()
    assert "opTakop_tak_abc" in tagged.flow_tags()
    # The rest of the detail is unchanged.
    assert 'callsign="Cool Bear"' in tagged.detail_xml
    assert tagged.dedup_key == e.dedup_key


def test_attribute_escaping():
    e = vector("pli-atak.xml", uid='a"b<c>&d')
    assert parse_xml(e.to_xml()).uid == 'a"b<c>&d'


def test_stale():
    e = vector("pli-atak.xml")
    assert not e.is_stale()
    assert e.is_stale(now=e.stale_ms)
    assert e.is_stale(now=e.stale_ms - 1000, margin_ms=2000)


EVENT = (
    "<event version='2.0' uid='x' type='a-f-G' time='2020-01-01T00:00:00Z' "
    "start='2020-01-01T00:00:00Z' stale='2020-01-01T00:01:00Z' how='m-g'>"
    "<point lat='{lat}' lon='{lon}' hae='{hae}' ce='{ce}' le='{le}'/>{detail}</event>"
)


def event_xml(lat="1", lon="2", hae="0", ce="9999999", le="9999999", detail=""):
    return EVENT.format(lat=lat, lon=lon, hae=hae, ce=ce, le=le, detail=detail).encode()


@pytest.mark.parametrize(
    "point",
    [
        {"lat": "999"},
        {"lat": "-90.0001"},
        {"lon": "-999"},
        {"lon": "180.5"},
        {"lat": "nan"},
        {"lon": "inf"},
        {"hae": "nan"},
        {"hae": "-inf"},
        {"ce": "inf"},
        {"le": "NaN"},
        {"hae": "1e300"},
        {"ce": "-1e200"},
    ],
)
def test_refuses_impossible_coordinates(point):
    with pytest.raises(CotError):
        parse_xml(event_xml(**point))
    # The same through the datagram decoder: a DecodeError, nothing else.
    with pytest.raises(codec.DecodeError):
        codec.decode_datagram(event_xml(**point))


def test_accepts_the_edges_and_the_unknown_value():
    e = parse_xml(event_xml(lat="-90", lon="180", hae="9999999.0", ce="9999999", le="0"))
    assert (e.lat, e.lon, e.hae) == (-90.0, 180.0, 9999999.0)
    assert parse_xml(e.to_xml()).lat == -90.0


def test_refuses_deep_nesting_without_recursion_errors():
    deep = "<a>" * 5000 + "</a>" * 5000
    with pytest.raises(CotError):
        parse_xml(event_xml(detail=f"<detail>{deep}</detail>"))
    with pytest.raises(codec.DecodeError):
        codec.decode_stream_item("xml", event_xml(detail=f"<detail>{deep}</detail>"))
    ok = "<a>" * (MAX_DEPTH - 3) + "</a>" * (MAX_DEPTH - 3)
    e = parse_xml(event_xml(detail=f"<detail>{ok}</detail>"))
    assert e.with_flow_tag("gw").crossed_gateway()


def test_refuses_out_of_range_times():
    with pytest.raises(CotError):
        parse_xml(event_xml().replace(b"time='2020-01-01T00:00:00Z'", b"time='1900-01-01T00:00:00Z'"))


@pytest.mark.parametrize(
    "fields",
    [
        {"lat": float("nan")},
        {"lat": 999.0},
        {"lon": -999.0},
        {"hae": float("inf")},
        {"ce": float("-inf")},
        {"le": float("nan")},
        {"time_ms": 2**62},
        {"stale_ms": 2**62},
        {"detail_xml": "<a>" * 5000 + "</a>" * 5000},
        {"detail_xml": "<unclosed>"},
    ],
)
def test_protobuf_input_is_checked_the_same_way(fields):
    body = takproto.encode_message(_with(parse_xml(event_xml()), fields), structured=False)
    with pytest.raises(takproto.ProtoError):
        takproto.decode_message(body)
    with pytest.raises(codec.DecodeError):
        codec.decode_stream_item("proto", body)


@pytest.mark.parametrize("name", ["caveat", "releasableTo", "releasableto", "releasable_to"])
def test_xml_does_not_silently_remove_handling_attributes(name):
    data = event_xml().replace(b"<event ", f'<event {name}="example" '.encode(), 1)
    with pytest.raises(codec.DecodeError, match="handling"):
        codec.decode_datagram(data)


@pytest.mark.parametrize("number", [16, 17])
def test_protobuf_does_not_silently_remove_handling_fields(number):
    good = takproto.encode_message(parse_xml(event_xml()))
    event = takproto._get(takproto._fields(good), 2, "msg")
    field = takproto._str(number, "example")
    # Singular embedded messages are merged on the wire.
    for body in (takproto._msg(2, event + field), takproto._msg(2, field) + good):
        with pytest.raises(codec.DecodeError, match="handling"):
            codec.decode_stream_item("proto", body)


def test_protobuf_rejects_unsupported_encoded_detail():
    good = takproto.encode_message(parse_xml(event_xml()))
    extension = takproto._msg(8, takproto._uint(1, 1) + takproto._msg(2, b"example"))
    with pytest.raises(codec.DecodeError, match="extension"):
        codec.decode_datagram(takproto.frame_mesh(takproto._msg(2, takproto._msg(15, extension)) + good))


def _with(e, fields):
    for k, v in fields.items():
        setattr(e, k, v)
    return e


def test_non_finite_numbers_in_a_typed_detail_field_are_refused():
    import struct

    # A track whose speed is NaN, written straight into the typed field.
    track = b"\x09" + struct.pack("<d", float("nan"))
    detail = b"\x3a" + takproto.encode_varint(len(track)) + track  # field 7, length-delimited
    e = parse_xml(event_xml())
    good = takproto.encode_message(e, structured=False)
    # Re-encode with the detail field appended inside cotEvent.
    body = takproto._msg(2, takproto._get(takproto._fields(good), 2, "msg") + takproto._msg(15, detail, True), True)
    with pytest.raises(takproto.ProtoError):
        takproto.decode_message(body)
    # From XML, a non-finite speed stays in xmlDetail rather than the typed field.
    nan_track = parse_xml(event_xml(detail='<detail><track speed="nan" course="1"/></detail>'))
    again, _ = takproto.decode_message(takproto.encode_message(nan_track))
    assert 'speed="nan"' in again.detail_xml


def test_writing_never_raises_on_odd_numbers():
    from op_tak.cot import _num

    assert _num(float("nan")) == "nan" and _num(float("inf")) == "inf" and _num(2.0) == "2.0"


EV = (
    '<event version="2.0" uid="NBSP-1" type="a-f-G-U-C" time="2026-12-26T00:00:00Z" '
    'start="2026-12-26T00:00:00Z" stale="2026-12-26T00:05:00Z" how="m-g">'
    '<point lat="1" lon="2" hae="0" ce="0" le="0"/><detail>{}</detail></event>'
)


def test_text_that_is_only_unicode_space_is_kept():
    """Only space, tab, CR and LF are XML whitespace. Python's str.strip()
    also removes U+00A0 and other Unicode spaces, so detail text made of a
    no-break space was dropped (unit fuzz, Python 3.13)."""
    for text in ("\u00a0", "\u2003", "\u3000"):
        ev = parse_xml(EV.format(text))
        assert text in (ev.detail_xml or ""), repr(ev.detail_xml)
        assert text in ev.to_xml().decode("utf-8")


def test_an_element_holding_only_unicode_space_is_not_moved_to_a_typed_field():
    ev = parse_xml(EV.format('<contact callsign="X">\u00a0</contact>'))
    msg = takproto.encode_message(ev, structured=True)
    back, _ = takproto.decode_message(msg)
    assert "\u00a0" in (back.detail_xml or ""), repr(back.detail_xml)
