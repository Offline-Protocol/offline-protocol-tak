# SPDX-License-Identifier: AGPL-3.0-only
"""Mutation helpers for the fuzz tests: take real CoT (the vectors, their
protobuf and envelope forms) and break it in the ways hostile or broken
senders do. Seeded, so a failure in CI can be replayed locally with the
same ``FUZZ_SEED``.

``FUZZ_SCALE`` scales every fuzz test (the long run in fuzz-long.yml raises it).
"""

from __future__ import annotations

import os
import random
from pathlib import Path

from op_tak import takproto
from op_tak.cot import parse_xml
from op_tak.envelope import encode_event

VECTORS = Path(__file__).parent / "vectors"
SEED = int(os.environ.get("FUZZ_SEED", "20261226"))
SCALE = float(os.environ.get("FUZZ_SCALE", "1"))
#: Pull requests run the same cases every time; the scheduled long run sets
#: FUZZ_RANDOM=1 so Hypothesis explores new ones.
DERANDOMIZE = os.environ.get("FUZZ_RANDOM") != "1"


def cases(n: int) -> int:
    """How many cases a fuzz test runs: ``n`` times ``FUZZ_SCALE``."""
    return max(1, int(n * SCALE))


def rng(salt: str) -> random.Random:
    return random.Random(f"{SEED}:{salt}")


def vector_bytes() -> list[bytes]:
    return [p.read_bytes() for p in sorted(VECTORS.glob("*.xml"))]


def proto_messages() -> list[bytes]:
    return [takproto.encode_message(parse_xml(v)) for v in vector_bytes()]


def envelopes() -> list[bytes]:
    return [encode_event(parse_xml(v)).encode() for v in vector_bytes()]


#: Fragments that break parsers: markup, entities, framing bytes, numbers
#: that are not numbers, and times at the edges.
TOKENS = [
    b"<", b">", b"&", b'"', b"'", b"/>", b"<!--", b"-->", b"]]>", b"<![CDATA[", b"&amp;", b"&lt;",
    b"&#0;", b"&#1;", b"&#xFFFE;", b"&#x1F600;", b"\x00", b"\x01", b"\x1b", b"\xbf", b"\xff", b"\xc3\x28",
    b"\xed\xa0\x80", b"</event>", b"<event>", b"<event/>", b"<detail>", b"</detail>", b"<point/>",
    b"nan", b"NaN", b"inf", b"-inf", b"1e309", b"-1e999", b"0x10", b"91", b"-181", b"9999999",
    b"9999-12-31T23:59:59.999Z", b"0001-01-01T00:00:00Z", b"1969-12-31T23:59:59Z", b"2026-02-30T00:00:00Z",
    b"2026-12-26T00:00:00.123456789123Z", b"T", b"Z", b"+25:00",
    b'<!DOCTYPE x [<!ENTITY a "b">]>', b"&a;", b"<?xml version='1.0'?>", b"\r\n", b"\t", b" " * 64,
    bytes([0xBF, 0x01, 0xBF]), bytes([0xBF, 0xFF, 0xFF, 0xFF, 0xFF, 0x0F]), b"\x80" * 11,
]


def mutate(data: bytes, r: random.Random, rounds: int | None = None) -> bytes:
    b = bytearray(data)
    for _ in range(rounds if rounds is not None else r.randint(1, 8)):
        if not b:
            b = bytearray(r.choice(TOKENS))
        i = r.randrange(len(b) + 1)
        op = r.randrange(9)
        if op == 0 and i < len(b):
            b[i] = r.randrange(256)  # flip a byte
        elif op == 1:
            del b[i : i + r.randint(1, 32)]  # cut
        elif op == 2:
            b[i:i] = bytes(r.randrange(256) for _ in range(r.randint(1, 16)))  # random insert
        elif op == 3:
            b[i:i] = r.choice(TOKENS)  # hostile token
        elif op == 4 and b:
            j = r.randrange(len(b))
            b[i:i] = b[j : j + r.randint(1, 64)]  # duplicate a slice
        elif op == 5:
            del b[i:]  # truncate
        elif op == 6 and i < len(b):
            b[i] ^= 1 << r.randrange(8)  # bit flip
        elif op == 7:
            b[i:i] = b"A" * r.choice([1, 100, 4096, 70000])  # grow a field
        else:
            # Swap two slices.
            j = r.randrange(len(b) + 1)
            lo, hi = sorted((i, j))
            b[lo:hi] = b[lo:hi][::-1]
    return bytes(b)


def chunks(data: bytes, r: random.Random) -> list[bytes]:
    """Cut a byte stream the way TCP might deliver it: single bytes, small
    pieces, or large reads."""
    out = []
    pos = 0
    while pos < len(data):
        n = r.choice([1, 2, 3, 7, 64, 500, 1460, 65536])
        out.append(data[pos : pos + n])
        pos += n
    return out
