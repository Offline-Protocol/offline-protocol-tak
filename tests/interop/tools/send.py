# SPDX-License-Identifier: AGPL-3.0-only
"""Send one CoT vector with PyTAK.

  send.py URL VECTOR [--uid U] [--proto] [--repeat N] [--stale-offset S]
          [--type T] [--local-addr IP] [--tls-cert C --tls-key K --tls-ca CA]

URL is a PyTAK COT_URL: udp://239.2.3.1:6969 (multicast), tcp://host:8087,
tls://host:8089. --proto sets TAK_PROTO=1, so PyTAK converts the XML to TAK
Protocol Version 1 with takproto (mesh framing on multicast, stream on TCP).
"""

import argparse
import asyncio
import datetime as dt
import sys

import pytak
from common import pytak_config, retimed


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("vector")
    ap.add_argument("--uid")
    ap.add_argument("--type")
    ap.add_argument("--proto", action="store_true")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--stale-offset", type=float)
    ap.add_argument("--local-addr")
    ap.add_argument("--tls-cert")
    ap.add_argument("--tls-key")
    ap.add_argument("--tls-ca")
    ap.add_argument("--sa-first", help="send a position with this uid first (servers learn the user)")
    ap.add_argument("--linger", type=float, default=1.0)
    ap.add_argument("--at", help="event time (ISO 8601) instead of now, to send the same event twice")
    a = ap.parse_args()
    extra = {}
    if a.proto:
        extra["TAK_PROTO"] = "1"
    if a.local_addr:
        extra["PYTAK_MULTICAST_LOCAL_ADDR"] = a.local_addr
    if a.tls_cert:
        extra.update(PYTAK_TLS_CLIENT_CERT=a.tls_cert, PYTAK_TLS_CLIENT_KEY=a.tls_key, PYTAK_TLS_CLIENT_CAFILE=a.tls_ca)
    cfg = pytak_config(a.url, **extra)
    reader, writer = await pytak.protocol_factory(cfg)
    worker = pytak.TXWorker(asyncio.Queue(), cfg, writer)
    # One time for every repeat, so the repeats are the same event.
    when = dt.datetime.fromisoformat(a.at) if a.at else dt.datetime.now(dt.UTC)
    if a.sa_first:
        await worker.send_data(retimed("pli-atak.xml", uid=a.sa_first))
        await asyncio.sleep(0.5)
    data = retimed(a.vector, uid=a.uid, stale_offset=a.stale_offset, etype=a.type, at=when)
    for _ in range(a.repeat):
        await worker.send_data(data)
        await asyncio.sleep(0.2)
    await asyncio.sleep(a.linger)
    print(f"sent {a.vector} x{a.repeat} to {a.url}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
