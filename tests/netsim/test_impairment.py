# SPDX-License-Identifier: AGPL-3.0-only
"""Two gateway processes over a mesh link impaired with tc netem: packet
loss of 5, 20 and 50 percent, 300 ms delay with jitter, reordering and
duplication. The impairment is on from before the gateways start, so
finding each other happens over the bad link too.

For each profile: every chat and marker sent on either side arrives on the
other exactly once; a moving unit's position never goes backwards in time
on the far side and its newest position arrives (at 50 % loss it may
expire in transit first, so there it is measured); both gateways stay up,
log no traceback, and stay under a memory bound.

``NETSIM_PROFILE`` picks one profile (CI runs each as its own job).
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time

import pytest
from netlab import chat, marker, measure, position

PROFILES = {
    "clean": ("", 60),
    "loss5": ("loss 5%", 90),
    "loss20": ("loss 20%", 180),
    # 50 % each way: an attempt and its acknowledgement both get through a
    # quarter of the time. The SDK waits 10 s for an acknowledgement and
    # backs off 1, 2, 4 ... up to 300 s between retries (its defaults), and
    # TCP backs off underneath, so about 1 message in 20 needs more than 10
    # attempts and the retry schedule alone runs past 400 s. What this
    # profile checks is that nothing is lost or duplicated; how long the
    # slowest message took is measured (loss50.all_arrived_s).
    "loss50": ("loss 50%", 900),
    "delay300": ("delay 300ms 100ms distribution normal", 120),
    "reorder": ("delay 40ms reorder 25% 50%", 90),
    "duplicate": ("duplicate 20%", 90),
}
#: Profiles where a position may expire before it gets through.
POSITIONS_MAY_EXPIRE = {"loss50"}
SELECTED = [p for p in os.environ.get("NETSIM_PROFILE", ",".join(PROFILES)).split(",") if p]
RSS_LIMIT_MB = 300


@pytest.mark.parametrize("profile", SELECTED)
async def test_delivery_over_an_impaired_link(make_lab, profile):
    netem, budget = PROFILES[profile]
    lab = make_lab(2)
    lab.impair(netem)
    for i in (1, 2):
        lab.add_gateway(i)
        lab.start(i)
    for i in (1, 2):
        await lab.wait_ready(i)
    t0 = time.monotonic()
    await lab.wait_peers(1, [2], timeout=budget)
    await lab.wait_peers(2, [1], timeout=budget)
    measure(f"{profile}.peers_proved_s", round(time.monotonic() - t0, 1))

    a = await lab.client(1)
    b = await lab.client(2)
    await asyncio.sleep(0.5)

    sent_at: dict[str, float] = {}
    a_to_b: set[str] = set()
    b_to_a: set[str] = set()
    mover_times: list[float] = []
    start = time.time()
    for n in range(30):
        uid_c = f"GeoChat.ALPHA.All Chat Rooms.{profile}-a{n}"
        a.send(chat("ALPHA", f"message {n} from A", msg_id=f"{profile}-a{n}"))
        sent_at[uid_c] = time.time()
        a_to_b.add(uid_c)
        if n < 20:
            uid_m = f"MARK-{profile}-{n}"
            a.send(marker(uid_m, 38.0 + n / 1000, -77.0))
            sent_at[uid_m] = time.time()
            a_to_b.add(uid_m)
        if n < 10:
            uid_b = f"GeoChat.BRAVO.All Chat Rooms.{profile}-b{n}"
            b.send(chat("BRAVO", f"message {n} from B", msg_id=f"{profile}-b{n}"))
            sent_at[uid_b] = time.time()
            b_to_a.add(uid_b)
        t = start + n
        a.send(position("MOVER", 38.5 + n / 10000, -77.1, at=t))
        mover_times.append(t)
        await asyncio.sleep(0.25)

    took_b = await b.wait_all(a_to_b, budget)
    took_a = await a.wait_all(b_to_a, budget)
    newest = mover_times[-1]
    if profile in POSITIONS_MAY_EXPIRE:
        # The newest position has 2 minutes to live (the positions rule's
        # max_age). At 50 % loss each way the SDK gets about six attempts in
        # that time, each through a quarter of the time, so roughly one run
        # in five it expires first. Measured, not asserted; that positions
        # never go backwards is still asserted below.
        got = any(e.uid == "MOVER" and abs(e.time - newest) < 0.01 for e in b.events)
        measure(f"{profile}.newest_position_arrived", "yes" if got else "no (expired in transit)")
    else:
        await b.wait_for(lambda e: e.uid == "MOVER" and abs(e.time - newest) < 0.01, budget, "newest MOVER position")
    await asyncio.sleep(3)  # let any late duplicate show itself

    dups = {u: b.count(u) for u in a_to_b if b.count(u) != 1} | {u: a.count(u) for u in b_to_a if a.count(u) != 1}
    assert not dups, f"delivered more than once: {dups}"
    seen_mover = [e.time for e in b.events if e.uid == "MOVER"]
    assert seen_mover == sorted(seen_mover), f"position went backwards: {seen_mover}"
    assert b.bad == 0 and a.bad == 0, "a client received malformed XML"

    latencies = [e.at - sent_at[e.uid] for e in b.events + a.events if e.uid in sent_at]
    chats_b = [e.uid for e in b.events if e.uid in a_to_b and e.uid.startswith("GeoChat")]
    order = [int(u.rsplit("-a", 1)[1]) for u in chats_b]
    inversions = sum(1 for x, y in zip(order, order[1:], strict=False) if y < x)
    measure(f"{profile}.all_arrived_s", round(max(took_a, took_b), 1))
    measure(f"{profile}.latency_p50_s", round(statistics.median(latencies), 2))
    measure(f"{profile}.latency_p95_s", round(sorted(latencies)[int(len(latencies) * 0.95) - 1], 2))
    measure(f"{profile}.latency_max_s", round(max(latencies), 2))
    measure(f"{profile}.chat_order_inversions", inversions)
    measure(f"{profile}.mover_updates_seen", len(seen_mover))
    for i in (1, 2):
        gw = lab.gateways[i]
        assert gw.alive(), f"gateway {i} died"
        rss = gw.rss_mb()
        measure(f"{profile}.gw{i}_rss_mb", round(rss, 1))
        assert rss < RSS_LIMIT_MB
        st = await lab.status(i)
        measure(f"{profile}.gw{i}_mesh_stats", st["mesh"]["stats"])
    assert lab.tracebacks() == {}
    await a.close()
    await b.close()
