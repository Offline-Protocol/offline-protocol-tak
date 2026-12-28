# SPDX-License-Identifier: AGPL-3.0-only
"""Cutting a TCP byte stream into CoT messages.

TAK streams carry either concatenated XML ``<event>`` documents (protocol
version 0) or ``0xbf <length varint> <TakMessage>`` frames (version 1). A
client may switch from XML to protobuf after negotiation, and some clients
send protobuf without negotiating, so the decoder detects the form of each
message from its first byte.
"""

from __future__ import annotations

import re

from .takproto import MAGIC, ProtoError, decode_varint

_EVENT_OPEN = re.compile(rb"<event[\s>/]")
_EVENT_CLOSE = b"</event>"


class FramingError(ValueError):
    """The stream cannot be cut into messages; the connection should close."""


class StreamDecoder:
    """Feed bytes in, take ``("xml", bytes)`` and ``("proto", bytes)`` out."""

    def __init__(self, max_message: int = 1 << 20) -> None:
        self._buf = bytearray()
        self._max = max_message
        #: How far the buffer has been searched for the end of the current
        #: XML event, so a message fed in many small pieces is scanned once.
        self._scanned = 0

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        self._buf.extend(data)
        out: list[tuple[str, bytes]] = []
        while True:
            item = self._next()
            if item is None:
                break
            out.append(item)
        if len(self._buf) > self._max:
            raise FramingError(f"no complete message in {len(self._buf)} bytes")
        return out

    def _next(self) -> tuple[str, bytes] | None:
        buf = self._buf
        # Skip whitespace and NULs between messages.
        i = 0
        while i < len(buf) and buf[i] in b" \t\r\n\x00":
            i += 1
        if i:
            del buf[:i]
            self._scanned = 0
        if not buf:
            return None
        if buf[0] == MAGIC:
            try:
                length, pos = decode_varint(bytes(buf[: 11]), 1)
            except ProtoError:
                if len(buf) >= 11:
                    raise FramingError("bad protobuf length prefix") from None
                return None
            if length == 0 or length > self._max:
                raise FramingError(f"protobuf frame of {length} bytes refused")
            if len(buf) < pos + length:
                return None
            body = bytes(buf[pos : pos + length])
            del buf[: pos + length]
            self._scanned = 0
            return ("proto", body)
        if buf[0] == ord("<"):
            match = _EVENT_OPEN.search(buf)
            if match is None:
                # A prolog or comment with no event yet; wait for more.
                if len(buf) > 4096 and b"<event" not in buf:
                    raise FramingError("XML with no <event> element")
                return None
            start = match.start()
            # Self-closing <event .../>: find the end of the start tag.
            tag_end = buf.find(b">", start)
            if tag_end != -1 and buf[tag_end - 1 : tag_end] == b"/":
                body = bytes(buf[: tag_end + 1])
                del buf[: tag_end + 1]
                self._scanned = 0
                return ("xml", body)
            end = buf.find(_EVENT_CLOSE, max(start, self._scanned - len(_EVENT_CLOSE) + 1))
            if end == -1:
                self._scanned = len(buf)
                return None
            end += len(_EVENT_CLOSE)
            body = bytes(buf[:end])
            del buf[:end]
            self._scanned = 0
            return ("xml", body)
        raise FramingError(f"unexpected byte 0x{buf[0]:02x} at the start of a message")
