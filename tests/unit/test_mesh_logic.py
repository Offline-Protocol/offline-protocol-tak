"""The gateway peer set and message handling, without an engine."""

from helpers import vector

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
