import pytest
from helpers import vector, vector_bytes

from op_tak.cot import CotError, format_time, parse_time, parse_xml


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
