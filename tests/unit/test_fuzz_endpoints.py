# SPDX-License-Identifier: AGPL-3.0-only
"""Hostile input on every network-facing endpoint of a running gateway: the
TCP and TLS streaming endpoints, the multicast receiver, the mesh receiver
and the status endpoint.

Each test throws thousands of mutated messages at the endpoint, then checks
that the gateway still does its job (a good event still crosses), that no
handler raised (``rx_errors``, ``tx_errors``, ``send_failed`` stay 0 and
nothing was logged with a traceback), and that dropped connections are
released.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl

import pytest
from certs import make_pki
from fakes import FakeBus, FakeMesh
from fuzzing import cases, chunks, envelopes, mutate, proto_messages, rng, vector_bytes
from helpers import vector

from op_tak import takproto
from op_tak.config import from_dict
from op_tak.envelope import Hello
from op_tak.gateway import Gateway
from op_tak.mesh import SdkMesh
from op_tak.selftest import TakClient
from op_tak.status import StatusServer
from op_tak.tak_io import Multicast

pytestmark = pytest.mark.filterwarnings("ignore::ResourceWarning")


def cfg(name, **sections):
    data = {
        "gateway": {"name": name, "status_listen": "", "store_key_env": ""},
        "multicast": {"enabled": False},
        "tcp": {"listen": "127.0.0.1:0"},
        "mesh": {"max_events_per_second": 0},
    }
    for k, v in sections.items():
        data.setdefault(k, {}).update(v)
    return from_dict(data)


@pytest.fixture
async def pair():
    bus = FakeBus()
    a = Gateway(cfg("a"), FakeMesh(bus, "off1aaaaaaaaaaaaaaaa"))
    b = Gateway(cfg("b"), FakeMesh(bus, "off1bbbbbbbbbbbbbbbb"))
    a.mesh.on_event = a.on_mesh_event
    b.mesh.on_event = b.on_mesh_event
    await a.start()
    await b.start()
    yield a, b
    await a.stop()
    await b.stop()


@pytest.fixture
def tracebacks(caplog):
    """Every log record that carries an exception: each is a handler bug."""
    caplog.set_level(logging.DEBUG, logger="op_tak")
    yield lambda: [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]


def no_internal_errors(*gateways: Gateway) -> None:
    for g in gateways:
        for listener in (g.tcp, g.tls):
            if listener is None:
                continue
            for conn in listener.clients:
                assert conn.counters["rx_errors"] == 0 and conn.counters["tx_errors"] == 0, conn.counters
        assert g.scheduler.counters.get("send_failed", 0) == 0
        if g.multicast is not None:
            assert g.multicast.counters["rx_errors"] == 0


async def still_crosses(a: Gateway, b: Gateway, uid: str) -> None:
    sender = await TakClient.connect(a.tcp.port)
    receiver = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    sender.send(vector("marker-spot.xml", uid=uid))
    await receiver.wait_for(lambda e: e.uid == uid, 5)
    await sender.close()
    await receiver.close()


async def test_tcp_endpoint_survives_thousands_of_mutated_streams(pair, tracebacks):
    a, b = pair
    r = rng("tcp-endpoint")
    seeds = vector_bytes() + [takproto.frame_stream(m) for m in proto_messages()]
    connections = cases(300)
    for n in range(connections):
        reader, writer = await asyncio.open_connection("127.0.0.1", a.tcp.port)
        stream = b"".join(
            mutate(r.choice(seeds), r) if r.random() < 0.7 else r.choice(seeds) for _ in range(r.randint(1, 20))
        )
        try:
            for piece in chunks(stream, r):
                writer.write(piece)
            await writer.drain()
            if r.random() < 0.3:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(reader.read(1 << 20), 0.01)
        except ConnectionError:
            pass  # the gateway may close a stream it cannot cut into messages
        writer.close()
        if n % 25 == 0:
            await still_crosses(a, b, f"GOOD-{n}")
    await still_crosses(a, b, "GOOD-END")
    for _ in range(100):
        if not a.tcp.clients:
            break
        await asyncio.sleep(0.05)
    assert not a.tcp.clients, "closed connections must be released"
    no_internal_errors(a, b)
    assert tracebacks() == []


async def test_tls_endpoint_survives_garbage_and_broken_handshakes(tmp_path, tracebacks):
    pki = make_pki(tmp_path)
    bus = FakeBus()
    tls = {"enabled": True, "listen": "127.0.0.1:0", "cert": str(pki["server_cert"]),
           "key": str(pki["server_key"]), "client_ca": str(pki["ca"])}
    a = Gateway(cfg("a", tls_listen=tls), FakeMesh(bus, "off1aaaaaaaaaaaaaaaa"))
    b = Gateway(cfg("b"), FakeMesh(bus, "off1bbbbbbbbbbbbbbbb"))
    for g in (a, b):
        g.mesh.on_event = g.on_mesh_event
        await g.start()
    r = rng("tls-endpoint")
    good = ssl.create_default_context(cafile=str(pki['ca']))
    good.load_cert_chain(pki['client_cert'], pki['client_key'])
    good.check_hostname = False
    hello_bytes = b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + bytes(32) + b"\x00\x00\x02\x13\x01\x01\x00"
    try:
        for _n in range(cases(60)):
            reader, writer = await asyncio.open_connection("127.0.0.1", a.tls.port)
            junk = mutate(r.choice([hello_bytes, *vector_bytes()]), r)
            try:
                writer.write(junk)
                await writer.drain()
                await asyncio.wait_for(reader.read(4096), 0.2)
            except (TimeoutError, ConnectionError):
                pass
            writer.close()
        # A client with no certificate is refused; one with a certificate works.
        anonymous = ssl.create_default_context(cafile=str(pki['ca']))
        anonymous.check_hostname = False
        try:
            rd, wr = await asyncio.open_connection("127.0.0.1", a.tls.port, ssl=anonymous)
            assert await asyncio.wait_for(rd.read(100), 5) == b""
        except (ssl.SSLError, ConnectionError):
            pass
        rd, wr = await asyncio.open_connection("127.0.0.1", a.tls.port, ssl=good, server_hostname="localhost")
        receiver = await TakClient.connect(b.tcp.port)
        await asyncio.sleep(0.05)
        wr.write(vector("marker-spot.xml", uid="TLS-GOOD").to_xml())
        await wr.drain()
        await receiver.wait_for(lambda e: e.uid == "TLS-GOOD", 5)
        wr.close()
        await receiver.close()
        no_internal_errors(a, b)
        assert tracebacks() == []
    finally:
        await a.stop()
        await b.stop()


async def test_multicast_receiver_survives_mutated_datagrams(pair, tracebacks):
    a, b = pair
    mc = Multicast(a.cfg.multicast, a.on_local_event)  # the receive path, no sockets needed
    a.multicast = None  # keep the gateway's own writes off it
    r = rng("multicast")
    seeds = vector_bytes() + [takproto.frame_mesh(m) for m in proto_messages()]
    for n in range(cases(5000)):
        mc._datagram(mutate(r.choice(seeds), r), ("192.0.2.7", 40000 + n % 100), "sa")
    assert mc.counters["rx_errors"] == 0
    assert mc.counters["rx"] + mc.counters["rx_bad"] > 0
    mc._datagram(vector("marker-spot.xml", uid="MCAST-GOOD").to_xml(), ("192.0.2.7", 40000), "sa")
    receiver = await TakClient.connect(b.tcp.port)
    await receiver.wait_for(lambda e: e.uid == "MCAST-GOOD", 5)
    await receiver.close()
    no_internal_errors(a, b)
    assert tracebacks() == []


async def test_mesh_receiver_survives_mutated_envelopes_and_odd_sdk_events(pair, tracebacks):
    a, b = pair
    got = []
    m = SdkMesh(b.cfg, "op-tak-b", "B", lambda s, e, meta: (got.append(e), b.on_mesh_event(s, e, meta)))
    m.address = "off1qself"
    r = rng("mesh")
    seeds = envelopes() + [Hello("gw", "X", "1", known=["off1" + "q" * 38]).encode().encode()]
    senders = ["off1" + c * 38 for c in "abcdefgh"]
    for _ in range(cases(4000)):
        content = mutate(r.choice(seeds), r).decode("latin-1")
        m._handle({"type": "message_received", "sender": r.choice(senders), "content": content,
                   "encrypted": r.choice([True, False, None])})
    for odd in (
        {}, {"type": None}, {"type": "message_received"}, {"type": "message_received", "sender": 5, "content": b"x"},
        {"type": "message_received", "sender": None, "content": "OPTAK1 AA=="},
        {"type": "neighbor_discovered", "peer_id": ["x"]}, {"type": "neighbor_discovered", "peer_id": ""},
        {"type": "neighbor_lost", "peer_id": {"a": 1}}, {"type": "message_delivered", "message_id": 7},
        {"type": "message_failed", "message_id": None}, {"type": "something_new", "x": object()},
    ):
        m._handle(odd)
    assert len(m.peers) <= m.cfg.mesh.max_gateways
    no_internal_errors(a, b)
    assert tracebacks() == []


async def test_status_endpoint_survives_mutated_requests(tracebacks):
    server = StatusServer("127.0.0.1:0", lambda: {"ok": True})
    await server.start()
    r = rng("status")
    seeds = [b"GET /status HTTP/1.1\r\nHost: x\r\n\r\n", b"GET /health HTTP/1.0\r\n\r\n", b"POST / HTTP/1.1\r\n\r\n"]
    try:
        for _ in range(cases(300)):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                writer.write(mutate(r.choice(seeds), r))
                writer.write_eof()
                await asyncio.wait_for(reader.read(), 5)
            except (TimeoutError, ConnectionError):
                pass
            writer.close()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b"GET /health HTTP/1.1\r\n\r\n")
        assert b"200 OK" in await asyncio.wait_for(reader.read(), 5)
        writer.close()
        assert tracebacks() == []
    finally:
        await server.stop()
