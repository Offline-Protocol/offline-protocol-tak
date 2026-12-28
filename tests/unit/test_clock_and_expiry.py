# SPDX-License-Identifier: AGPL-3.0-only
"""Regression tests for the second netsim run: gateways whose clocks
differ by minutes, and a dead gateway that was never forgotten because its
neighbours kept naming it.

The SDK drops a message whose ``expires_at_ms`` has passed by the
*receiver's* clock and makes no allowance for skew. Hellos expired two
minutes after they were made, so with clocks ten minutes apart one gateway
dropped every hello of the other on arrival: one side proved the other, the
other never did, and nothing was logged (netsim ``clocks``, +10m and -10m).
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from op_tak import mesh as mesh_mod
from op_tak.config import from_dict
from op_tak.envelope import Hello, decode_control
from op_tak.mesh import SdkMesh

A = "off1qaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
C = "off1qccccccccccccccccccccccccccccccccccccc"


class FakeProtocol:
    def __init__(self):
        self.sent: list[tuple[str, str, object, str]] = []
        self.cancelled: list[str] = []
        self.n = 0

    def send_message_rich(self, peer, content, options):
        self.n += 1
        mid = f"m{self.n}"
        self.sent.append((peer, content, options, mid))
        return mid

    def cancel_outgoing_message(self, message_id):
        self.cancelled.append(message_id)
        return True


def make(**m):
    sdk = SdkMesh(from_dict({"mesh": m}), "op-tak-self", "SELF", lambda *a: None)
    sdk.address = "off1qself"
    proto = FakeProtocol()
    sdk._pm = SimpleNamespace(protocol=proto, peer_stream=SimpleNamespace(connected_peers=lambda: []))
    return sdk, proto


def hello_from(sender, **kw):
    return {"type": "message_received", "sender": sender, "content": Hello("gw", "X", "0", **kw).encode(),
            "encrypted": True}


def test_a_hello_outlives_a_clock_skew_of_hours():
    m, proto = make()
    m._send_hello(A)
    _, content, options, _ = proto.sent[-1]
    left_s = (options.expires_at_ms - time.time() * 1000) / 1000
    assert left_s >= 3 * 3600, f"a hello expires {left_s:.0f} s after it is made; skew drops it on arrival"
    assert decode_control(content).sent_ms > 0, "a hello says when it was made"


def test_only_the_newest_hello_to_a_peer_waits_in_the_queue():
    """With a longer lifetime, hellos to an unreachable gateway would pile up
    in the SDK's queue; each new one replaces the last."""
    m, proto = make()
    for _ in range(5):
        m._send_hello(A)
    ids = [mid for p, _, _, mid in proto.sent if p == A]
    assert proto.cancelled == ids[:-1]
    m._handle({"type": "message_delivered", "message_id": ids[-1]})
    m._send_hello(A)
    assert ids[-1] not in proto.cancelled, "a delivered hello is not cancelled"


def test_a_peer_clock_offset_is_measured_reported_and_logged_once(caplog):
    m, _ = make()
    ahead = int(time.time() * 1000) + 600_000
    with caplog.at_level(logging.WARNING, logger="op_tak.mesh"):
        for i in range(5):
            m._handle(hello_from(A, sent_ms=ahead + i))
    peer = next(g for g in m.status()["gateways"] if g["address"] == A)
    assert 590 <= peer["clock_offset_s"] <= 610
    warned = [r.getMessage() for r in caplog.records if "clock" in r.getMessage()]
    assert len(warned) == 1 and "ahead" in warned[0] and A in warned[0]


def test_a_late_hello_does_not_look_like_a_slow_clock():
    """A hello that sat in a queue for a while looks old. The estimate keeps
    the most recent hellos and trusts the least delayed one."""
    m, _ = make()
    now = int(time.time() * 1000)
    m._handle(hello_from(A, sent_ms=now - 400_000))  # queued for almost 7 minutes
    m._handle(hello_from(A, sent_ms=now - 300))
    peer = next(g for g in m.status()["gateways"] if g["address"] == A)
    assert abs(peer["clock_offset_s"]) < 2


def test_a_hello_without_a_time_from_an_older_gateway_is_accepted():
    m, _ = make()
    m._handle(hello_from(A))
    assert m.peers[A].proved
    peer = next(g for g in m.status()["gateways"] if g["address"] == A)
    assert peer["clock_offset_s"] is None


def test_a_gateway_that_expired_is_not_relearned_from_another_gateways_hello():
    """1 -- 2 -- 3 in a line. 3 dies; 1 and 2 expire it, but 2's hello still
    named it, so 1 learned it again as a hint at once and kept it for ten
    more minutes (netsim three-and-four-gateways)."""
    m, _ = make(gateway_expiry="2m")
    m._handle(hello_from(C))
    m._handle(hello_from(A))
    assert m.peers[C].proved
    later = time.monotonic() + 121
    m.peers[A].last_heard = later  # A is still talking
    m._expire(later)
    assert C not in m.peers
    m._handle(hello_from(A, known=[C]))
    assert C not in m.peers, "a gateway just expired for silence came back as a hint"
    m._handle(hello_from(C))
    assert m.peers[C].proved, "a gateway that speaks for itself is learned again at once"


def test_an_unanswered_hint_expires_with_gateway_expiry():
    m, _ = make(gateway_expiry="2m")
    m._handle(hello_from(A, known=[C]))
    assert C in m.peers and not m.peers[C].proved
    m.peers[A].last_heard = time.monotonic() + 121
    m._expire(time.monotonic() + 121)
    assert C not in m.peers


def test_forgotten_addresses_are_bounded():
    m, _ = make(gateway_expiry="2m")
    for i in range(5000):
        m._forgotten[f"off1q{i:039d}"] = time.monotonic()
        m._trim_forgotten()
    assert len(m._forgotten) <= mesh_mod.MAX_FORGOTTEN
