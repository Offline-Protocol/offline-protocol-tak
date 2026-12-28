# SPDX-License-Identifier: AGPL-3.0-only
"""Faults between and inside gateways, with real gateway processes in
network namespaces: a link outage and recovery, killing and restarting each
side mid-traffic, clock skew and clocks that step backwards and forwards,
three and four gateways (learning over multi-hop, expiry, fan-out once),
multicast on and off, and replay to TAK clients that join after a restart.
"""

from __future__ import annotations

import asyncio
import signal
import time

import pytest
from netlab import FAKETIME_LIB, Lab, chat, faketime_env, marker, measure, position, read_event


async def two_gateways(make_lab, **kw):
    lab = make_lab(2)
    for i in (1, 2):
        lab.add_gateway(i, **kw)
        lab.start(i)
    for i in (1, 2):
        await lab.wait_ready(i)
    await lab.wait_peers(1, [2])
    await lab.wait_peers(2, [1])
    return lab


def no_dups(client, uids) -> None:
    dups = {u: client.count(u) for u in uids if client.count(u) > 1}
    assert not dups, f"delivered more than once: {dups}"


# -- outage ----------------------------------------------------------------------


@pytest.mark.parametrize("outage_s", [30, 90])
async def test_link_outage_then_recovery(make_lab, outage_s):
    """The mesh link goes dark (100 % loss) while both sides keep sending.
    Everything reliable sent during the outage arrives once the link is back,
    exactly once, and the newest position arrives."""
    lab = await two_gateways(make_lab)
    a, b = await lab.client(1), await lab.client(2)
    await asyncio.sleep(0.5)
    a.send(chat("ALPHA", "before the outage", msg_id="pre"))
    await b.wait_for(lambda e: e.uid.endswith(".pre"), 30)

    lab.impair("loss 100%")
    t_cut = time.time()
    to_b, to_a = set(), set()
    n = 0
    while time.time() - t_cut < outage_s:
        a.send(chat("ALPHA", f"during {n}", msg_id=f"out-a{n}"))
        to_b.add(f"GeoChat.ALPHA.All Chat Rooms.out-a{n}")
        if n % 2 == 0:
            a.send(marker(f"OUT-MARK-{n}", 38.0, -77.0 + n / 1000))
            to_b.add(f"OUT-MARK-{n}")
            b.send(chat("BRAVO", f"during {n}", msg_id=f"out-b{n}"))
            to_a.add(f"GeoChat.BRAVO.All Chat Rooms.out-b{n}")
        last_pos = time.time()
        a.send(position("MOVER", 38.5 + n / 10000, -77.1, at=last_pos, stale_s=300))
        n += 1
        await asyncio.sleep(1)
    lab.impair("")
    t_back = time.monotonic()
    took_b = await b.wait_all(to_b, 180)
    took_a = await a.wait_all(to_a, 180)
    await b.wait_for(lambda e: e.uid == "MOVER" and abs(e.time - last_pos) < 0.01, 120, "newest position")
    measure(f"outage{outage_s}.recovered_all_s", round(max(took_a, took_b), 1))
    measure(f"outage{outage_s}.newest_position_s", round(time.monotonic() - t_back, 1))
    await asyncio.sleep(2)
    no_dups(b, to_b)
    no_dups(a, to_a)
    seen = [e.time for e in b.events if e.uid == "MOVER"]
    assert seen == sorted(seen)
    assert all(g.alive() for g in lab.gateways.values()) and lab.tracebacks() == {}


# -- kill and restart --------------------------------------------------------------


async def test_kill_and_restart_each_side_mid_traffic(make_lab):
    """SIGKILL the receiving side while traffic flows, then the sending side
    while it holds queued events, then crash-loop one gateway. Queued events
    survive in the sealed store, addresses stay, nothing is delivered twice."""
    replay = {"local": {"replay_types": ["a-*", "b-m-p-*", "b-t-f"]}}
    lab = await two_gateways(make_lab, options=replay)
    addr = {i: (await lab.status(i))["mesh"]["address"] for i in (1, 2)}
    a = await lab.client(1)
    seen_b: list = []

    async def b_client():
        return await lab.client(2)

    b = await b_client()
    await asyncio.sleep(0.5)

    # 1. B is killed while A sends; A's chats queue; B restarts with its state.
    sent = set()
    for n in range(10):
        a.send(chat("ALPHA", f"phase1 {n}", msg_id=f"k1-{n}"))
        sent.add(f"GeoChat.ALPHA.All Chat Rooms.k1-{n}")
        if n == 4:
            seen_b += b.events
            lab.kill(2)
        await asyncio.sleep(0.3)
    await asyncio.sleep(2)
    lab.start(2)
    await lab.wait_ready(2)
    b = await b_client()
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not sent <= {e.uid for e in seen_b + b.events}:
        await asyncio.sleep(0.5)
    missing = sent - {e.uid for e in seen_b + b.events}
    assert not missing, f"lost when B was killed: {sorted(missing)}"
    assert (await lab.status(2))["mesh"]["address"] == addr[2]

    # 2. The link is cut so A holds chats in its store; A is killed and restarted.
    lab.impair("loss 100%")
    held = set()
    for n in range(6):
        a.send(chat("ALPHA", f"phase2 {n}", msg_id=f"k2-{n}"))
        held.add(f"GeoChat.ALPHA.All Chat Rooms.k2-{n}")
    await asyncio.sleep(4)  # handed to the SDK and sealed in A's store
    lab.kill(1)
    lab.start(1)
    await lab.wait_ready(1)
    assert (await lab.status(1))["mesh"]["address"] == addr[1]
    lab.impair("")
    took = await b.wait_all(held, 180)
    measure("kill.queued_after_sender_restart_s", round(took, 1))

    # 3. Crash loop: B killed 5 times, 1 to 3 s after each start.
    for n in range(5):
        lab.kill(2)
        lab.start(2)
        await asyncio.sleep(1 + n * 0.5)
    lab.kill(2)
    lab.start(2)
    await lab.wait_ready(2)
    assert (await lab.status(2))["mesh"]["address"] == addr[2]
    a = await lab.client(1)
    b = await b_client()
    await asyncio.sleep(0.5)
    a.send(chat("ALPHA", "after the crash loop", msg_id="k3"))
    b.send(chat("BRAVO", "after the crash loop", msg_id="k3b"))
    await b.wait_for(lambda e: e.uid.endswith(".k3"), 120)
    await a.wait_for(lambda e: e.uid.endswith(".k3b"), 120)
    no_dups(b, sent | held)
    assert lab.tracebacks() == {}


# -- clocks ------------------------------------------------------------------------

needs_faketime = pytest.mark.skipif(not FAKETIME_LIB, reason="NETSIM_FAKETIME_LIB (libfaketime) not set")


SKEW_S = {"+90s": 90, "-90s": -90, "+10m": 600, "-10m": -600, "+2h": 7200}


@needs_faketime
@pytest.mark.parametrize("skew", list(SKEW_S))
async def test_fixed_clock_skew_on_one_gateway(make_lab, skew):
    """Gateway B's wall clock is off by ``skew``, well inside the SDK's
    window for signed control frames (30 days behind, 48 hours ahead).
    The gateways prove each other and chat (24 h stale) crosses both ways.
    A position with 2 minutes to live crosses too while the skew is under
    that. Past a minute apart each gateway reports the other's clock
    offset on /status and says in its log to fix the clocks.

    The first netsim run found that with 10 minutes of skew only one side
    ever heard the other: hellos expired 2 minutes after they were made,
    and the SDK drops a message whose expiry has passed by the receiver's
    clock."""
    lab = make_lab(2)
    lab.add_gateway(1)
    lab.add_gateway(2, env=faketime_env(skew))
    for i in (1, 2):
        lab.start(i)
        await lab.wait_ready(i)
    t0 = time.monotonic()
    await lab.wait_peers(1, [2], timeout=120)
    await lab.wait_peers(2, [1], timeout=120)
    measure(f"skew{skew}.peers_proved_s", round(time.monotonic() - t0, 1))
    a, b = await lab.client(1), await lab.client(2)
    await asyncio.sleep(0.5)
    a.send(chat("ALPHA", "skew", msg_id="s-a"))
    b.send(chat("BRAVO", "skew", msg_id="s-b"))
    await b.wait_for(lambda e: e.uid.endswith(".s-a"), 60)
    await a.wait_for(lambda e: e.uid.endswith(".s-b"), 60)
    want = SKEW_S[skew]
    if abs(want) < 120:
        a.send(position("SKEWED", 38.0, -77.0, stale_s=120))
        await b.wait_for(lambda e: e.uid == "SKEWED", 60)
    if abs(want) >= 60:
        deadline = time.monotonic() + 90
        while True:
            offsets = []
            for i, sign in ((1, 1), (2, -1)):
                gws = (await lab.status(i))["mesh"]["gateways"]
                offsets.append([sign * g["clock_offset_s"] for g in gws if g.get("clock_offset_s") is not None])
            if all(o and abs(o[0] - want) < 30 for o in offsets):
                break
            assert time.monotonic() < deadline, f"clock offset not reported as about {want} s: {offsets}"
            await asyncio.sleep(2)
        logs = lab.logs(1) + lab.logs(2)
        assert "has a clock about" in logs and "Set both clocks" in logs, "the log must point at the clocks"
    assert lab.tracebacks() == {}


@needs_faketime
async def test_clocks_beyond_the_sdk_window_are_reported(make_lab):
    """Gateway B is 3 days ahead: past the SDK's 48 hour allowance for a
    signed control frame from the future. Gateway A refuses B's frames, the
    two never connect, and A says why (STALE_CONTROL_FRAME, and the clocks)
    instead of just never meeting."""
    lab = make_lab(2)
    lab.add_gateway(1)
    lab.add_gateway(2, env=faketime_env("+3d"))
    for i in (1, 2):
        lab.start(i)
        await lab.wait_ready(i)
    t0 = time.monotonic()
    deadline = time.monotonic() + 120
    while True:
        statuses = [await lab.status(i) for i in (1, 2)]
        seen = [st["mesh"].get("security_warnings", {}).get("STALE_CONTROL_FRAME", 0) for st in statuses]
        if any(seen):
            break
        assert time.monotonic() < deadline, f"no gateway reported the refused frames: {statuses}"
        await asyncio.sleep(2)
    measure("skew+3d.refusal_reported_s", round(time.monotonic() - t0, 1))
    logs = lab.logs(1) + lab.logs(2)
    assert "STALE_CONTROL_FRAME" in logs and "clocks" in logs, "the log must point at the clocks"
    proved = [any(g["proved"] for g in st["mesh"]["gateways"]) for st in statuses]
    assert not all(proved), "the SDK refused one side's frames, so they cannot both have proved each other"
    assert lab.tracebacks() == {}


@needs_faketime
async def test_measure_the_sdk_clock_window(tmp_path):
    """Not a pass or fail on the window itself (the SDK sets it): records
    the largest skew at which two gateways still connect, for the README."""
    connected = []
    for offset in ("10m", "1h", "24h", "47h", "49h"):
        for sign in ("+", "-"):
            lab = Lab(tmp_path / f"{sign}{offset}", 2).build()
            try:
                lab.add_gateway(1)
                lab.add_gateway(2, env=faketime_env(f"{sign}{offset}"))
                for i in (1, 2):
                    lab.start(i)
                    await lab.wait_ready(i)
                try:
                    await lab.wait_peers(1, [2], timeout=45)
                    await lab.wait_peers(2, [1], timeout=15)
                    connected.append(f"{sign}{offset}")
                except AssertionError:
                    pass
                assert lab.tracebacks() == {}
            finally:
                lab.teardown()
    measure("skew.connects_at", " ".join(connected) or "none")


@needs_faketime
async def test_wall_clock_steps_backwards_and_forwards(make_lab, tmp_path):
    """Gateway B's wall clock steps back 5 minutes, then forward 2 hours (a
    GPS or NTP fix on a box with no clock battery). Chat keeps crossing both
    ways through each step, none is lost, and B never forgets A."""
    control = tmp_path / "b-clock"
    lab = make_lab(2)
    lab.add_gateway(1)
    lab.add_gateway(2, env=faketime_env("+0", control))
    for i in (1, 2):
        lab.start(i)
        await lab.wait_ready(i)
    await lab.wait_peers(1, [2])
    await lab.wait_peers(2, [1])
    a, b = await lab.client(1), await lab.client(2)
    await asyncio.sleep(0.5)
    to_a, to_b = set(), set()

    async def traffic(tag: str, seconds: float):
        end = time.monotonic() + seconds
        n = 0
        while time.monotonic() < end:
            a.send(chat("ALPHA", tag, msg_id=f"{tag}-a{n}"))
            b.send(chat("BRAVO", tag, msg_id=f"{tag}-b{n}"))
            to_b.add(f"GeoChat.ALPHA.All Chat Rooms.{tag}-a{n}")
            to_a.add(f"GeoChat.BRAVO.All Chat Rooms.{tag}-b{n}")
            n += 1
            await asyncio.sleep(0.2)

    await traffic("steady", 5)
    control.write_text("-5m\n")
    await traffic("back5m", 20)
    control.write_text("+2h\n")
    await traffic("fwd2h", 30)
    await b.wait_all(to_b, 120)
    await a.wait_all(to_a, 120)
    st = await lab.status(2)
    assert st["gateway"].get("mesh.no_gateway", 0) == 0, st["gateway"]
    assert any(g["proved"] for g in st["mesh"]["gateways"])
    no_dups(a, to_a)
    no_dups(b, to_b)
    assert lab.tracebacks() == {}


# -- three and four gateways ----------------------------------------------------------


async def test_three_gateways_in_a_line_learn_relay_and_expire(make_lab):
    """1 -- 2 -- 3 on two separate segments: 1 and 3 have no IP path to each
    other. They learn each other's addresses from 2, the SDK relays through
    2, and when 3 dies it is forgotten after gateway_expiry; when it comes
    back it is learned again."""
    lab = make_lab(3, segments=[[1, 2], [2, 3]])
    for i in (1, 2, 3):
        lab.add_gateway(i, options={"mesh": {"gateway_expiry": "2m"}})
        lab.start(i)
    for i in (1, 2, 3):
        await lab.wait_ready(i)
    t0 = time.monotonic()
    await lab.wait_peers(1, [2, 3], timeout=120)
    await lab.wait_peers(3, [1, 2], timeout=120)
    measure("line3.outer_gateways_learned_s", round(time.monotonic() - t0, 1))
    c1, c2, c3 = [await lab.client(i) for i in (1, 2, 3)]
    await asyncio.sleep(0.5)
    c1.send(chat("ONE", "to all", msg_id="l1"))
    c3.send(chat("THREE", "to all", msg_id="l3"))
    for c, uid in ((c2, ".l1"), (c3, ".l1"), (c1, ".l3"), (c2, ".l3")):
        await c.wait_for(lambda e, u=uid: e.uid.endswith(u), 60)
    await asyncio.sleep(2)
    for c in (c1, c2, c3):
        assert all(c.count(u) <= 1 for u in c.uids())
    addr3 = (await lab.status(3))["mesh"]["address"]

    lab.kill(3)
    t_kill = time.monotonic()
    deadline = t_kill + 300
    while time.monotonic() < deadline:
        known = {g["address"] for g in (await lab.status(1))["mesh"]["gateways"]}
        if addr3 not in known:
            break
        await asyncio.sleep(5)
    else:
        raise AssertionError("gateway 1 never forgot the dead gateway 3")
    measure("line3.dead_gateway_forgotten_s", round(time.monotonic() - t_kill, 1))

    lab.start(3)
    await lab.wait_ready(3)
    t_back = time.monotonic()
    await lab.wait_peers(1, [3], timeout=180)
    measure("line3.relearned_s", round(time.monotonic() - t_back, 1))
    c3 = await lab.client(3)
    await asyncio.sleep(0.5)
    c1.send(chat("ONE", "again", msg_id="l1b"))
    await c3.wait_for(lambda e: e.uid.endswith(".l1b"), 60)
    assert lab.tracebacks() == {}


async def test_four_gateways_each_event_reaches_every_other_site_once(make_lab):
    lab = make_lab(4)
    for i in (1, 2, 3, 4):
        lab.add_gateway(i)
        lab.start(i)
    for i in (1, 2, 3, 4):
        await lab.wait_ready(i)
    for i in (1, 2, 3, 4):
        await lab.wait_peers(i, [j for j in (1, 2, 3, 4) if j != i], timeout=120)
    clients = {i: await lab.client(i) for i in (1, 2, 3, 4)}
    await asyncio.sleep(0.5)
    sent: dict[int, set[str]] = {}
    for i, c in clients.items():
        sent[i] = set()
        for n in range(5):
            c.send(chat(f"SITE{i}", f"hello {n}", msg_id=f"f{i}-{n}"))
            sent[i].add(f"GeoChat.SITE{i}.All Chat Rooms.f{i}-{n}")
            c.send(marker(f"MARK-{i}-{n}", 38.0 + i, -77.0 + n / 100))
            sent[i].add(f"MARK-{i}-{n}")
    for i, c in clients.items():
        expect = set().union(*(sent[j] for j in sent if j != i))
        await c.wait_all(expect, 90)
    await asyncio.sleep(3)
    for i, c in clients.items():
        expect = set().union(*(sent[j] for j in sent if j != i))
        no_dups(c, expect)
        assert not (set(c.uids()) & sent[i]), f"site {i} got its own events back"
    assert lab.tracebacks() == {}


# -- multicast ---------------------------------------------------------------------


async def recv_all(sock, seconds: float) -> list:
    loop = asyncio.get_running_loop()
    out = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            data, addr = await asyncio.wait_for(loop.sock_recvfrom(sock, 65536), max(0.05, end - time.monotonic()))
        except TimeoutError:
            break
        out.append((data, addr))
    return out


async def test_multicast_on_and_off(make_lab):
    """With multicast on, SA multicast on site 1's LAN reaches site 2's LAN
    multicast and TCP clients, and chat goes to the chat group. Turned off on
    site 2, nothing is written to site 2's LAN, but TCP clients still get it.
    Turned off on site 1, site 1's LAN multicast is not heard."""
    from op_tak import takproto
    from op_tak.cot import parse_xml

    lab = await two_gateways(make_lab, multicast=True)
    sa_l = lab.multicast_listener(2, "239.2.3.1", 6969)
    chat_l = lab.multicast_listener(2, "224.10.10.1", 17012)
    tx = lab.multicast_sender(1)
    b = await lab.client(2)
    await asyncio.sleep(0.5)
    tx.sendto(position("MC-POS", 38.1, -77.1, stale_s=300), ("239.2.3.1", 6969))
    tx.sendto(chat("ALPHA", "over multicast", msg_id="mc1"), ("224.10.10.1", 17012))
    proto = takproto.frame_mesh(takproto.encode_message(parse_xml(marker("MC-PROTO", 38.2, -77.2))))
    tx.sendto(proto, ("239.2.3.1", 6969))
    await b.wait_all({"MC-POS", "MC-PROTO", "GeoChat.ALPHA.All Chat Rooms.mc1"}, 30)
    sa = [read_event(d) for d, addr in await recv_all(sa_l, 3) if addr[0] == "10.2.0.1"]
    chats = [read_event(d) for d, addr in await recv_all(chat_l, 1) if addr[0] == "10.2.0.1"]
    assert {"MC-POS", "MC-PROTO"} <= {e.uid for e in sa if e}
    assert [e.uid for e in chats if e] == ["GeoChat.ALPHA.All Chat Rooms.mc1"]
    await asyncio.sleep(2)
    st1 = await lab.status(1)
    assert st1["policy"].get("from_mesh.forwarded", 0) == 0, "site 2 sent site 1's own events back"

    # Site 2 with multicast off.
    lab.kill(2, signal.SIGTERM)
    lab.reconfigure(2, multicast=False)
    lab.start(2)
    await lab.wait_ready(2)
    await lab.wait_peers(1, [2])
    b = await lab.client(2)
    await asyncio.sleep(1)
    await recv_all(sa_l, 0.5)
    tx.sendto(position("MC-POS-2", 38.3, -77.3, stale_s=300), ("239.2.3.1", 6969))
    await b.wait_for(lambda e: e.uid == "MC-POS-2", 30)
    assert not [d for d, addr in await recv_all(sa_l, 3) if addr[0] == "10.2.0.1"]

    # Site 1 with multicast off: its LAN multicast is not heard at all.
    lab.kill(1, signal.SIGTERM)
    lab.reconfigure(1, multicast=False)
    lab.start(1)
    await lab.wait_ready(1)
    await lab.wait_peers(2, [1])
    tx.sendto(position("MC-POS-3", 38.4, -77.4, stale_s=300), ("239.2.3.1", 6969))
    await asyncio.sleep(5)
    assert "MC-POS-3" not in b.uids()
    assert lab.tracebacks() == {}


# -- replay after restarts -------------------------------------------------------------


async def test_clients_that_join_after_a_restart_are_shown_recent_sa(make_lab):
    """A TAK client that connects to gateway B after B restarted (cleanly or
    killed) is still shown the newest marker, route and position B had
    passed on before the restart, as long as they have not gone stale."""
    lab = await two_gateways(make_lab)
    a, b = await lab.client(1), await lab.client(2)
    await asyncio.sleep(0.5)
    a.send(marker("REPLAY-MARK", 38.0, -77.0, remarks="keep me"))
    a.send(position("REPLAY-POS", 38.1, -77.1, stale_s=600))
    a.send(position("REPLAY-SHORT", 38.2, -77.2, stale_s=8))
    await b.wait_all({"REPLAY-MARK", "REPLAY-POS", "REPLAY-SHORT"}, 30)
    await asyncio.sleep(10)  # REPLAY-SHORT goes stale

    for how in (signal.SIGTERM, signal.SIGKILL):
        await asyncio.sleep(6)  # past one save interval
        lab.kill(2, how)
        lab.start(2)
        await lab.wait_ready(2)
        late = await lab.client(2)
        got = await late.wait_for(lambda e: e.uid == "REPLAY-MARK", 15, f"replayed marker after {how.name}")
        assert got.remarks == "keep me"
        await late.wait_for(lambda e: e.uid == "REPLAY-POS", 15, f"replayed position after {how.name}")
        await asyncio.sleep(1)
        assert "REPLAY-SHORT" not in late.uids(), "a stale event must not be replayed"
        assert late.count("REPLAY-MARK") == 1
        await late.close()
    assert lab.tracebacks() == {}
