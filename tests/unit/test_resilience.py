# SPDX-License-Identifier: AGPL-3.0-only
"""Regression tests for faults found by the network simulation: clients
that stop reading, wall-clock steps, and a replay cache lost on restart."""

from __future__ import annotations

import asyncio
import os
import socket
import time
from dataclasses import replace
from unittest import mock

from fakes import FakeBus, FakeMesh
from helpers import vector

from op_tak import mesh as mesh_mod
from op_tak.config import from_dict
from op_tak.envelope import encode_event
from op_tak.gateway import Gateway
from op_tak.mesh import SdkMesh
from op_tak.selftest import TakClient

A = "off1qaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def cfg(name, **sections):
    data = {
        "gateway": {"name": name, "status_listen": "", "store_key_env": ""},
        "multicast": {"enabled": False},
        "tcp": {"listen": "127.0.0.1:0"},
    }
    for k, v in sections.items():
        data.setdefault(k, {}).update(v)
    return from_dict(data)


async def test_a_client_that_keeps_sending_but_never_reads_is_disconnected():
    """A client that sends (pings, say) but never reads used to park its
    connection in drain() forever: idle_timeout never fired and the slot,
    the socket and up to 1 MB of buffer were held for good."""
    g = Gateway(cfg("g", tcp={"idle_timeout": "1s"}), FakeMesh(FakeBus(), "off1gggggggggggggggg"))
    g.mesh.on_event = g.on_mesh_event
    await g.start()
    try:
        deaf = socket.socket()
        deaf.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        deaf.connect(("127.0.0.1", g.tcp.port))
        deaf.setblocking(False)
        await asyncio.sleep(0.2)
        big = vector("marker-spot.xml")
        ping = vector("ping.xml").to_xml()
        closed_at = None
        t0 = time.monotonic()
        while time.monotonic() - t0 < 15:
            for i in range(20):
                g.tcp.broadcast(replace(big, uid=f"M{i}", detail_xml=big.detail_xml + "<remarks>" + "x" * 8000 + "</remarks>"))
            try:
                deaf.send(ping)
            except (BrokenPipeError, ConnectionResetError):
                closed_at = time.monotonic() - t0
                break
            except BlockingIOError:
                pass
            await asyncio.sleep(0.2)
        assert closed_at is not None, "the gateway never closed a client that does not read"
        assert not g.tcp.clients
        deaf.close()
    finally:
        await g.stop()


async def test_a_silent_client_with_unread_data_is_closed_after_idle_timeout():
    """A client that neither reads nor sends is dropped at idle_timeout, and
    its socket really closes even though data is still queued for it."""
    g = Gateway(cfg("g", tcp={"idle_timeout": "1s"}), FakeMesh(FakeBus(), "off1gggggggggggggggg"))
    g.mesh.on_event = g.on_mesh_event
    await g.start()
    try:
        fds_before = len(os.listdir("/dev/fd"))
        silent = socket.socket()
        silent.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        silent.connect(("127.0.0.1", g.tcp.port))
        await asyncio.sleep(0.2)
        big = vector("marker-spot.xml")
        for i in range(40):
            g.tcp.broadcast(replace(big, uid=f"S{i}", detail_xml=big.detail_xml + "<remarks>" + "y" * 8000 + "</remarks>"))
        await asyncio.sleep(3)
        assert not g.tcp.clients
        # Only the test's own socket is left open: the gateway's end is gone,
        # though the peer never read what was queued for it.
        assert len(os.listdir("/dev/fd")) == fds_before + 1
        silent.close()
    finally:
        await g.stop()


def test_a_wall_clock_step_does_not_expire_or_resurrect_gateways():
    """Expiry used the wall clock: a box that boots with no clock battery and
    then gets GPS or NTP time jumps ahead by years, and every learned gateway
    was dropped at once (and a step back kept dead ones forever)."""
    m = SdkMesh(from_dict({"mesh": {"gateway_expiry": "20m"}}), "op-tak-self", "SELF", lambda *a: None)
    m.address = "off1qself"
    m._send_hello = lambda peer, reply=False: None
    m._handle({"type": "message_received", "sender": A, "content": encode_event(vector("pli-atak.xml")),
               "encrypted": True})
    assert A in m.peers
    real = time.time
    with mock.patch.object(mesh_mod.time, "time", lambda: real() + 5 * 365 * 86400):
        m._expire()
        m._keepalive()
    assert A in m.peers, "a forward wall-clock step expired a gateway heard a moment ago"
    with mock.patch.object(mesh_mod.time, "time", lambda: real() - 86400):
        m._expire(time.monotonic() + 1201)
    assert A not in m.peers, "a gateway silent past gateway_expiry must go, whatever the wall clock says"


class SealedFakeMesh(FakeMesh):
    """A fake mesh with a store key, as the real one has once started."""

    store_key = bytes(range(32))


async def test_the_replay_cache_survives_a_restart(tmp_path):
    state = tmp_path / "state"
    options = {"gateway": {"state_dir": str(state)}}
    g = Gateway(cfg("g", **options), SealedFakeMesh(FakeBus(), "off1gggggggggggggggg"))
    g.mesh.on_event = g.on_mesh_event
    await g.start()
    mark = vector("marker-spot.xml")
    g.on_mesh_event("off1qother", mark, {})
    await g.stop()
    assert list(g.replay) == [mark.uid]
    files = list(state.glob("replay*"))
    assert files, "nothing written for the replay cache"
    assert mark.uid.encode() not in files[0].read_bytes(), "the replay cache must be sealed on disk"

    again = Gateway(cfg("g", **options), SealedFakeMesh(FakeBus(), "off1gggggggggggggggg"))
    again.mesh.on_event = again.on_mesh_event
    await again.start()
    try:
        late = await TakClient.connect(again.tcp.port)
        got = await late.wait_for(lambda e: e.uid == mark.uid, 5)
        assert got.crossed_gateway()
        await late.close()
    finally:
        await again.stop()


async def test_a_replay_cache_sealed_with_another_key_is_ignored(tmp_path):
    state = tmp_path / "state"
    options = {"gateway": {"state_dir": str(state)}}
    g = Gateway(cfg("g", **options), SealedFakeMesh(FakeBus(), "off1gggggggggggggggg"))
    g.mesh.on_event = g.on_mesh_event
    await g.start()
    g.on_mesh_event("off1qother", vector("marker-spot.xml"), {})
    await g.stop()

    class OtherKey(FakeMesh):
        store_key = bytes(32)

    again = Gateway(cfg("g", **options), OtherKey(FakeBus(), "off1gggggggggggggggg"))
    again.mesh.on_event = again.on_mesh_event
    await again.start()
    assert len(again.replay) == 0
    await again.stop()


def test_a_flood_of_positions_never_pushes_out_chat_or_an_emergency():
    """With the queue full of positions, a waiting chat or 911 was the first
    thing dropped on overflow, whatever its priority: the netsim flood test
    lost a chat sent in the middle of a position flood."""
    from dataclasses import replace

    from op_tak.gateway import Scheduler
    from op_tak.policy import Policy

    c = from_dict({"mesh": {"queue_limit": 50}})
    s = Scheduler(c, Policy(c), lambda e, r: None)
    pos_rule, chat_rule, sos_rule = c.rule_for("a-f-G"), c.rule_for("b-t-f"), c.rule_for("b-a-o-tbl")
    drawing_rule = c.rule_for("u-d-c-c")
    base = vector("pli-atak.xml")
    s.submit(vector("drawing-circle.xml"), drawing_rule)
    for i in range(49):
        s.submit(replace(base, uid=f"P{i}"), pos_rule)
    s.submit(vector("geochat-all.xml"), chat_rule)
    s.submit(vector("emergency-911.xml"), sos_rule)
    for i in range(49, 500):
        s.submit(replace(base, uid=f"P{i}"), pos_rule)
    assert len(s) == 50
    waiting = [item.rule.name for _, _, item in s._heap] + [item.rule.name for item in s._latest.values()]
    assert "chat" in waiting and "emergency" in waiting
    assert "drawings" not in waiting, "the low-priority drawing goes before medium-priority positions"
    uids = {item.event.uid for item in s._latest.values()}
    assert "P499" in uids and "P0" not in uids, "the oldest positions go first"


def test_sdk_security_warnings_are_logged_counted_and_explain_a_clock(caplog):
    """With clocks more than 48 hours apart (or one 30 days behind) the SDK
    refuses the other side's signed control frames and says so in a
    security_warning event. The gateway dropped that event, so the operator
    saw two gateways that simply never met."""
    import logging

    from op_tak.mesh import SdkMesh

    m = SdkMesh(from_dict({}), "op-tak-self", "SELF", lambda *a: None)
    m.address = "off1qself"
    peer = "off1qpeerpeerpeerpeerpeerpeerpeerpeerpeer"
    warning = {"type": "security_warning", "peer_id": peer, "reason_code": "STALE_CONTROL_FRAME",
               "reason": "Control message refused for clock skew"}
    with caplog.at_level(logging.WARNING, logger="op_tak.mesh"):
        for _ in range(50):
            m._handle(dict(warning))
        m._handle({"type": "security_warning", "peer_id": None, "reason_code": None})
        m._handle({"type": "security_warning", "peer_id": peer, "reason_code": ["odd"]})
    logged = [r for r in caplog.records if "STALE_CONTROL_FRAME" in r.getMessage()]
    assert len(logged) == 1, "logged once per peer and reason, not once per frame"
    assert "clock" in logged[0].getMessage().lower() and peer in logged[0].getMessage()
    status = m.status()
    assert status["security_warnings"]["STALE_CONTROL_FRAME"] == 50
    assert status["security_warnings_last"]["peer"] == peer


class _FakeProtocol:
    def __init__(self):
        self.sent = []
        self.n = 0

    def send_message_rich(self, peer, content, options):
        self.n += 1
        self.sent.append((peer, content, bool(getattr(options, "ephemeral", False))))
        return f"m{self.n}"

    def cancel_outgoing_message(self, message_id):
        return True


class _FakePeerStream:
    def __init__(self):
        self.peers = set()

    def connected_peers(self):
        return list(self.peers)


def test_positions_sent_into_a_link_that_then_died_are_resent_reliably():
    """A position goes out without store and forward while the peer looks
    connected. In a 30 s outage the TCP link still looks connected for about
    that long, so every position sent in it went into a dead socket and the
    far side kept the last one from before the outage (netsim outage30)."""
    from dataclasses import replace
    from types import SimpleNamespace

    from op_tak.envelope import decode_event
    from op_tak.mesh import SdkMesh

    cfg = from_dict({"mesh": {"gateways": ["off1qpeerpeerpeerpeerpeerpeerpeerpeerpeer"]}})
    peer = cfg.mesh.gateways[0]
    m = SdkMesh(cfg, "op-tak-self", "SELF", lambda *a: None)
    m.address = "off1qself"
    proto, stream = _FakeProtocol(), _FakePeerStream()
    m._pm = SimpleNamespace(protocol=proto, peer_stream=stream)
    assert peer in m.targets()
    stream.peers.add(peer)
    m._watch_links()
    rule = cfg.rule_for("a-f-G")
    base = vector("pli-atak.xml")
    now = int(time.time() * 1000)
    for i in range(5):
        m.send_event(replace(base, uid="U1", time_ms=now + i, stale_ms=now + 120_000), rule)
    m.send_event(replace(base, uid="U2", time_ms=now, stale_ms=now + 120_000), rule)
    assert [e for _, _, e in proto.sent] == [True] * 6
    proto.sent.clear()
    stream.peers.clear()  # the SDK finally notices the link is gone
    m._watch_links()
    resent = [(decode_event(c).uid, decode_event(c).time_ms) for p, c, eph in proto.sent if not eph]
    assert sorted(resent) == [("U1", now + 4), ("U2", now)], "the newest per uid, stored and forwarded"
    assert m.status()["queues"]["superseding_index"] == 2
    proto.sent.clear()
    m._watch_links()
    assert proto.sent == [], "resent once, not on every check"
