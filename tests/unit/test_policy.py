# SPDX-License-Identifier: AGPL-3.0-only
from dataclasses import replace

from helpers import vector

from op_tak.config import from_dict
from op_tak.policy import DedupCache, Policy, TokenBucket


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(data=None):
    clock = Clock()
    return Policy(from_dict(data or {}), clock=clock), clock


def test_dedup_cache_window_and_bound():
    clock = Clock()
    cache = DedupCache(10, 100, clock)
    assert cache.check_and_add(("a", 1))
    assert not cache.check_and_add(("a", 1))
    clock.t += 11
    assert cache.check_and_add(("a", 1))
    for i in range(500):
        cache.add(("x", i))
    assert len(cache) <= 100


def test_token_bucket():
    clock = Clock()
    b = TokenBucket(2, 3, clock)
    assert [b.take() for _ in range(4)] == [True, True, True, False]
    assert 0 < b.wait_time() <= 0.5
    clock.t += 0.5
    assert b.take()


def test_allowlist_dedup_and_update():
    p, _ = make()
    e = vector("pli-atak.xml")
    assert p.admit_local(e).forward
    v = p.admit_local(e)
    assert not v.forward and v.reason == "duplicate"
    newer = replace(e, time_ms=e.time_ms + 1000, stale_ms=e.stale_ms + 1000)
    assert p.admit_local(newer).forward
    ping = vector("ping.xml")
    assert p.admit_local(ping).reason == "control"


def test_stale_is_dropped_both_ways():
    p, _ = make()
    e = vector("pli-atak.xml")
    stale = replace(e, stale_ms=e.time_ms - 1)
    assert p.admit_local(stale).reason == "stale"
    almost = replace(e, uid="other", stale_ms=e.time_ms + 500)  # under min_stale_remaining (2 s)
    assert p.admit_mesh(almost).reason == "stale"


def test_out_of_order_positions_are_dropped():
    p, _ = make()
    e = vector("pli-atak.xml")
    newer = replace(e, time_ms=e.time_ms + 5000, stale_ms=e.stale_ms + 5000)
    assert p.admit_mesh(newer).forward
    assert p.admit_mesh(e).reason == "out_of_order"


def test_size_limit():
    p, _ = make({"forward": {"max_event_bytes": 300}})
    e = vector("pli-atak.xml")
    assert e.wire_size > 300
    assert p.admit_local(e).reason == "too_large"


def test_events_another_gateway_emitted_are_not_bridged_again():
    p, _ = make()
    e = vector("pli-atak.xml").with_flow_tag("op-tak-other")
    assert p.admit_local(e).reason == "already_bridged"
    # ...and its copy from the mesh is then a duplicate.
    assert p.admit_mesh(e).reason == "duplicate"
    p2, _ = make({"forward": {"forward_foreign_gateway_traffic": True}})
    assert p2.admit_local(e).forward


def test_interval_wait_for_latest_mode():
    p, clock = make()
    rule = p.cfg.rule_for("a-f-G-U-C")
    assert p.interval_wait(rule, "u") == 0
    p.mark_sent(rule, "u")
    assert p.interval_wait(rule, "u") == rule.min_interval
    clock.t += rule.min_interval
    assert p.interval_wait(rule, "u") == 0


def test_counters():
    p, _ = make()
    e = vector("pli-atak.xml")
    p.admit_local(e)
    p.admit_local(e)
    assert p.counters["to_mesh.forwarded"] == 1 and p.counters["to_mesh.duplicate"] == 1


def test_addressed_events_stay_off_the_mesh_by_default():
    p, _ = make()
    e = vector("geochat-all.xml")
    direct = replace(e, uid="dm", detail_xml=e.detail_xml.replace('chatroom="All Chat Rooms"', 'chatroom="Bob"'))
    assert direct.addressed()
    assert p.admit_local(direct).reason == "addressed"
    marti = replace(e, uid="m2", detail_xml=e.detail_xml + '<marti><dest callsign="Bob"/></marti>')
    assert marti.addressed() and p.admit_local(marti).reason == "addressed"
    assert not e.addressed() and p.admit_local(e).forward
    p2, _ = make({"forward": {"addressed_events": "broadcast"}})
    assert p2.admit_local(direct).forward


def test_control_and_pings_never_cross_even_with_a_catch_all_rule():
    p, _ = make({"forward": {"rules": [{"name": "all", "types": ["*"]}]}})
    for t in ("t-x-c-t", "t-x-c-t-r", "t-x-takp-v", "t-x-takp-q"):
        e = replace(vector("pli-atak.xml"), type=t, uid=f"ctl-{t}")
        assert p.admit_local(e).reason == "control"
    delete = replace(vector("pli-atak.xml"), type="t-x-d-d", uid="del-1")
    assert p.admit_local(delete).forward


def test_mesh_events_obey_the_receivers_addressed_setting():
    p, _ = make()
    e = vector("geochat-all.xml")
    direct = replace(e, uid="dm-in", detail_xml=e.detail_xml.replace('chatroom="All Chat Rooms"', 'chatroom="Bob"'))
    assert p.admit_mesh(direct).reason == "addressed"
    p2, _ = make({"forward": {"addressed_events": "broadcast"}})
    assert p2.admit_mesh(direct).forward


def test_returning_echo_cannot_shorten_a_long_event_dedup_window():
    policy, clock = make()
    event = vector("geochat-all.xml")
    event = replace(event, stale_ms=event.time_ms + 3_600_000)
    assert policy.admit_mesh(event).forward
    clock.t += 1
    echo = event.with_flow_tag("op-tak-other")
    assert policy.admit_local(echo).reason == "already_bridged"
    clock.t += policy.cfg.forward.dedup_window + 1
    assert policy.admit_mesh(event).reason == "duplicate"
