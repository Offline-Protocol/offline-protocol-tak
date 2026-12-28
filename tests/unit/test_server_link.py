# SPDX-License-Identifier: AGPL-3.0-only
"""The upstream TAK Server link against servers that misbehave: one that
presents a certificate from a CA we do not trust, one that does not speak
TLS at all, one that rejects our client certificate, one that drops the
connection, and one that goes away and comes back."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time

import pytest
from certs import make_pki

from op_tak import codec
from op_tak.config import ServerSection
from op_tak.framing import StreamDecoder
from op_tak.tak_io import ServerLink


class Server:
    """A minimal streaming CoT server. ``mode``: "relay" (offers protocol
    version 1 and records what it gets), "close" (closes as soon as a client
    connects), "silent" (accepts and never says or reads anything)."""

    def __init__(self, ssl_context=None, mode="relay", port=0):
        self.ssl = ssl_context
        self.mode = mode
        self.port = port
        self.accepted = 0
        self.received = []
        self.writers = []

    async def start(self):
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", self.port, ssl=self.ssl)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _accept(self, reader, writer):
        self.accepted += 1
        if self.mode == "close":
            writer.close()
            return
        if self.mode == "silent":
            await asyncio.sleep(3600)
            return
        self.writers.append(writer)
        writer.write(codec.protocol_support("srv").to_xml())
        dec = StreamDecoder()
        with contextlib.suppress(Exception):
            while data := await reader.read(65536):
                for kind, body in dec.feed(data):
                    ev = codec.decode_stream_item(kind, body)
                    if ev is not None and not ev.type.startswith("t-x-"):
                        self.received.append(ev)

    async def stop(self):
        self.server.close()
        for w in self.writers:
            with contextlib.suppress(Exception):
                w.transport.abort()
        self.writers.clear()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.server.wait_closed(), 2)


def server_ctx(pki, client_ca=None):
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(str(pki["server_cert"]), str(pki["server_key"]))
    if client_ca is not None:
        ctx.load_verify_locations(str(client_ca))
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def link_for(port, pki, tmp_path, **kw):
    cfg = ServerSection(
        enabled=True, host="localhost", port=port, tls=True, ca=str(pki["ca"]), cert=str(pki["client_cert"]),
        key=str(pki["client_key"]), reconnect_min=0.2, reconnect_max=3.0, **kw,
    )
    got = []
    return ServerLink(cfg, lambda source, event, conn=None: got.append(event), lambda: "gw-test", tmp_path / "s"), got


async def wait_until(pred, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_server_certificate_from_an_untrusted_ca_is_refused(tmp_path):
    ours, theirs = make_pki(tmp_path / "ours"), make_pki(tmp_path / "theirs")
    server = Server(server_ctx(theirs))
    await server.start()
    link, _ = link_for(server.port, ours, tmp_path)
    await link.start()
    try:
        assert await wait_until(lambda: "CERTIFICATE_VERIFY_FAILED" in link.last_error, 10), link.status()
        await asyncio.sleep(2)
        assert link.connects == 0 and link.state != "connected"
        # Backoff grows to reconnect_max: in 2 s at most a handful of tries.
        assert server.accepted <= 6, server.accepted
    finally:
        await link.stop()
        await server.stop()


async def test_a_server_that_does_not_speak_tls_is_not_connected(tmp_path):
    pki = make_pki(tmp_path / "pki")
    server = Server(None, mode="relay")  # plain TCP: answers the ClientHello with XML
    await server.start()
    link, _ = link_for(server.port, pki, tmp_path)
    await link.start()
    try:
        assert await wait_until(lambda: link.last_error != "", 20), link.status()
        assert link.connects == 0 and link.state != "connected", link.status()
    finally:
        await link.stop()
        await server.stop()


async def test_a_server_that_rejects_our_client_certificate_is_reported_and_backed_off(tmp_path):
    """With TLS 1.3 the server checks the client certificate after the
    client already thinks the handshake is done, so the link looked
    connected and then closed, over and over at reconnect_min, with an
    empty last_error."""
    ours, other = make_pki(tmp_path / "ours"), make_pki(tmp_path / "other")
    server = Server(server_ctx(ours, client_ca=other["ca"]))
    await server.start()
    link, _ = link_for(server.port, ours, tmp_path)
    await link.start()
    try:
        await asyncio.sleep(4)
        status = link.status()
        assert status["last_error"], f"the reason the server closed is not shown: {status}"
        assert server.accepted <= 6, f"no backoff: {server.accepted} connections in 4 s ({status})"
        assert status["state"] != "connected"
    finally:
        await link.stop()
        await server.stop()


async def test_a_server_that_closes_every_connection_is_backed_off(tmp_path):
    pki = make_pki(tmp_path / "pki")
    server = Server(server_ctx(pki), mode="close")
    await server.start()
    link, _ = link_for(server.port, pki, tmp_path)
    await link.start()
    try:
        await asyncio.sleep(4)
        assert server.accepted <= 6, f"no backoff: {server.accepted} connections in 4 s"
        assert link.status()["last_error"]
    finally:
        await link.stop()
        await server.stop()


async def test_a_silent_server_does_not_hang_the_link_in_the_handshake(tmp_path):
    pki = make_pki(tmp_path / "pki")
    raw = await asyncio.start_server(lambda r, w: asyncio.sleep(3600), "127.0.0.1", 0)  # TCP only, no TLS
    port = raw.sockets[0].getsockname()[1]
    link, _ = link_for(port, pki, tmp_path)
    await link.start()
    try:
        assert await wait_until(lambda: link.last_error != "", 25), link.status()
        assert link.state != "connected"
    finally:
        await link.stop()
        raw.close()


@pytest.mark.parametrize("how", ["server restarts", "server drops the connection"])
async def test_the_link_comes_back_after_the_server_does(tmp_path, how):
    pki = make_pki(tmp_path / "pki")
    server = Server(server_ctx(pki))
    await server.start()
    port = server.port
    link, got = link_for(port, pki, tmp_path)
    await link.start()
    try:
        assert await wait_until(lambda: link.state == "connected", 10), link.status()
        ev = codec.make_event("UPLINK-1", "a-f-G-U-C", 38.0, -77.0, stale_s=120)
        assert link.send(ev)
        assert await wait_until(lambda: any(e.uid == "UPLINK-1" for e in server.received), 5)
        if how == "server restarts":
            await server.stop()
            await asyncio.sleep(1.5)
            server = Server(server_ctx(pki), port=port)
            await server.start()
        else:
            for w in server.writers:
                w.transport.abort()
            server.writers.clear()
        assert await wait_until(lambda: link.state == "connected" and link.connects == 2, 15), link.status()
        ev2 = codec.make_event("UPLINK-2", "a-f-G-U-C", 38.0, -77.0, stale_s=120)
        assert link.send(ev2)
        assert await wait_until(lambda: any(e.uid == "UPLINK-2" for e in server.received), 5)
    finally:
        await link.stop()
        await server.stop()
