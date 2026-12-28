# SPDX-License-Identifier: AGPL-3.0-only
"""Fuzz and property tests for every parser the gateway runs on input it does
not control: CoT XML, TAK protobuf (mesh and stream framing), the stream
splitter, the mesh envelope and the gateway hello.

Two rules are checked for every case, generated or mutated:

1. A parser either accepts the input or raises its own error type. Any
   other exception is a bug.
2. Whatever a parser accepts can be written out again in every form the
   gateway writes (XML to clients and multicast, protobuf mesh and stream
   frames, the mesh envelope, the flow-tagged copy), and reads back the
   same. An event that is accepted but cannot be written fails later, on
   the far side, where nobody sees why.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET

from fuzzing import DERANDOMIZE, cases, chunks, envelopes, mutate, proto_messages, rng, vector_bytes
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from op_tak import codec, envelope, takproto
from op_tak.cot import MAX_TIME_MS, CotError, CotEvent, parse_xml
from op_tak.envelope import EnvelopeError
from op_tak.framing import FramingError, StreamDecoder

FUZZ = settings(
    max_examples=cases(1500),
    deadline=None,
    derandomize=DERANDOMIZE,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


def canonical_detail(detail_xml: str | None) -> str:
    if detail_xml is None:
        return ""
    return ET.canonicalize(f"<detail>{detail_xml}</detail>", strip_text=True)


def assert_same(a: CotEvent, b: CotEvent) -> None:
    assert (a.uid, a.type, a.how) == (b.uid, b.type, b.how)
    assert (a.time_ms, a.start_ms, a.stale_ms) == (b.time_ms, b.start_ms, b.stale_ms)
    for name in ("lat", "lon", "hae", "ce", "le"):
        x, y = getattr(a, name), getattr(b, name)
        assert x == y or (x == 0.0 and y == 0.0), (name, x, y)
    assert canonical_detail(a.detail_xml) == canonical_detail(b.detail_xml)


def assert_writable(event: CotEvent) -> None:
    """Every way the gateway writes an accepted event works and reads back."""
    # XML, as written to TCP clients and multicast.
    again = parse_xml(event.to_xml())
    assert_same(event, again)
    # TAK protobuf stream frames (negotiated clients) and mesh datagrams.
    for structured in (True, False):
        decoded, _ = takproto.decode_message(takproto.encode_message(event, structured=structured))
        assert decoded is not None
        assert (decoded.uid, decoded.type, decoded.how, decoded.time_ms, decoded.stale_ms) == (
            event.uid, event.type, event.how, event.time_ms, event.stale_ms,
        )
        if not structured:  # the whole detail in xmlDetail: exact
            assert canonical_detail(decoded.detail_xml or None) == canonical_detail(event.detail_xml or None)
    dgram = codec.encode_for_mesh_lan(event, "protobuf")
    assert codec.decode_datagram(dgram).uid == event.uid
    # The mesh envelope between gateways.
    over_mesh = envelope.decode_event(envelope.encode_event(event))
    assert (over_mesh.uid, over_mesh.type, over_mesh.time_ms) == (event.uid, event.type, event.time_ms)
    # What the receiving gateway emits: the flow-tagged copy, as XML.
    tagged = over_mesh.with_flow_tag("op-tak-gw")
    assert parse_xml(tagged.to_xml()).crossed_gateway()
    event.addressed()
    event.crossed_gateway()


# -- mutated real traffic -----------------------------------------------------


def test_xml_parser_on_mutated_vectors():
    r = rng("xml")
    seeds = vector_bytes()
    accepted = 0
    for _ in range(cases(6000)):
        data = mutate(r.choice(seeds), r)
        try:
            event = parse_xml(data)
        except CotError:
            continue
        accepted += 1
        assert_writable(event)
    assert accepted > 100  # the mutations must also produce valid events, or the test proves little


def test_protobuf_decoder_on_mutated_messages():
    r = rng("proto")
    seeds = proto_messages()
    accepted = 0
    for _ in range(cases(6000)):
        data = mutate(r.choice(seeds), r)
        try:
            event, _ = takproto.decode_message(data)
        except takproto.ProtoError:
            continue
        if event is not None:
            accepted += 1
            assert_writable(event)
    assert accepted > 50


def test_mesh_datagrams_on_mutated_input():
    r = rng("dgram")
    seeds = [takproto.frame_mesh(m) for m in proto_messages()] + vector_bytes()
    for _ in range(cases(6000)):
        data = mutate(r.choice(seeds), r)
        try:
            event = codec.decode_datagram(data)
        except codec.DecodeError:
            continue
        if event is not None:
            assert_writable(event)


def test_stream_splitter_on_mutated_streams_cut_at_random():
    """XML and protobuf frames back to back, some broken, delivered in random
    pieces. The splitter must either yield messages or raise FramingError,
    and never yield more bytes than it was fed."""
    r = rng("stream")
    xml = vector_bytes()
    frames = [takproto.frame_stream(m) for m in proto_messages()]
    for _ in range(cases(2500)):
        parts = []
        for _ in range(r.randint(1, 5)):
            part = r.choice(xml + frames)
            parts.append(mutate(part, r) if r.random() < 0.4 else part)
        stream = b"".join(parts)
        decoder = StreamDecoder(1 << 16)
        total = 0
        try:
            for piece in chunks(stream, r):
                for kind, body in decoder.feed(piece):
                    assert kind in ("xml", "proto")
                    total += len(body)
                    try:
                        event = codec.decode_stream_item(kind, body)
                    except codec.DecodeError:
                        continue
                    if event is not None:
                        assert_writable(event)
        except FramingError:
            continue
        assert total <= len(stream)


def test_stream_splitter_yields_the_same_messages_however_the_stream_is_cut():
    r = rng("cut")
    xml = vector_bytes()
    frames = [takproto.frame_stream(m) for m in proto_messages()]
    for _ in range(cases(1000)):
        stream = b"".join(r.choice(xml + frames) + r.choice([b"", b"\n", b"\x00", b"  "]) for _ in range(6))
        whole = StreamDecoder().feed(stream)
        decoder = StreamDecoder()
        pieces = []
        for piece in chunks(stream, r):
            pieces += decoder.feed(piece)
        assert pieces == whole and len(whole) == 6


def test_envelope_decoder_on_mutated_envelopes():
    r = rng("envelope")
    seeds = envelopes()
    for _ in range(cases(6000)):
        data = mutate(r.choice(seeds), r)
        try:
            event = envelope.decode_event(data.decode("latin-1"))
        except EnvelopeError:
            continue
        assert_writable(event)


def test_hello_decoder_on_mutated_hellos():
    r = rng("hello")
    seed = envelope.Hello("gw", "CALL", "0.1", known=["off1" + "q" * 38], reply=True).encode().encode()
    for _ in range(cases(4000)):
        data = mutate(seed, r)
        try:
            hello = envelope.decode_control(data.decode("utf-8", "replace"))
        except EnvelopeError:
            continue
        assert isinstance(hello.gateway_uid, str) and len(hello.gateway_uid) <= 128
        assert all(k.startswith("off1") and len(k) < 128 for k in hello.known) and len(hello.known) <= 64


# -- generated events -----------------------------------------------------------


def _xml_char(c: str) -> bool:
    o = ord(c)
    return o in (0x9, 0xA, 0xD) or 0x20 <= o <= 0xD7FF or 0xE000 <= o <= 0xFFFD or 0x10000 <= o <= 0x10FFFF


xml_text = st.text(st.characters(exclude_categories=("Cs",)).filter(_xml_char), max_size=24)
any_text = st.text(st.characters(exclude_categories=("Cs",)), max_size=24)
names = st.from_regex(r"[A-Za-z_][A-Za-z0-9_.-]{0,8}", fullmatch=True)
times = st.integers(min_value=0, max_value=MAX_TIME_MS)


def _elements(depth: int = 0):
    children = st.lists(st.deferred(lambda: _elements(depth + 1)), max_size=3) if depth < 4 else st.just([])
    return st.builds(
        lambda tag, attrs, text, tail, kids: (tag, attrs, text, tail, kids),
        names, st.dictionaries(names, xml_text, max_size=3), xml_text, xml_text, children,
    )


def _build(spec, parent: ET.Element) -> None:
    tag, attrs, text, tail, kids = spec
    el = ET.SubElement(parent, tag, attrs)
    el.text = text or None
    el.tail = tail or None
    for k in kids:
        _build(k, el)


@st.composite
def xml_events(draw):
    root = ET.Element("event", {
        "version": "2.0",
        "uid": draw(xml_text.filter(lambda s: s.strip() != "" and s == s.strip()) | names),
        "type": draw(names),
        "how": draw(names),
    })
    t = draw(times)
    stale = draw(st.integers(min_value=max(t, 1), max_value=MAX_TIME_MS))  # stale 0 is refused
    from op_tak.cot import format_time

    root.set("time", format_time(t))
    root.set("start", format_time(t))
    root.set("stale", format_time(stale))
    finite = {"allow_nan": False, "allow_infinity": False}
    ET.SubElement(root, "point", {
        "lat": repr(draw(st.floats(-90, 90, **finite))),
        "lon": repr(draw(st.floats(-180, 180, **finite))),
        "hae": repr(draw(st.floats(-1e6, 1e6, **finite))),
        "ce": repr(draw(st.floats(0, 1e7, **finite))),
        "le": repr(draw(st.floats(0, 1e7, **finite))),
    })
    if draw(st.booleans()):
        detail = ET.SubElement(root, "detail")
        detail.text = draw(xml_text) or None
        for spec in draw(st.lists(_elements(), max_size=4)):
            _build(spec, detail)
    return ET.tostring(root)


@FUZZ
@given(xml_events())
def test_generated_xml_events_are_accepted_and_written_back_exactly(data):
    """Any well-formed CoT event, whatever text, entities or nesting its
    detail holds, is accepted and written back unchanged."""
    event = parse_xml(data)
    assert_writable(event)
    source = ET.fromstring(data).find("detail")
    if source is None:
        assert event.detail_xml is None
    else:
        assert canonical_detail(event.detail_xml) == ET.canonicalize(
            ET.tostring(source, encoding="unicode"), strip_text=True
        )


@FUZZ
@given(
    uid=any_text, etype=any_text, how=any_text, access=any_text, callsign=any_text, xml_detail=any_text,
    t=times, life=st.integers(0, 10**12),
    lat=st.floats(), lon=st.floats(), hae=st.floats(), battery=st.integers(0, 2**64 - 1),
    speed=st.floats(), group=any_text,
)
def test_any_protobuf_message_is_refused_or_writable(
    uid, etype, how, access, callsign, xml_detail, t, life, lat, lon, hae, battery, speed, group
):
    """TAK protobuf carries arbitrary Unicode strings and doubles; XML cannot.
    The decoder must refuse what the gateway could not write as XML."""
    s, m, u, d = takproto._str, takproto._msg, takproto._uint, takproto._double
    detail = (
        s(1, xml_detail)
        + m(2, s(2, callsign), always=True)
        + m(3, s(1, group), always=True)
        + m(5, u(1, battery), always=True)
        + m(7, d(1, speed), always=True)
    )
    ev = (
        s(1, etype) + s(2, access) + s(5, uid) + u(6, t) + u(7, t) + u(8, t + life) + s(9, how)
        + d(10, lat) + d(11, lon) + d(12, hae) + m(15, detail, always=True)
    )
    try:
        event, _ = takproto.decode_message(m(2, ev, always=True))
    except takproto.ProtoError:
        return
    assert event is not None
    for value in (event.lat, event.lon, event.hae):
        assert math.isfinite(value)
    assert_writable(event)


@FUZZ
@given(st.binary(max_size=600))
def test_arbitrary_bytes_never_crash_any_decoder(data):
    for fn, errors in (
        (parse_xml, (CotError,)),
        (lambda b: takproto.decode_message(b), (takproto.ProtoError,)),
        (codec.decode_datagram, (codec.DecodeError,)),
        (lambda b: envelope.decode_event(b.decode("latin-1")), (EnvelopeError,)),
        (lambda b: envelope.decode_event("OPTAK1 " + b.hex()), (EnvelopeError,)),
        (lambda b: envelope.decode_control("OPTAKC1 " + b.decode("latin-1")), (EnvelopeError,)),
        (lambda b: StreamDecoder(4096).feed(b), (FramingError,)),
    ):
        try:
            fn(data)
        except errors:
            pass
