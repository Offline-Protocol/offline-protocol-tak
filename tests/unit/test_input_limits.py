# SPDX-License-Identifier: AGPL-3.0-only
"""Regression tests for input the gateway must refuse or bound: found by the
fuzz tests and by flooding a gateway with hostile clients."""

from __future__ import annotations

import time
import tracemalloc
from dataclasses import replace

import pytest
from fakes import FakeBus, FakeMesh
from helpers import vector

from op_tak import cot, envelope, takproto
from op_tak.config import from_dict
from op_tak.cot import CotError, make_event, parse_xml
from op_tak.framing import StreamDecoder
from op_tak.gateway import Gateway
from op_tak.tak_io import MAX_STREAM_MESSAGE

#: The longest uid the gateway accepts (1024 characters).
MAX_UID_CHARS = getattr(cot, "MAX_UID_CHARS", 1024)


def gateway(**sections) -> Gateway:
    data = {
        "gateway": {"name": "g", "status_listen": "", "store_key_env": ""},
        "multicast": {"enabled": False},
        "tcp": {"enabled": False},
    }
    for k, v in sections.items():
        data.setdefault(k, {}).update(v)
    g = Gateway(from_dict(data), FakeMesh(FakeBus(), "off1gggggggggggggggg"))
    g.mesh.on_event = g.on_mesh_event
    return g


def test_text_directly_inside_detail_is_escaped_when_written_back():
    """``<detail>Tom &amp; Jerry</detail>`` used to come back out as
    ``Tom & Jerry``: malformed XML for every client on the far side, and the
    mesh send failed."""
    raw = vector("marker-spot.xml").to_xml().replace(b"<detail>", b"<detail>Tom &amp; Jerry &lt;3 ")
    event = parse_xml(raw)
    again = parse_xml(event.to_xml())
    assert again.detail_element().text.startswith("Tom & Jerry <3")
    assert envelope.decode_event(envelope.encode_event(event)).detail_element().text.startswith("Tom & Jerry")
    assert parse_xml(event.with_flow_tag("gw").to_xml()).crossed_gateway()


@pytest.mark.parametrize("field", ["uid", "type", "how", "access", "qos", "opex"])
@pytest.mark.parametrize("char", ["\x00", "\x01", "\x08", "\x0b", "\x1f", "\ufffe", "\uffff"])
def test_protobuf_strings_xml_cannot_carry_are_refused(field, char):
    """TAK protobuf can carry control characters; XML cannot, even escaped.
    Such an event used to be accepted and then written to the far side's
    XML clients and multicast as malformed XML."""
    event = make_event("u-1", "a-f-G", 1.0, 2.0, detail_xml="")
    setattr(event, field, f"x{char}y")
    with pytest.raises(takproto.ProtoError):
        takproto.decode_message(takproto.encode_message(event))


def test_protobuf_tabs_and_newlines_are_kept_and_written_as_valid_xml():
    event = make_event("u\t1\n2", "a-f-G", 1.0, 2.0)
    decoded, _ = takproto.decode_message(takproto.encode_message(event))
    assert parse_xml(decoded.to_xml()).uid == "u\t1\n2"


def test_a_stale_time_of_zero_is_refused_in_xml_as_in_protobuf():
    raw = vector("pli-atak.xml").to_xml()
    event = parse_xml(raw)
    with pytest.raises(CotError):
        parse_xml(replace(event, time_ms=0, start_ms=0, stale_ms=0).to_xml())


def test_overlong_uids_and_types_are_refused():
    base = vector("pli-atak.xml")
    assert parse_xml(replace(base, uid="u" * MAX_UID_CHARS).to_xml()).uid == "u" * MAX_UID_CHARS
    for bad in (replace(base, uid="u" * (MAX_UID_CHARS + 1)), replace(base, type="a-" * 100)):
        with pytest.raises(CotError):
            parse_xml(bad.to_xml())
        with pytest.raises(takproto.ProtoError):
            takproto.decode_message(takproto.encode_message(bad))


def test_a_flood_of_unique_events_with_long_uids_has_bounded_memory():
    """Every local event is remembered for duplicate suppression. With uids
    of any length, 2000 events with 60 KB uids took over 100 MB; the caches
    now keep a fixed-size digest per event and long uids are refused."""
    g = gateway()
    base = vector("marker-spot.xml")
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    for i in range(2000):
        try:
            event = parse_xml(replace(base, uid=f"{i:06d}" + "U" * 60000).to_xml())
        except CotError:
            continue
        g.on_local_event(event, "tcp", None)
    for i in range(20000):
        g.on_local_event(replace(base, uid=f"{i:06d}" + "U" * (MAX_UID_CHARS - 6)), "tcp", None)
    grown = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    # 20000 events at the longest uid allowed, through every cache.
    assert grown < 40 * 1024 * 1024, f"{grown / 1e6:.1f} MB"


def test_events_bigger_than_the_size_limit_are_not_kept_for_replay():
    g = gateway(forward={"max_event_bytes": 4096})
    base = vector("marker-spot.xml")
    big = replace(base, uid="BIG", detail_xml=base.detail_xml + "<remarks>" + "x" * 100_000 + "</remarks>")
    big = parse_xml(big.to_xml())
    g._to_clients(big)
    small = parse_xml(replace(base, uid="SMALL").to_xml())
    g._to_clients(small)
    assert list(g.replay) == ["SMALL"]


def test_stream_splitter_work_is_linear_in_the_bytes_fed():
    """A client trickling a large event one byte at a time used to make the
    splitter rescan the whole buffer on every byte (quadratic): about 16 s of
    CPU for one 512 KB message on a fast machine."""
    msg = b'<event uid="x" type="a-f-G"><detail><remarks>' + b"A" * (MAX_STREAM_MESSAGE - 200)
    decoder = StreamDecoder(MAX_STREAM_MESSAGE)
    start = time.process_time()
    for i in range(len(msg)):
        decoder.feed(msg[i : i + 1])
    tail = b"</remarks></detail></event>"
    out = decoder.feed(tail)
    assert time.process_time() - start < 5.0
    assert out and out[0][1].endswith(b"</event>")
