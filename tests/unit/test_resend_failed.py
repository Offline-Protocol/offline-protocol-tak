# SPDX-License-Identifier: AGPL-3.0-only
"""A reliable event the SDK gives up on is sent again while it is still
worth delivering.

Over a link losing half its packets the SDK spent its retry budget on one
GeoChat message and reported message_failed; the gateway only counted it,
so the chat never arrived although it had 24 hours to live (netsim loss50).
"""

from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace

from helpers import vector

from op_tak import mesh as mesh_mod
from op_tak.config import from_dict
from op_tak.envelope import decode_event
from op_tak.mesh import SdkMesh

PEER = "off1qpeerpeerpeerpeerpeerpeerpeerpeerpeer"


class FakeProtocol:
    def __init__(self):
        self.sent = []
        self.n = 0

    def send_message_rich(self, peer, content, options):
        self.n += 1
        mid = f"m{self.n}"
        self.sent.append((peer, decode_event(content).uid, mid))
        return mid

    def cancel_outgoing_message(self, message_id):
        return True


def make():
    cfg = from_dict({"mesh": {"gateways": [PEER]}})
    m = SdkMesh(cfg, "op-tak-self", "SELF", lambda *a: None)
    m.address = "off1qself"
    proto = FakeProtocol()
    m._pm = SimpleNamespace(protocol=proto, peer_stream=SimpleNamespace(connected_peers=lambda: []))
    delayed = []
    m._later = lambda delay, fn: delayed.append((delay, fn))
    return m, proto, delayed, cfg


def chat(uid="GeoChat.A.All Chat Rooms.x", stale_s=86400):
    now = int(time.time() * 1000)
    return replace(vector("geochat-all.xml"), uid=uid, time_ms=now, stale_ms=now + stale_s * 1000)


def failed(mid, reason="Max retries exceeded"):
    return {"type": "message_failed", "message_id": mid, "reason": reason, "retry_count": 8}


def test_a_failed_chat_is_sent_again_after_a_pause():
    m, proto, delayed, cfg = make()
    ev = chat()
    assert m.send_event(ev, cfg.rule_for(ev.type)) == 1
    mid = proto.sent[-1][2]
    m._handle(failed(mid))
    assert len(delayed) == 1 and delayed[0][0] > 0
    delayed.pop()[1]()
    assert [u for _, u, _ in proto.sent] == [ev.uid, ev.uid]
    assert m.stats.resent_after_failure == 1


def test_a_delivered_chat_is_not_sent_again():
    m, proto, delayed, cfg = make()
    ev = chat()
    m.send_event(ev, cfg.rule_for(ev.type))
    m._handle({"type": "message_delivered", "message_id": proto.sent[-1][2]})
    m._handle(failed(proto.sent[-1][2]))
    assert delayed == []


def test_an_expired_message_is_not_sent_again():
    m, proto, delayed, cfg = make()
    ev = chat()
    m.send_event(ev, cfg.rule_for(ev.type))
    m._handle(failed(proto.sent[-1][2], reason="Message expired"))
    assert delayed == []


def test_a_message_that_went_stale_while_waiting_is_not_sent_again():
    m, proto, delayed, cfg = make()
    ev = chat(stale_s=4)
    m.send_event(ev, cfg.rule_for(ev.type))
    m._handle(failed(proto.sent[-1][2]))
    if delayed:
        real = time.time
        mesh_mod.time.time = lambda: real() + 10
        try:
            delayed.pop()[1]()
        finally:
            mesh_mod.time.time = real
    assert len(proto.sent) == 1


def test_resends_give_up_after_a_few_attempts():
    m, proto, delayed, cfg = make()
    ev = chat()
    m.send_event(ev, cfg.rule_for(ev.type))
    for _ in range(20):
        m._handle(failed(proto.sent[-1][2]))
        if not delayed:
            break
        delayed.pop()[1]()
    assert 1 < len(proto.sent) <= 1 + mesh_mod.MAX_RESENDS


def test_positions_are_not_resent_after_failure():
    """Latest-mode positions are superseded by the next one instead."""
    m, proto, delayed, cfg = make()
    now = int(time.time() * 1000)
    pos = replace(vector("pli-atak.xml"), time_ms=now, stale_ms=now + 120_000)
    m.send_event(pos, cfg.rule_for(pos.type))
    m._handle(failed(proto.sent[-1][2]))
    assert delayed == []


def test_tracking_is_bounded():
    m, proto, delayed, cfg = make()
    rule = cfg.rule_for("b-t-f")
    for i in range(mesh_mod.MAX_TRACKED_RELIABLE + 500):
        m.send_event(chat(uid=f"GeoChat.A.All Chat Rooms.{i}"), rule)
    assert len(m._reliable) <= mesh_mod.MAX_TRACKED_RELIABLE


def test_the_sdk_retry_ceiling_is_set_from_the_config():
    """The SDK backs off up to 300 s between retries of an unacknowledged
    message by default. Over a link losing half its packets, two chats were
    still waiting after 15 minutes (netsim loss50, fourth run). The gateway
    sets the ceiling to mesh.retry_max_delay (30 s by default)."""
    calls = []
    for given, want_ms in ((None, 30_000), ("2m", 120_000), ("300s", 300_000)):
        cfg = from_dict({"mesh": {} if given is None else {"retry_max_delay": given}})
        m = SdkMesh(cfg, "op-tak-self", "SELF", lambda *a: None)
        proto = SimpleNamespace(update_retry_config=calls.append)
        m._apply_retry_config(proto)
        rc = calls[-1]
        assert rc.max_delay_ms == want_ms
        # The rest stay at the SDK's documented defaults.
        assert (rc.max_retries, rc.initial_delay_ms, rc.backoff_multiplier) == (10, 1000, 2.0)
        assert rc.outbox_max_lifetime_ms == rc.pending_message_max_lifetime_ms == 604_800_000


def test_a_retry_ceiling_out_of_range_is_refused():
    import pytest

    from op_tak.config import ConfigError

    for bad in ("0s", "500ms", "2h", "nan"):
        with pytest.raises(ConfigError):
            from_dict({"mesh": {"retry_max_delay": bad}})


def test_retry_cannot_restart_rule_max_age(monkeypatch):
    m, proto, delayed, cfg = make()
    ev = chat()
    rule = replace(cfg.rule_for(ev.type), max_age=5.0)
    assert m.send_event(ev, rule) == 1
    m._handle(failed(proto.sent[-1][2]))
    now = time.time()
    monkeypatch.setattr(mesh_mod.time, "time", lambda: now + 10)
    for _, callback in delayed:
        callback()
    assert len(proto.sent) == 1


def test_position_link_loss_resend_obeys_original_max_age(monkeypatch):
    m, proto, _, cfg = make()
    ev = vector("pli-atak.xml")
    rule = replace(cfg.rule_for(ev.type), max_age=5.0)
    m.neighbors.add(PEER)
    m._watch_links()
    assert m.send_event(ev, rule) == 1
    assert m.stats.sends_ephemeral == 1
    now = time.time()
    monkeypatch.setattr(mesh_mod.time, "time", lambda: now + 10)
    m.neighbors.clear()
    m._watch_links()
    assert len(proto.sent) == 1
