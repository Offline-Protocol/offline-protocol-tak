# SPDX-License-Identifier: AGPL-3.0-only
"""Load and resource exhaustion with real gateway processes: 50 TAK clients
on one gateway (some slow, some that never read), floods, oversized
messages, connection storms, and a soak that records memory and queue
sizes over time and fails on unbounded growth.

``NETSIM_SOAK_S`` sets the soak length (the PR run is short; the scheduled
and manual ``soak`` workflow runs it for 25 minutes). The soak writes its
samples to ``NETSIM_SOAK_CSV`` when set.
"""

from __future__ import annotations

import asyncio
import csv
import os
import random
import statistics
import time

from netlab import chat, marker, measure, position

SOAK_S = float(os.environ.get("NETSIM_SOAK_S", "180"))
PING = (
    b'<event version="2.0" uid="netsim-ping" type="t-x-c-t" time="2026-01-01T00:00:00Z" '
    b'start="2026-01-01T00:00:00Z" stale="2030-01-01T00:00:00Z" how="h-g-i-g-o">'
    b'<point lat="0" lon="0" hae="0" ce="0" le="0"/><detail/></event>'
)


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


async def test_fifty_clients_including_slow_and_deaf_ones(make_lab):
    """Gateway B serves 40 normal clients, 5 that read very slowly and 5
    that keep sending pings but never read. While site A sends a steady
    stream, every normal client gets every chat and marker, quickly; the
    deaf clients are disconnected instead of holding their slot forever;
    memory stays bounded."""
    lab = await two_gateways(make_lab, options={"tcp": {"idle_timeout": "20s"}})

    normal = [await lab.client(2) for _ in range(40)]
    slow = [await lab.client(2, read=False, rcvbuf=4096) for _ in range(5)]
    deaf = [await lab.client(2, read=False, rcvbuf=4096) for _ in range(5)]
    a = await lab.client(1)
    await asyncio.sleep(1)

    async def slow_reader(c):
        try:
            while True:
                await c.reader.read(200)
                await asyncio.sleep(1)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass

    async def pinger(c):
        """What ATAK does on a server connection: a ping every few seconds."""
        try:
            while True:
                c.send(PING)
                await c.writer.drain()
                await asyncio.sleep(5)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass

    async def deaf_pinger(c):
        try:
            while True:
                c.send(PING)
                await c.writer.drain()
                await asyncio.sleep(2)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass

    tasks = [asyncio.ensure_future(slow_reader(c)) for c in slow] + [asyncio.ensure_future(deaf_pinger(c)) for c in deaf]
    tasks += [asyncio.ensure_future(pinger(c)) for c in normal + slow + [a]]
    sent, sent_at = set(), {}
    pad = "x" * 2000
    t_end = time.monotonic() + 45
    n = 0
    while time.monotonic() < t_end:
        uid = f"GeoChat.ALPHA.All Chat Rooms.l50-{n}"
        a.send(chat("ALPHA", f"{n} {pad}", msg_id=f"l50-{n}"))
        sent.add(uid)
        sent_at[uid] = time.time()
        a.send(marker(f"L50-MARK-{n}", 38.0, -77.0 + n / 1e4, remarks=pad))
        sent.add(f"L50-MARK-{n}")
        sent_at[f"L50-MARK-{n}"] = time.time()
        for u in range(20):
            a.send(position(f"L50-U{u}", 38.0 + u / 100, -77.0 + n / 1e4))
        n += 1
        await asyncio.sleep(0.5)
    for c in normal:
        await c.wait_all(sent, 120)
    lat = [e.at - sent_at[e.uid] for c in normal for e in c.events if e.uid in sent_at]
    measure("clients50.events_per_client", len(sent))
    measure("clients50.latency_p50_s", round(statistics.median(lat), 2))
    measure("clients50.latency_p95_s", round(sorted(lat)[int(len(lat) * 0.95) - 1], 2))
    assert sorted(lat)[int(len(lat) * 0.95) - 1] < 10, "normal clients were held up by slow ones"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        st = await lab.status(2)
        if len(st["tcp"]["clients"]) <= 45:
            break
        await asyncio.sleep(2)
    clients = (await lab.status(2))["tcp"]["clients"]
    measure("clients50.connected_after_deaf_timeout", len(clients))
    assert len(clients) <= 45, f"the 5 deaf clients still hold their slots: {len(clients)} connected"
    rss = lab.gateways[2].rss_mb()
    measure("clients50.gw2_rss_mb", round(rss, 1))
    assert rss < 400
    for t in tasks:
        t.cancel()
    assert lab.tracebacks() == {}


async def test_floods_keep_memory_and_queues_bounded_and_chat_gets_through(make_lab):
    """A client on site A sends 20,000 position updates for 2,000 units as
    fast as it can, and 20,000 SA datagrams arrive on A's multicast. A's
    queue stays at its limit, memory stays bounded, and a chat sent in the
    middle of the flood still crosses quickly (it has higher priority)."""
    lab = await two_gateways(make_lab, multicast=True)
    a, b = await lab.client(1), await lab.client(2)
    tx = lab.multicast_sender(1)
    await asyncio.sleep(0.5)
    rss0 = lab.gateways[1].rss_mb()
    peak_queue = 0
    t_chat = None
    for n in range(20000):
        a.send(position(f"FLOOD-{n % 2000}", 38.0 + (n % 2000) / 1e4, -77.0, at=time.time()))
        tx.sendto(position(f"MCFLOOD-{n % 2000}", 37.0, -76.0, at=time.time()), ("239.2.3.1", 6969))
        if n % 500 == 0:
            await a.writer.drain()
            st = await lab.status(1)
            peak_queue = max(peak_queue, st["scheduler"]["queued"])
        if n == 10000:
            a.send(chat("ALPHA", "through the flood", msg_id="flood-chat"))
            t_chat = time.monotonic()
    await a.writer.drain()
    await b.wait_for(lambda e: e.uid.endswith(".flood-chat"), 60, "chat sent during the flood")
    measure("flood.chat_latency_s", round(time.monotonic() - t_chat, 1))
    st = await lab.status(1)
    measure("flood.peak_scheduler_queue", peak_queue)
    measure("flood.scheduler", st["scheduler"])
    measure("flood.gw1_rss_mb", f"{rss0:.0f} -> {lab.gateways[1].rss_mb():.0f}")
    assert peak_queue <= 500
    assert lab.gateways[1].rss_mb() < rss0 + 200
    assert all(g.alive() for g in lab.gateways.values()) and lab.tracebacks() == {}


async def test_oversized_messages_and_connection_storms(make_lab):
    lab = await two_gateways(make_lab)
    b = await lab.client(2)
    huge = await lab.client(1)
    big = await lab.client(1)
    await asyncio.sleep(0.5)
    # Past the 512 KB stream limit with no end: the gateway closes that connection.
    huge.send(b'<event version="2.0" uid="HUGE" type="b-m-p-s-m"><detail><remarks>' + b"A" * 700_000)
    await asyncio.wait_for(huge.closed.wait(), 30)
    # Under the stream limit but over max_event_bytes: kept off the mesh, connection stays.
    big.send(marker("BIG", 38.0, -77.0, remarks="B" * 100_000))
    big.send(marker("SMALL-AFTER-BIG", 38.0, -77.0))
    await b.wait_for(lambda e: e.uid == "SMALL-AFTER-BIG", 30)
    assert "BIG" not in b.uids()
    assert (await lab.status(1))["policy"].get("to_mesh.too_large", 0) >= 1

    # 300 connections at once against max_clients 64.
    results = await asyncio.gather(*(lab.client(2) for _ in range(300)), return_exceptions=True)
    opened = [c for c in results if not isinstance(c, BaseException)]
    await asyncio.sleep(2)
    st = await lab.status(2)
    measure("storm.refused", st["tcp"]["refused"])
    assert st["tcp"]["refused"] >= 300 - 64
    assert len(st["tcp"]["clients"]) <= 64
    for c in opened:
        await c.close()
    await asyncio.sleep(2)
    fresh = await lab.client(2)
    a = await lab.client(1)
    await asyncio.sleep(0.5)
    a.send(chat("ALPHA", "after the storm", msg_id="storm"))
    await fresh.wait_for(lambda e: e.uid.endswith(".storm"), 30)
    assert lab.tracebacks() == {}


async def test_soak_memory_and_queues_stay_bounded(make_lab):
    """Steady traffic both ways over a lossy, delayed link for NETSIM_SOAK_S
    seconds. Memory and every queue are sampled; the run fails if memory
    keeps growing after warm-up or a queue grows without bound, or if any
    chat or marker is lost or duplicated."""
    lab = await two_gateways(make_lab)
    lab.impair("loss 2% delay 20ms 10ms")
    a, b = await lab.client(1), await lab.client(2)
    await asyncio.sleep(0.5)
    rnd = random.Random(7)
    to_a, to_b = set(), set()
    samples: list[dict] = []
    t0 = time.monotonic()
    n = 0
    next_sample = t0
    while time.monotonic() - t0 < SOAK_S:
        now = time.time()
        for u in range(20):
            a.send(position(f"SOAK-A{u}", 38 + u / 100 + rnd.random() / 1e4, -77, at=now))
        for u in range(10):
            b.send(position(f"SOAK-B{u}", 39 + u / 100, -78 + rnd.random() / 1e4, at=now))
        if n % 5 == 0:
            a.send(chat("ALPHA", f"soak {n}", msg_id=f"sa{n}"))
            to_b.add(f"GeoChat.ALPHA.All Chat Rooms.sa{n}")
            b.send(chat("BRAVO", f"soak {n}", msg_id=f"sb{n}"))
            to_a.add(f"GeoChat.BRAVO.All Chat Rooms.sb{n}")
        if n % 15 == 0:
            a.send(marker(f"SOAK-MARK-{n}", 38.0, -77.0 + n / 1e5))
            to_b.add(f"SOAK-MARK-{n}")
        if time.monotonic() >= next_sample:
            row = {"t": round(time.monotonic() - t0, 1)}
            for i in (1, 2):
                st = await lab.status(i)
                row[f"gw{i}_rss_mb"] = round(lab.gateways[i].rss_mb(), 1)
                row[f"gw{i}_scheduler_queued"] = st["scheduler"]["queued"]
                row[f"gw{i}_replay_cache"] = st["replay_cache"]
                for k, v in (st.get("caches") or {}).items():
                    row[f"gw{i}_{k}"] = v
                for k, v in (st["mesh"].get("queues") or {}).items():
                    row[f"gw{i}_mesh_{k}"] = v
            samples.append(row)
            next_sample += 10
        n += 1
        # Drop the positions the clients received so the test itself stays small.
        for c in (a, b):
            if len(c.events) > 5000:
                c.events[:] = [e for e in c.events if not e.uid.startswith("SOAK-")or e.uid.startswith("SOAK-MARK")]
        await asyncio.sleep(1)
    await b.wait_all(to_b, 120)
    await a.wait_all(to_a, 120)
    dups = {u: c.count(u) for c, uids in ((a, to_a), (b, to_b)) for u in uids if c.count(u) != 1}
    assert not dups, f"delivered more than once: {dups}"
    out = os.environ.get("NETSIM_SOAK_CSV")
    if out:
        with open(out, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=sorted({k for r in samples for k in r}))
            w.writeheader()
            w.writerows(samples)
    measure("soak.duration_s", round(time.monotonic() - t0))
    measure("soak.samples", len(samples))
    warm = samples[len(samples) // 4]
    last = samples[-1]
    for i in (1, 2):
        rss_warm, rss_last = warm[f"gw{i}_rss_mb"], last[f"gw{i}_rss_mb"]
        peak = max(r[f"gw{i}_rss_mb"] for r in samples)
        measure(f"soak.gw{i}_rss_mb", f"warm {rss_warm} last {rss_last} peak {peak}")
        assert rss_last <= rss_warm + max(25.0, rss_warm * 0.15), f"gateway {i} memory kept growing"
        for key in [k for k in last if k.startswith(f"gw{i}_") and "rss" not in k]:
            values = [r.get(key, 0) for r in samples]
            measure(f"soak.{key}", f"max {max(values)} last {values[-1]}")
            if "queued" in key:
                assert max(values) <= 500
    assert all(g.alive() for g in lab.gateways.values()) and lab.tracebacks() == {}
