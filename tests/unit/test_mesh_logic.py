# SPDX-License-Identifier: AGPL-3.0-only
"""The gateway peer set and message handling, without an engine."""

import time

from helpers import vector

from op_tak import mesh as mesh_mod
from op_tak.config import from_dict
from op_tak.envelope import Hello, encode_event
from op_tak.mesh import SdkMesh, derive_uid

A = "off1qaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
B = "off1qbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
C = "off1qccccccccccccccccccccccccccccccccccccc"


def mesh(**m):
    got = []
    sdk = SdkMesh(from_dict({"mesh": m}), "op-tak-self", "SELF", lambda s, e, meta: got.append((s, e)))
    sdk.address = "off1qself"
    return sdk, got


def msg(sender, content, encrypted=True):
    return {"type": "message_received", "sender": sender, "content": content, "encrypted": encrypted}


def test_a_cot_message_proves_its_sender_and_is_delivered():
    m, got = mesh()
    m._handle(msg(A, encode_event(vector("pli-atak.xml"))))
    assert got and got[0][0] == A
    assert m.peers[A].proved and m.stats.received == 1 and m.stats.received_unencrypted == 0


def test_a_hello_names_other_gateways_as_unproved_hints():
    m, _ = mesh()
    m._handle(msg(A, Hello("gw-a", "A", "0.1.0", known=[C]).encode()))
    assert m.peers[A].proved and m.peers[A].callsign == "A"
    assert C in m.peers and not m.peers[C].proved
    # A hint gets a hello, not traffic, until it answers.
    assert m.targets() == [A]
    m._handle(msg(C, Hello("gw-c", "C", "0.1.0").encode()))
    assert set(m.targets()) == {A, C}


def test_other_application_traffic_is_ignored():
    m, got = mesh()
    m._handle(msg(A, "hello from a chat app"))
    assert not got and m.stats.ignored_other == 1 and A not in m.peers


def test_allowlist_rejects_unlisted_senders_and_hints():
    m, got = mesh(allowed_gateways=[A])
    m._handle(msg(B, encode_event(vector("pli-atak.xml"))))
    assert not got and m.stats.rejected_sender == 1 and B not in m.peers
    m._handle(msg(A, Hello("gw-a", "A", "", known=[B]).encode()))
    assert A in m.peers and B not in m.peers
    assert m.targets() == [A]


def test_learning_can_be_turned_off_but_static_gateways_stay():
    m, got = mesh(learn_gateways=False, gateways=[B])
    m._handle(msg(A, encode_event(vector("pli-atak.xml"))))
    assert got  # delivered, but A is not added as a forwarding target
    assert m.targets() == [B]


def test_unencrypted_messages_are_counted():
    m, _ = mesh()
    m._handle(msg(A, encode_event(vector("pli-atak.xml")), encrypted=False))
    assert m.stats.received_unencrypted == 1


def test_the_peer_set_is_bounded_and_keeps_static_entries():
    m, _ = mesh(max_gateways=3, gateways=[A])
    for i in range(10):
        m._learn(f"off1q{i:039d}", proved=True)
    assert len(m.peers) == 3 and A in m.peers


def test_derived_uid():
    assert derive_uid("off1qy4fpd2wczvs5uusdtepq8pylmvy4al26usutprk") == "op-tak-qy4fpd2wczvs"
    assert derive_uid("") == "op-tak-gateway"


def addr(i, tag="h"):
    return f"off1q{tag}{i:038d}"


def test_one_hello_can_name_only_a_few_hints():
    m, _ = mesh()
    many = [addr(i) for i in range(64)]
    m._handle(msg(A, Hello("gw-a", "A", "", known=many).encode()))
    unproved = [a for a, p in m.peers.items() if not p.proved]
    assert len(unproved) == mesh_mod.MAX_HINTS_PER_HELLO
    assert m.targets() == [A]


def test_hints_never_push_out_gateways_that_answered():
    m, _ = mesh(max_gateways=4)
    for i in range(4):
        m._learn(addr(i, "p"), proved=True)
    # The set is full of proved gateways: a hint is refused.
    m._handle(msg(addr(0, "p"), Hello("gw", "", "", known=[addr(1)]).encode()))
    assert addr(1) not in m.peers
    assert all(p.proved for p in m.peers.values()) and len(m.peers) == 4
    # A newly proved gateway pushes out the least recently heard proved one.
    m._learn(addr(9, "p"), proved=True)
    assert addr(9, "p") in m.peers and len(m.peers) == 4


def test_unproved_hints_are_bounded_and_go_first():
    m, _ = mesh(max_gateways=64)
    for batch in range(4):
        hints = [addr(batch * 16 + i) for i in range(16)]
        m._handle(msg(A, Hello("gw-a", "A", "", known=hints).encode()))
    unproved = [a for a, p in m.peers.items() if not p.proved]
    assert len(unproved) <= mesh_mod.MAX_UNPROVED


def test_quiet_gateways_and_old_hints_expire_but_static_ones_stay():
    m, _ = mesh(gateways=[B], gateway_expiry="20m")
    m._handle(msg(A, Hello("gw-a", "A", "", known=[C]).encode()))
    now = time.monotonic()
    m._expire(now + 300)
    assert A in m.peers and C in m.peers
    m._expire(now + mesh_mod.HINT_EXPIRY_S + 1)
    assert C not in m.peers and A in m.peers  # 601 s < 20 min
    m._expire(now + 1201)
    assert A not in m.peers and B in m.peers
    assert m.targets() == [B]


def test_expiry_zero_keeps_learned_gateways():
    m, _ = mesh(gateway_expiry=0)
    m._handle(msg(A, encode_event(vector("pli-atak.xml"))))
    m._expire(time.monotonic() + 10 * 86400)
    assert A in m.peers


def test_keepalive_greets_a_gateway_that_went_quiet():
    m, _ = mesh(gateway_expiry="20m")
    sent = []
    m._send_hello = lambda peer, reply=False: sent.append(peer)
    m._handle(msg(A, encode_event(vector("pli-atak.xml"))))
    m._keepalive(time.monotonic() + 60)
    assert sent == []
    m._keepalive(time.monotonic() + m._keepalive_interval() + 1)
    assert sent == [A]


def test_hello_times_for_vanished_addresses_are_pruned():
    m, _ = mesh()
    m._hello_at[addr(1)] = time.monotonic() - mesh_mod.HELLO_INTERVAL_S - 1
    m._hello_at[addr(2)] = time.monotonic()
    m._expire()
    assert addr(1) not in m._hello_at and addr(2) in m._hello_at
