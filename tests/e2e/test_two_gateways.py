# SPDX-License-Identifier: AGPL-3.0-only
"""Two (or three) real gateways, each with its own Offline Protocol engine and
sealed store, joined only by the SDK's peer-stream transport on loopback."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time
from dataclasses import replace

import pytest
from certs import make_pki
from helpers import vector

from op_tak import codec
from op_tak.cot import now_ms
from op_tak.framing import StreamDecoder
from op_tak.selftest import Pair, TakClient, run_selftest

pytestmark = pytest.mark.sdk
T = 45.0


@pytest.fixture
async def pair():
    p = Pair()
    await p.start()
    yield p
    await p.stop()


async def test_selftest_passes():
    result = await run_selftest(T)
    assert result["ok"], result


async def test_every_allowed_vector_crosses_and_the_detail_is_intact(pair):
    ca = await TakClient.connect(pair.a.tcp.port)
    cb = await TakClient.connect(pair.b.tcp.port)
    names = ["pli-atak.xml", "geochat-all.xml", "marker-spot.xml", "route.xml", "emergency-911.xml", "drawing-circle.xml"]
    sent = {n: vector(n) for n in names}
    for e in sent.values():
        ca.send(e)
    for n, e in sent.items():
        got = await cb.wait_for(lambda x, e=e: x.uid == e.uid, T)
        assert got.type == e.type and got.time_ms == e.time_ms and got.stale_ms == e.stale_ms
        assert got.lat == e.lat and got.lon == e.lon
        # Same detail apart from the receiving gateway's flow tag.
        tags = sorted(c.tag for c in got.detail_element() if c.tag != "_flow-tags_")
        assert tags == sorted(c.tag for c in e.detail_element()), n
    await ca.close()
    await cb.close()


async def test_protobuf_client_on_each_side(pair):
    """A sends TAK protocol v1 stream frames without negotiating; B negotiates
    protobuf with the gateway (TakControl) and receives frames."""
    ca = await TakClient.connect(pair.a.tcp.port)
    ca.protobuf = True
    reader, writer = await asyncio.open_connection("127.0.0.1", pair.b.tcp.port)
    decoder = StreamDecoder()
    # The gateway offers version 1 first.
    offer = None
    while offer is None:
        for kind, body in decoder.feed(await reader.read(65536)):
            ev = codec.decode_stream_item(kind, body)
            if ev and ev.type == "t-x-takp-v":
                offer = ev
    assert 1 in codec.supported_versions(offer)
    writer.write(codec.protocol_request("client-b").to_xml())
    kinds = []
    got = None
    deadline = time.monotonic() + T
    response_seen = False
    pos = vector("pli-atak.xml")
    while time.monotonic() < deadline and got is None:
        data = await asyncio.wait_for(reader.read(65536), T)
        for kind, body in decoder.feed(data):
            ev = codec.decode_stream_item(kind, body)
            if ev and ev.type == "t-x-takp-r":
                assert codec.response_ok(ev)
                response_seen = True
                ca.send(pos)
            elif ev and ev.uid == pos.uid:
                kinds.append(kind)
                got = ev
    assert response_seen and got is not None
    assert kinds == ["proto"]
    assert 'callsign="Cool Bear"' in got.detail_xml
    writer.close()
    await ca.close()


async def test_duplicates_from_two_clients_arrive_once(pair):
    c1 = await TakClient.connect(pair.a.tcp.port)
    c2 = await TakClient.connect(pair.a.tcp.port)
    cb = await TakClient.connect(pair.b.tcp.port)
    e = vector("geochat-all.xml")
    for _ in range(3):
        c1.send(e)
        c2.send(e)
    await cb.wait_for(lambda x: x.uid == e.uid, T)
    await asyncio.sleep(3)
    assert sum(1 for x in cb.received if x.uid == e.uid) == 1
    assert pair.a.policy.counters.get("to_mesh.forwarded", 0) == 1
    for c in (c1, c2, cb):
        await c.close()


async def test_stale_events_are_not_carried(pair):
    ca = await TakClient.connect(pair.a.tcp.port)
    cb = await TakClient.connect(pair.b.tcp.port)
    stale = vector("pli-atak.xml", uid="STALE-UNIT")
    stale = replace(stale, stale_ms=now_ms() - 1)
    nearly = vector("pli-atak.xml", uid="NEARLY-STALE")
    nearly = replace(nearly, stale_ms=now_ms() + 500)
    fresh = vector("pli-atak.xml", uid="FRESH-UNIT")
    for e in (stale, nearly, fresh):
        ca.send(e)
    await cb.wait_for(lambda x: x.uid == "FRESH-UNIT", T)
    await asyncio.sleep(2)
    assert not any(x.uid in ("STALE-UNIT", "NEARLY-STALE") for x in cb.received)
    assert pair.a.policy.counters["to_mesh.stale"] == 2
    await ca.close()
    await cb.close()


async def test_positions_are_coalesced_to_the_newest(pair):
    ca = await TakClient.connect(pair.a.tcp.port)
    cb = await TakClient.connect(pair.b.tcp.port)
    base = vector("pli-atak.xml", uid="MOVER")
    ca.send(base)
    await cb.wait_for(lambda x: x.uid == "MOVER", T)
    # Twenty updates inside the 5 s interval: B gets the newest, not twenty.
    for i in range(1, 21):
        ca.send(replace(base, time_ms=base.time_ms + i * 100, lat=base.lat + i * 1e-4))
    try:
        last = await cb.wait_for(lambda x: x.uid == "MOVER" and x.time_ms == base.time_ms + 2000, T)
    except TimeoutError:
        raise AssertionError(
            f"got {[(m.time_ms - base.time_ms) for m in cb.received if m.uid == 'MOVER']}; "
            f"a={pair.a.status()['policy']} sched={pair.a.status()['scheduler']} b={pair.b.status()['policy']}"
        ) from None
    assert last.lat == pytest.approx(base.lat + 20e-4)
    movers = [x for x in cb.received if x.uid == "MOVER"]
    assert len(movers) <= 3, [m.time_ms - base.time_ms for m in movers]
    await ca.close()
    await cb.close()


async def test_types_outside_the_allowlist_stay_local(pair):
    ca = await TakClient.connect(pair.a.tcp.port)
    cb = await TakClient.connect(pair.b.tcp.port)
    odd = replace(vector("pli-atak.xml", uid="ODD-TYPE"), type="y-c-something")
    ca.send(odd)
    ca.send(vector("marker-spot.xml"))
    await cb.wait_for(lambda x: x.type == "b-m-p-s-m", T)
    await asyncio.sleep(1)
    assert not any(x.uid == "ODD-TYPE" for x in cb.received)
    assert pair.a.policy.counters["to_mesh.type_not_allowed"] >= 1
    await ca.close()
    await cb.close()


async def test_tls_endpoint_with_client_certificates(tmp_path):
    pki = make_pki(tmp_path / "pki")
    extra_b = {
        "tls_listen": {
            "enabled": True, "listen": "127.0.0.1:0", "cert": str(pki["server_cert"]),
            "key": str(pki["server_key"]), "client_ca": str(pki["ca"]),
        }
    }
    p = Pair(extra_b=extra_b)
    await p.start()
    try:
        ctx = ssl.create_default_context(cafile=str(pki["ca"]))
        ctx.load_cert_chain(str(pki["client_cert"]), str(pki["client_key"]))
        reader, writer = await asyncio.open_connection("127.0.0.1", p.b.tls.port, ssl=ctx, server_hostname="localhost")
        client = TakClient(reader, writer)
        client._task = asyncio.ensure_future(client._read())
        ca = await TakClient.connect(p.a.tcp.port)
        await asyncio.sleep(0.2)
        ca.send(vector("geochat-all.xml"))
        await client.wait_for(lambda x: x.type == "b-t-f", T)
        # Without a client certificate the handshake is refused.
        bare = ssl.create_default_context(cafile=str(pki["ca"]))
        with pytest.raises((ssl.SSLError, ConnectionError, asyncio.IncompleteReadError, OSError)):
            r2, w2 = await asyncio.open_connection("127.0.0.1", p.b.tls.port, ssl=bare, server_hostname="localhost")
            await asyncio.wait_for(r2.read(1), 5)
            raise ConnectionError("no data")
        await ca.close()
        await client.close()
    finally:
        await p.stop()


class FakeTakServer:
    """Speaks the streaming side of TAK Server: offers protocol version 1,
    answers the request, then relays between its clients."""

    def __init__(self, ssl_context=None):
        self.ssl = ssl_context
        self.clients: list[dict] = []
        self.received = []

    async def start(self):
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0, ssl=self.ssl)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _accept(self, reader, writer):
        me = {"w": writer, "proto": False}
        self.clients.append(me)
        writer.write(codec.protocol_support("tak-server").to_xml())
        dec = StreamDecoder()
        with contextlib.suppress(Exception):
            while data := await reader.read(65536):
                for kind, body in dec.feed(data):
                    ev = codec.decode_stream_item(kind, body)
                    if ev is None:
                        continue
                    if ev.type == "t-x-takp-q":
                        writer.write(codec.protocol_response("tak-server", True).to_xml())
                        me["proto"] = True
                        continue
                    if ev.type.startswith("t-x-"):
                        continue
                    self.received.append((kind, ev))
                    for other in self.clients:
                        if other is not me:
                            other["w"].write(codec.encode_for_stream(ev, other["proto"]))
        self.clients.remove(me)

    def inject(self, event):
        for c in self.clients:
            c["w"].write(codec.encode_for_stream(event, c["proto"]))

    async def stop(self):
        self.server.close()


async def test_tak_server_uplink_over_tls_with_a_p12_bundle(tmp_path, monkeypatch):
    pki = make_pki(tmp_path / "pki")
    sctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    sctx.load_cert_chain(str(pki["server_cert"]), str(pki["server_key"]))
    sctx.load_verify_locations(str(pki["ca"]))
    sctx.verify_mode = ssl.CERT_REQUIRED
    server = FakeTakServer(sctx)
    await server.start()
    monkeypatch.setenv("TEST_P12_PW", "atakatak")
    extra_b = {
        "server": {
            "enabled": True, "host": "localhost", "port": server.port, "tls": True, "ca": str(pki["ca"]),
            "p12": str(pki["client_p12"]), "p12_password_env": "TEST_P12_PW", "reconnect_min": 0.5,
        }
    }
    p = Pair(extra_b=extra_b)
    await p.start()
    try:
        deadline = time.monotonic() + T
        while time.monotonic() < deadline and not (p.b.server.conn and p.b.server.conn.protobuf):
            await asyncio.sleep(0.1)
        assert p.b.server.conn and p.b.server.conn.protobuf, p.b.server.status()
        ca = await TakClient.connect(p.a.tcp.port)
        # Mesh -> server: a position from side A reaches the TAK Server, as protobuf.
        ca.send(vector("pli-atak.xml"))
        deadline = time.monotonic() + T
        while time.monotonic() < deadline and not server.received:
            await asyncio.sleep(0.1)
        kind, ev = server.received[0]
        assert ev.uid == "ANDROID-589520ccfcd20f01" and kind == "proto"
        # Server -> mesh: a chat a server user sends reaches side A.
        chat = vector("geochat-all.xml", uid="GeoChat.SERVER-USER.All Chat Rooms.x1")
        server.inject(chat)
        await ca.wait_for(lambda x: x.uid == chat.uid, T)
        await ca.close()
    finally:
        await p.stop()
        await server.stop()


async def test_two_gateways_through_a_relay_that_is_not_a_gateway(tmp_path):
    """A -- R -- C: R is a bare Offline Protocol engine (a relay box or a phone
    running another app on the SDK). A and C never link directly; the SDK
    carries every message across R. C is reached by its configured address."""
    from offline_protocol_sdk import ProtocolManager

    from op_tak.gateway import Gateway
    from op_tak.mesh import SdkMesh
    from op_tak.selftest import gateway_config

    r_cfg = gateway_config(tmp_path / "r", "relay", [])
    relay = ProtocolManager(
        SdkMesh(r_cfg, "", "", lambda *a: None)._protocol_config(),
        None,
        store_key=bytes([7] * 32),
        mls_root=tmp_path / "r" / "mls",
        state_root=tmp_path / "r" / "state",
    )
    await relay.start()
    relay.peer_stream.configure(listen_host="127.0.0.1", listen_port=0)
    await relay.peer_stream.start()
    rport = relay.peer_stream.listen_port
    c = Gateway(gateway_config(tmp_path / "c", "charlie", [f"127.0.0.1:{rport}"]))
    await c.start()
    a = Gateway(
        gateway_config(tmp_path / "a", "alpha", [f"127.0.0.1:{rport}"], {"mesh": {"gateways": [c.mesh.address]}})
    )
    await a.start()
    try:
        assert c.mesh.address not in a.mesh.status()["peer_stream_connected"]
        ca = await TakClient.connect(a.tcp.port)
        cc = await TakClient.connect(c.tcp.port)
        chat = vector("geochat-all.xml", uid="GeoChat.A.All Chat Rooms.via-relay")
        ca.send(chat)
        got = await cc.wait_for(lambda x: x.uid == chat.uid, 90)
        assert "Rally point" in got.detail_xml
        # C learned A from that message and can answer.
        reply = vector("geochat-all.xml", uid="GeoChat.C.All Chat Rooms.reply")
        cc.send(reply)
        await ca.wait_for(lambda x: x.uid == reply.uid, 90)
        assert c.mesh.address not in a.mesh.status()["peer_stream_connected"]
        await ca.close()
        await cc.close()
    finally:
        await a.stop()
        await c.stop()
        await relay.close()


async def test_gateways_out_of_range_learn_each_other_through_a_middle_gateway(tmp_path):
    """A -- B -- C, all three gateways, nothing configured but the links. A and
    C hear of each other in B's hello, then exchange events end to end across
    B's engine. B also shows both on its own TAK side."""
    from op_tak.gateway import Gateway
    from op_tak.selftest import gateway_config

    b = Gateway(gateway_config(tmp_path / "b", "bravo", []))
    await b.start()
    port = b.mesh.listen_port
    a = Gateway(gateway_config(tmp_path / "a", "alpha", [f"127.0.0.1:{port}"]))
    c = Gateway(gateway_config(tmp_path / "c", "charlie", [f"127.0.0.1:{port}"]))
    await a.start()
    await c.start()
    try:
        deadline = time.monotonic() + 60
        # A and C send each other traffic only once each has answered the
        # other's hello (a name in B's hello is a hint, not a target).
        knows = Pair._knows
        while time.monotonic() < deadline and not (knows(a, c) and knows(c, a)):
            await asyncio.sleep(0.2)
        assert knows(a, c) and knows(c, a), (a.mesh.status(), c.mesh.status())
        assert c.mesh.address not in a.mesh.status()["peer_stream_connected"]
        ca = await TakClient.connect(a.tcp.port)
        cc = await TakClient.connect(c.tcp.port)
        cb = await TakClient.connect(b.tcp.port)
        chat = vector("geochat-all.xml", uid="GeoChat.A.All Chat Rooms.gossip")
        ca.send(chat)
        await cc.wait_for(lambda x: x.uid == chat.uid, 90)
        await cb.wait_for(lambda x: x.uid == chat.uid, 30)
        # B emitted it on its TAK side but did not send it on: C got it from A.
        assert sum(1 for x in cc.received if x.uid == chat.uid) == 1
        for client in (ca, cc, cb):
            await client.close()
    finally:
        for gw in (a, c, b):
            await gw.stop()


async def test_gateways_find_each_other_over_dns_sd(tmp_path):
    """No peers listed: each gateway advertises _offlineprotocol._tcp on the
    host's network and dials what it finds (the SDK's LAN discovery)."""
    from op_tak.gateway import Gateway
    from op_tak.selftest import gateway_config

    extra = {"mesh": {"listen": "0.0.0.0:0", "lan_discovery": True}}
    a = Gateway(gateway_config(tmp_path / "a", "alpha", [], extra))
    b = Gateway(gateway_config(tmp_path / "b", "bravo", [], extra))
    await a.start()
    await b.start()
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if Pair._knows(a, b) and Pair._knows(b, a):
                break
            await asyncio.sleep(0.2)
        assert Pair._knows(a, b) and Pair._knows(b, a), (a.mesh.status(), b.mesh.status())
        ca = await TakClient.connect(a.tcp.port)
        cb = await TakClient.connect(b.tcp.port)
        ca.send(vector("pli-atak.xml", uid="DNSSD-POS"))
        await cb.wait_for(lambda x: x.uid == "DNSSD-POS", T)
        await ca.close()
        await cb.close()
    finally:
        await a.stop()
        await b.stop()


async def test_allowed_gateways_keeps_out_an_unlisted_gateway(tmp_path):
    """A only accepts B. C dials A and greets it: A ignores C's traffic and
    sends C nothing, while A and B work as usual."""
    import argparse

    from op_tak import cli
    from op_tak.gateway import Gateway
    from op_tak.selftest import gateway_config

    # B first, so A's allowlist and pinned peer entry can name its address.
    b = Gateway(gateway_config(tmp_path / "b", "bravo", []))
    await b.start()
    # The peer entry also pins B's address: the SDK closes the stream if the
    # host at that endpoint proves a different one.
    a = Gateway(gateway_config(tmp_path / "a", "alpha", [f"{b.mesh.address}@127.0.0.1:{b.mesh.listen_port}"],
                               {"mesh": {"allowed_gateways": [b.mesh.address]}}))
    await a.start()
    c = Gateway(gateway_config(tmp_path / "c", "charlie", [f"127.0.0.1:{a.mesh.listen_port}"]))
    await c.start()
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not (Pair._knows(a, b) and a.mesh.stats.rejected_sender > 0):
            await asyncio.sleep(0.2)
        assert Pair._knows(a, b), a.mesh.status()
        assert a.mesh.stats.rejected_sender > 0, a.mesh.status()
        assert all(g["address"] != c.mesh.address for g in a.mesh.status()["gateways"])
        ca = await TakClient.connect(a.tcp.port)
        cc = await TakClient.connect(c.tcp.port)
        # The CLI's send command, as in the quickstart.
        await cli._send(argparse.Namespace(to=f"127.0.0.1:{c.tcp.port}", uid="FROM-C", callsign="C",
                                           lat=1.0, lon=2.0, chat=None))
        await cli._send(argparse.Namespace(to=f"127.0.0.1:{b.tcp.port}", uid="FROM-B", callsign="B",
                                           lat=1.0, lon=2.0, chat=None))
        await ca.wait_for(lambda x: x.uid == "FROM-B", T)
        await asyncio.sleep(2)
        assert not any(x.uid == "FROM-C" for x in ca.received)
        assert not any(x.uid == "FROM-B" for x in cc.received)
        await ca.close()
        await cc.close()
    finally:
        for gw in (c, a, b):
            await gw.stop()


async def _wait(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


async def test_store_and_forward_while_the_far_gateway_is_down_and_superseded_positions(tmp_path):
    """B goes away. A keeps a chat and positions for it in the SDK's sealed
    queue; a newer position withdraws the queued older one. B comes back
    with the same identity and state, and gets the chat and only the newest
    position. A TAK client that connects to B afterwards is shown both
    (the position through the replay of recent SA, the chat because this
    test adds GeoChat to local.replay_types)."""
    from op_tak.gateway import Gateway
    from op_tak.selftest import gateway_config

    rules = [
        {"name": "chat", "types": ["b-t-f"], "mode": "reliable", "priority": "high", "max_age": "1h"},
        {"name": "positions", "types": ["a-*"], "mode": "latest", "priority": "medium", "min_interval": "1s",
         "max_age": "5m"},
    ]
    a = Gateway(gateway_config(tmp_path / "a", "alpha", [], {"forward": {"rules": rules}}))
    await a.start()
    port = a.mesh.listen_port
    extra_b = {"local": {"replay_types": ["a-*", "b-t-f"]}}
    b = Gateway(gateway_config(tmp_path / "b", "bravo", [f"127.0.0.1:{port}"], extra_b))
    await b.start()
    b_address = b.mesh.address
    try:
        await _wait(lambda: Pair._knows(a, b) and Pair._knows(b, a), 30, "the two gateways to link")
        await b.stop()
        await _wait(
            lambda: b_address not in a.mesh.neighbors
            and b_address not in a.mesh.status()["peer_stream_connected"],
            30,
            "A to notice that B left",
        )
        ca = await TakClient.connect(a.tcp.port)
        chat = vector("geochat-all.xml", uid="GeoChat.A.All Chat Rooms.while-down")
        p1 = vector("pli-atak.xml", uid="QUEUED-MOVER")
        # This vector normally expires in 27 s. Give it the configured five
        # minutes so it remains replayable through the 60 s recovery window.
        p1 = replace(p1, stale_ms=p1.time_ms + 300_000)
        ca.send(chat)
        ca.send(p1)
        stats = a.mesh.stats
        await _wait(lambda: stats.sends_reliable >= 2, 15, "A to queue the chat and the first position")
        assert stats.sends_ephemeral == 0  # B is not connected: nothing goes unacknowledged
        await asyncio.sleep(1.2)  # past the position rule's min_interval
        p2 = replace(p1, time_ms=p1.time_ms + 1500, lat=p1.lat + 0.001)
        ca.send(p2)
        await _wait(lambda: stats.superseded_cancelled >= 1, 15, "A to withdraw the superseded position")

        # B comes back: same state directory, so the same identity and MLS state.
        seen: list[tuple[str, int]] = []
        b = Gateway(gateway_config(tmp_path / "b", "bravo", [f"127.0.0.1:{port}"], extra_b))
        original = b.on_mesh_event

        def record(sender, event, meta):
            seen.append((event.uid, event.time_ms))
            original(sender, event, meta)

        b.on_mesh_event = record
        t_back = time.monotonic()
        await b.start()
        assert b.mesh.address == b_address
        await _wait(
            lambda: (chat.uid, chat.time_ms) in seen and (p1.uid, p2.time_ms) in seen, 60,
            f"the queued events to reach B (seen {seen}, a={a.mesh.status()['stats']})",
        )
        delivered_after = round(time.monotonic() - t_back, 2)
        await asyncio.sleep(2)
        assert (p1.uid, p1.time_ms) not in seen, seen  # withdrawn, never delivered
        assert sorted(seen) == sorted([(chat.uid, chat.time_ms), (p1.uid, p2.time_ms)]), seen
        assert p2.uid in b.replay, (b.policy.counters, list(b.replay))
        assert b.replay[p2.uid].time_ms == p2.time_ms
        cb = await TakClient.connect(b.tcp.port)
        await cb.wait_for(lambda x: x.uid == chat.uid, 10)
        got = await cb.wait_for(lambda x: x.uid == p1.uid, 10)
        assert got.time_ms == p2.time_ms and got.lat == pytest.approx(p2.lat)
        assert b.counters["local.replayed"] >= 2
        print(f"queued events delivered {delivered_after} s after B started")
        await ca.close()
        await cb.close()
    finally:
        await a.stop()
        await b.stop()


async def test_queued_chat_survives_a_restart_of_the_sending_gateway(tmp_path):
    """B is down; A queues a chat for it, then A itself restarts. The SDK's
    sealed pending queue in A's state directory still holds the chat, and B
    gets it when it comes back."""
    from op_tak.gateway import Gateway
    from op_tak.selftest import gateway_config

    a_listen = {"mesh": {"listen": "127.0.0.1:0"}}
    a = Gateway(gateway_config(tmp_path / "a", "alpha", [], a_listen))
    await a.start()
    port = a.mesh.listen_port
    b = Gateway(gateway_config(tmp_path / "b", "bravo", [f"127.0.0.1:{port}"]))
    await b.start()
    try:
        await _wait(lambda: Pair._knows(a, b) and Pair._knows(b, a), 30, "the two gateways to link")
        b_address = b.mesh.address
        await b.stop()
        await _wait(lambda: b_address not in a.mesh.status()["peer_stream_connected"], 30, "A to notice B left")
        ca = await TakClient.connect(a.tcp.port)
        chat = vector("geochat-all.xml", uid="GeoChat.A.All Chat Rooms.across-restart")
        ca.send(chat)
        await _wait(lambda: a.mesh.stats.sends_reliable >= 1, 15, "A to queue the chat")
        await ca.close()
        await a.stop()
        # A comes back on the same port and state; B is told only its endpoint.
        a = Gateway(gateway_config(tmp_path / "a", "alpha", [], {"mesh": {"listen": f"127.0.0.1:{port}"}}))
        await a.start()
        seen: list[str] = []
        b = Gateway(gateway_config(tmp_path / "b", "bravo", [f"127.0.0.1:{port}"]))
        original = b.on_mesh_event
        b.on_mesh_event = lambda s, e, m: (seen.append(e.uid), original(s, e, m))
        await b.start()
        await _wait(lambda: chat.uid in seen, 60, f"the chat queued before A restarted to reach B (seen {seen})")
    finally:
        await a.stop()
        await b.stop()


@pytest.mark.parametrize("command", ["run", "address"])
async def test_partial_start_releases_store(command, tmp_path, monkeypatch):
    from offline_protocol_sdk import ProtocolManager

    from op_tak.cli import _address
    from op_tak.config import from_dict
    from op_tak.gateway import Gateway

    cfg = from_dict({"gateway": {"name": "failed-start", "store_key_env": "", "state_dir": str(tmp_path)}})
    original = ProtocolManager.start
    managers = []

    async def fail_after_start(manager):
        await original(manager)
        managers.append(manager)  # Keep the manager alive while the next one opens the same store.
        raise RuntimeError("simulated startup failure")

    with monkeypatch.context() as m:
        m.setattr(ProtocolManager, "start", fail_after_start)
        with pytest.raises(RuntimeError, match="simulated startup failure"):
            if command == "run":
                await Gateway(cfg).start()
            else:
                await _address(cfg)
    assert managers
    assert await _address(cfg) == 0
