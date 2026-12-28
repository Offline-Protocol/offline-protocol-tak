# SPDX-License-Identifier: AGPL-3.0-only
import asyncio
from dataclasses import replace

import pytest
from fakes import FakeBus, FakeMesh
from helpers import vector

from op_tak.config import from_dict
from op_tak.gateway import Gateway, Scheduler
from op_tak.policy import Policy
from op_tak.selftest import TakClient


def cfg(name, **sections):
    data = {
        "gateway": {"name": name, "status_listen": "", "store_key_env": ""},
        "multicast": {"enabled": False},
        "tcp": {"listen": "127.0.0.1:0"},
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
    yield a, b, bus
    await a.stop()
    await b.stop()


async def test_position_and_chat_cross(pair):
    a, b, bus = pair
    ca = await TakClient.connect(a.tcp.port)
    cb = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    ca.send(vector("pli-atak.xml"))
    ca.send(vector("geochat-all.xml"))
    pos = await cb.wait_for(lambda e: e.type == "a-f-G-U-C", 5)
    chat = await cb.wait_for(lambda e: e.type == "b-t-f", 5)
    assert "Rally point" in chat.detail_xml
    # Emitted events carry the receiving gateway's flow tag.
    assert pos.crossed_gateway()
    await ca.close()
    await cb.close()


async def test_duplicates_and_echoes_are_suppressed(pair):
    a, b, bus = pair
    ca = await TakClient.connect(a.tcp.port)
    cb = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    e = vector("geochat-all.xml")
    for _ in range(3):
        ca.send(e)
    await cb.wait_for(lambda x: x.uid == e.uid, 5)
    # Client B echoes it back (as a TAK server might): it must not return to A.
    cb.send(cb.received[-1])
    await asyncio.sleep(0.5)
    assert sum(1 for x in cb.received if x.uid == e.uid) == 1
    assert sum(1 for x in ca.received if x.uid == e.uid) == 0
    assert len([s for s in bus.sent if s[2].uid == e.uid]) == 1
    await ca.close()
    await cb.close()


async def test_not_allowed_and_stale_do_not_cross(pair):
    a, b, bus = pair
    ca = await TakClient.connect(a.tcp.port)
    await asyncio.sleep(0.05)
    ping = vector("ping.xml")
    stale = vector("pli-atak.xml", uid="STALE-1")
    stale = replace(stale, stale_ms=stale.time_ms - 1000)
    ca.send(ping)
    ca.send(stale)
    ca.send(vector("marker-spot.xml"))
    await asyncio.sleep(0.5)
    uids = {s[2].uid for s in bus.sent}
    assert "STALE-1" not in uids and ping.uid not in uids
    assert vector("marker-spot.xml").uid in uids
    assert a.policy.counters["to_mesh.stale"] == 1
    await ca.close()


async def test_local_hub_between_clients(pair):
    a, _, _ = pair
    c1 = await TakClient.connect(a.tcp.port)
    c2 = await TakClient.connect(a.tcp.port)
    await asyncio.sleep(0.05)
    c1.send(vector("pli-atak.xml"))
    got = await c2.wait_for(lambda e: e.type == "a-f-G-U-C", 5)
    assert not got.crossed_gateway()  # local, never crossed the mesh
    await asyncio.sleep(0.2)
    assert not any(e.type == "a-f-G-U-C" for e in c1.received)  # not echoed to the sender
    await c1.close()
    await c2.close()


async def test_protobuf_negotiation_on_the_local_endpoint(pair):
    from op_tak import codec

    a, b, _ = pair
    cb = await TakClient.connect(b.tcp.port)
    ca = await TakClient.connect(a.tcp.port)
    await asyncio.sleep(0.1)
    cb.send(codec.protocol_request("client-b", 1))
    await asyncio.sleep(0.2)
    cb.protobuf = True  # client switches after the response
    conn = next(iter(b.tcp.clients))
    assert conn.protobuf
    ca.send(vector("pli-atak.xml"))
    got = await cb.wait_for(lambda e: e.type == "a-f-G-U-C", 5)
    assert got.uid == "ANDROID-589520ccfcd20f01"
    await ca.close()
    await cb.close()


def test_scheduler_coalesces_and_orders():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    c = from_dict({"mesh": {"max_events_per_second": 0}})
    policy = Policy(c, clock=clock)
    sent = []
    s = Scheduler(c, policy, lambda e, r: sent.append(e), clock=clock)
    pos_rule = c.rule_for("a-f-G-U-C")
    chat_rule = c.rule_for("b-t-f")
    emerg_rule = c.rule_for("b-a-o-tbl")
    base = vector("pli-atak.xml")
    for i in range(5):
        s.submit(replace(base, time_ms=base.time_ms + i), pos_rule)
    assert len(s) == 1 and s.counters["coalesced"] == 4
    s.submit(vector("geochat-all.xml"), chat_rule)
    s.submit(vector("emergency-911.xml"), emerg_rule)
    order = []
    while True:
        item, _ = s.next_ready()
        if item is None:
            break
        order.append(item.rule.name)
        policy.mark_sent(item.rule, item.event.uid)
    assert order == ["emergency", "chat", "positions"]
    # The next position for that uid waits for min_interval.
    s.submit(replace(base, time_ms=base.time_ms + 10), pos_rule)
    item, wait = s.next_ready()
    assert item is None and wait == pytest.approx(pos_rule.min_interval)
    clock.t += pos_rule.min_interval
    item, _ = s.next_ready()
    assert item is not None and item.event.time_ms == base.time_ms + 10


def test_scheduler_queue_limit_drops_least_important():
    c = from_dict({"mesh": {"queue_limit": 3}})
    s = Scheduler(c, Policy(c), lambda e, r: None)
    drawing = c.rule_for("u-d-c-c")
    chat = c.rule_for("b-t-f")
    s.submit(vector("drawing-circle.xml"), drawing)
    for i in range(3):
        s.submit(vector("geochat-all.xml", uid=f"c{i}"), chat)
    assert len(s) == 3 and s.counters["queue_overflow"] == 1
    kinds = []
    while True:
        item, _ = s.next_ready()
        if item is None:
            break
        kinds.append(item.rule.name)
    assert kinds == ["chat", "chat", "chat"]


async def test_global_rate_limit_spaces_sends(pair):
    a, b, bus = pair
    a.scheduler._bucket.rate = 5
    a.scheduler._bucket.burst = 1
    a.scheduler._bucket._tokens = 1
    ca = await TakClient.connect(a.tcp.port)
    await asyncio.sleep(0.05)
    for i in range(5):
        ca.send(vector("geochat-all.xml", uid=f"rate-{i}"))
    await asyncio.sleep(0.3)
    early = len([s for s in bus.sent if s[2].uid.startswith("rate-")])
    await asyncio.sleep(1.2)
    late = len([s for s in bus.sent if s[2].uid.startswith("rate-")])
    assert early < 5 and late == 5
    await ca.close()


async def test_status_endpoint():
    bus = FakeBus()
    g = Gateway(cfg("s", gateway={"status_listen": "127.0.0.1:0"}), FakeMesh(bus, "off1cccccccccccccccc"))
    g.mesh.on_event = g.on_mesh_event
    await g.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", g.status_server.port)
    writer.write(b"GET /status HTTP/1.1\r\nHost: x\r\n\r\n")
    data = await reader.read()
    assert b"200 OK" in data and b'"uid"' in data
    writer.close()
    await g.stop()


def test_rule_rate_limit_shapes_instead_of_dropping():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    c = from_dict({"mesh": {"max_events_per_second": 0},
                   "forward": {"rules": [{"name": "c", "types": ["b-t-f"], "rate": 1, "burst": 2}]}})
    s = Scheduler(c, Policy(c, clock=clock), lambda e, r: None, clock=clock)
    rule = c.forward.rules[0]
    for i in range(4):
        s.submit(vector("geochat-all.xml", uid=f"m{i}"), rule)
    got = []
    for _ in range(4):
        item, wait = s.next_ready()
        got.append(item.event.uid if item else round(wait, 2))
    assert got == ["m0", "m1", 1.0, 1.0]
    clock.t += 1.0
    item, _ = s.next_ready()
    assert item.event.uid == "m2"  # nothing was dropped, order kept


def test_rule_rate_limit_on_positions_keeps_the_newest():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    c = from_dict({"mesh": {"max_events_per_second": 0}, "forward": {"rules": [
        {"name": "p", "types": ["a-*"], "mode": "latest", "rate": 1, "burst": 1}]}})
    s = Scheduler(c, Policy(c, clock=clock), lambda e, r: None, clock=clock)
    rule = c.forward.rules[0]
    s.submit(vector("pli-atak.xml", uid="u1"), rule)
    item, _ = s.next_ready()
    assert item.event.uid == "u1"
    base = vector("pli-atak.xml", uid="u2")
    for i in range(5):
        s.submit(replace(base, time_ms=base.time_ms + i), rule)
    assert s.next_ready()[0] is None
    clock.t += 1.0
    item, _ = s.next_ready()
    assert item.event.time_ms == base.time_ms + 4


async def test_addressed_chat_is_not_bridged_to_other_clients(pair):
    a, b, bus = pair
    c1 = await TakClient.connect(a.tcp.port)
    c2 = await TakClient.connect(a.tcp.port)
    cb = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    e = vector("geochat-all.xml", uid="GeoChat.X.Bob.dm1")
    dm = replace(e, detail_xml=e.detail_xml + '<marti><dest callsign="Bob"/></marti>')
    c1.send(dm)
    c1.send(vector("pli-atak.xml"))  # a marker that the paths work
    await c2.wait_for(lambda x: x.type == "a-f-G-U-C", 5)
    await cb.wait_for(lambda x: x.type == "a-f-G-U-C", 5)
    await asyncio.sleep(0.3)
    assert not any(x.uid == dm.uid for x in c2.received + cb.received)
    assert a.counters["local.addressed_not_bridged"] == 1
    for c in (c1, c2, cb):
        await c.close()


async def test_bad_coordinates_and_deep_nesting_are_refused_and_the_connection_stays(pair):
    a, b, bus = pair
    ca = await TakClient.connect(a.tcp.port)
    other = await TakClient.connect(a.tcp.port)
    cb = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    good = vector("pli-atak.xml")
    bad_point = good.to_xml().replace(b'lat="43.97957317"', b'lat="999"').replace(b'hae="26.767999197695"', b'hae="nan"')
    assert bad_point != good.to_xml()
    deep = replace(good, uid="DEEP").to_xml().replace(b"<detail>", b"<detail>" + b"<a>" * 5000 + b"</a>" * 5000)
    ca.writer.write(bad_point)
    ca.writer.write(deep)
    ca.send(good)
    await cb.wait_for(lambda e: e.uid == good.uid, 5)
    await other.wait_for(lambda e: e.uid == good.uid, 5)
    conn = next(c for c in a.tcp.clients if c.counters["rx_bad"])
    assert conn.counters["rx_bad"] == 2 and conn.counters["rx_errors"] == 0
    assert not conn.writer.is_closing()
    assert len([s for s in bus.sent if s[2].uid == good.uid]) == 1
    for c in (ca, other, cb):
        await c.close()


async def test_an_event_that_cannot_be_written_does_not_stop_the_others(pair):
    a, _, _ = pair
    c1 = await TakClient.connect(a.tcp.port)
    c2 = await TakClient.connect(a.tcp.port)
    await asyncio.sleep(0.05)
    unwritable = replace(vector("pli-atak.xml", uid="UNWRITABLE"), time_ms=10**20)
    a.tcp.broadcast(unwritable)
    a.tcp.broadcast(vector("marker-spot.xml"))
    for c in (c1, c2):
        await c.wait_for(lambda e: e.type == "b-m-p-s-m", 5)
    assert all(conn.counters["tx_errors"] == 1 for conn in a.tcp.clients)
    await c1.close()
    await c2.close()


async def test_a_client_that_connects_later_gets_recent_sa_but_not_chat(pair):
    a, b, _ = pair
    ca = await TakClient.connect(a.tcp.port)
    cb = await TakClient.connect(b.tcp.port)
    await asyncio.sleep(0.05)
    pos = vector("pli-atak.xml")
    ca.send(pos)
    ca.send(vector("geochat-all.xml"))
    ca.send(vector("marker-spot.xml"))
    await cb.wait_for(lambda e: e.type == "b-t-f", 5)
    await cb.wait_for(lambda e: e.type == "b-m-p-s-m", 5)
    late = await TakClient.connect(b.tcp.port)
    got = await late.wait_for(lambda e: e.uid == pos.uid, 5)
    assert got.crossed_gateway()
    await late.wait_for(lambda e: e.type == "b-m-p-s-m", 5)
    await asyncio.sleep(0.2)
    assert not any(e.type == "b-t-f" for e in late.received)
    assert b.counters["local.replayed"] == 2
    # A newer position replaces the older one; a stale one is not replayed.
    newer = replace(pos, time_ms=pos.time_ms + 1000, lat=pos.lat + 0.01)
    ca.send(newer)
    await cb.wait_for(lambda e: e.uid == pos.uid and e.time_ms == newer.time_ms, 10)
    b.replay[pos.uid] = replace(b.replay[pos.uid], stale_ms=pos.time_ms)  # as if it went stale
    late2 = await TakClient.connect(b.tcp.port)
    await late2.wait_for(lambda e: e.type == "b-m-p-s-m", 5)
    await asyncio.sleep(0.2)
    assert not any(e.uid == pos.uid for e in late2.received)
    for c in (ca, cb, late, late2):
        await c.close()


async def test_replay_can_be_turned_off():
    bus = FakeBus()
    a = Gateway(cfg("a"), FakeMesh(bus, "off1aaaaaaaaaaaaaaaa"))
    b = Gateway(cfg("b", local={"replay_to_new_clients": False}), FakeMesh(bus, "off1bbbbbbbbbbbbbbbb"))
    a.mesh.on_event = a.on_mesh_event
    b.mesh.on_event = b.on_mesh_event
    await a.start()
    await b.start()
    try:
        ca = await TakClient.connect(a.tcp.port)
        await asyncio.sleep(0.05)
        ca.send(vector("pli-atak.xml"))
        await asyncio.sleep(0.3)
        assert b.counters["mesh.events_emitted"] == 1
        late = await TakClient.connect(b.tcp.port)
        await asyncio.sleep(0.3)
        assert late.received == [] and not b.replay
        await ca.close()
        await late.close()
    finally:
        await a.stop()
        await b.stop()


async def test_the_receiver_applies_its_own_addressed_policy():
    bus = FakeBus()
    a = Gateway(cfg("a", forward={"addressed_events": "broadcast"}), FakeMesh(bus, "off1aaaaaaaaaaaaaaaa"))
    b = Gateway(cfg("b"), FakeMesh(bus, "off1bbbbbbbbbbbbbbbb"))
    a.mesh.on_event = a.on_mesh_event
    b.mesh.on_event = b.on_mesh_event
    await a.start()
    await b.start()
    try:
        ca = await TakClient.connect(a.tcp.port)
        cb = await TakClient.connect(b.tcp.port)
        await asyncio.sleep(0.05)
        e = vector("geochat-all.xml", uid="GeoChat.X.Bob.dm2")
        dm = replace(e, detail_xml=e.detail_xml + '<marti><dest callsign="Bob"/></marti>')
        ca.send(dm)
        ca.send(vector("pli-atak.xml"))
        await cb.wait_for(lambda x: x.type == "a-f-G-U-C", 5)
        await asyncio.sleep(0.2)
        assert any(s[2].uid == dm.uid for s in bus.sent)  # A sent it (broadcast)
        assert not any(x.uid == dm.uid for x in cb.received)  # B dropped it (drop)
        assert b.policy.counters["from_mesh.addressed"] == 1
        await ca.close()
        await cb.close()
    finally:
        await a.stop()
        await b.stop()


def test_multicast_echo_filter_needs_our_port_and_our_bytes():
    from op_tak.config import MulticastSection
    from op_tak.tak_io import Multicast

    m = Multicast(MulticastSection(), lambda *a: None)
    m._own_ports.add(40000)
    m._remember_own(b"our datagram")
    assert m._is_own_echo(b"our datagram", ("10.0.0.5", 40000))
    # Another host that happens to use the same source port is heard.
    assert not m._is_own_echo(b"their datagram", ("10.0.0.9", 40000))
    assert not m._is_own_echo(b"our datagram", ("10.0.0.9", 40001))


async def test_stop_serializes_final_save_after_inflight_snapshot(monkeypatch):
    import threading

    monkeypatch.setattr("op_tak.gateway.REPLAY_SAVE_S", 0.001)
    gateway = Gateway(cfg("g"), FakeMesh(FakeBus(), "off1g"))
    writing, release = threading.Event(), threading.Event()
    finished = threading.Event()
    writes = []

    class Store:
        def save(self, events):
            if len(events) == 1:
                writing.set()
                release.wait(timeout=3)
            writes.append(len(events))
            if len(events) == 1:
                finished.set()

    gateway._replay_store = Store()
    gateway._remember_for_replay(vector("pli-atak.xml", uid="one"))
    gateway._tasks.append(asyncio.create_task(gateway._replay_saver()))
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        gateway._remember_for_replay(vector("pli-atak.xml", uid="two"))
        asyncio.get_running_loop().call_later(0.05, release.set)
        await gateway.stop()
        assert await asyncio.to_thread(finished.wait, 2)
        assert writes == [1, 2]
    finally:
        release.set()


async def test_failed_start_releases_listener_mesh_and_scheduler(monkeypatch):
    from unittest.mock import AsyncMock

    from op_tak.status import StatusServer

    mesh = FakeMesh(FakeBus(), "off1aaaaaaaaaaaaaaaa")
    mesh.stop = AsyncMock()
    gateway = Gateway(cfg("partial", gateway={"status_listen": "127.0.0.1:0"}), mesh)

    async def fail_status(self):
        raise OSError("cannot start status")

    monkeypatch.setattr(StatusServer, "start", fail_status)
    try:
        with pytest.raises(OSError, match="cannot start status"):
            await gateway.start()
        assert gateway.tcp.port
        async with await asyncio.start_server(lambda *_: None, "127.0.0.1", gateway.tcp.port):
            pass
        assert not gateway._tasks
        mesh.stop.assert_awaited_once()
    finally:
        await gateway.stop()
