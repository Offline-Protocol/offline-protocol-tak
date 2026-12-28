# SPDX-License-Identifier: AGPL-3.0-only
import pytest
from helpers import vector

from op_tak.framing import FramingError, StreamDecoder
from op_tak.takproto import event_to_stream


def test_splits_xml_and_protobuf_in_any_chunking():
    a = vector("pli-atak.xml")
    b = vector("geochat-all.xml")
    stream = a.to_xml() + b"\n" + event_to_stream(b) + a.to_xml(declaration=False)
    for size in (1, 3, 7, 64, len(stream)):
        dec = StreamDecoder()
        out = []
        for i in range(0, len(stream), size):
            out += dec.feed(stream[i : i + size])
        assert [k for k, _ in out] == ["xml", "proto", "xml"]


def test_self_closing_event():
    dec = StreamDecoder()
    out = dec.feed(b'<event uid="x" type="t-x-c-t"/><event uid="y"><point/></event>')
    assert len(out) == 2


def test_garbage_closes():
    with pytest.raises(FramingError):
        StreamDecoder().feed(b"HELLO")


def test_oversize_frame_closes():
    with pytest.raises(FramingError):
        StreamDecoder(max_message=100).feed(b"\xbf\xe8\x07")  # 1000 bytes
    with pytest.raises(FramingError):
        StreamDecoder(max_message=100).feed(b"<event uid='x'>" + b"a" * 200)
