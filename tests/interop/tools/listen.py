# SPDX-License-Identifier: AGPL-3.0-only
"""Record every CoT event a TAK client would see, one JSON line each.

  listen.py MODE TARGET OUT [--local-addr IP] [--tls-cert ...]

MODE:
  mcast      PyTAK multicast reader on TARGET (group:port)
  tcp        PyTAK TCP reader (XML stream) on TARGET (host:port)
  tls        PyTAK TLS reader on TARGET, with a client certificate
  tcp-proto  negotiates TAK Protocol Version 1 on TARGET the way ATAK does
             with TAK Server (t-x-takp-v / -q / -r), then reads protobuf
             frames and decodes them with takproto
"""

import argparse
import asyncio
import json
import socket
import ssl
import sys
import time
import xml.etree.ElementTree as ET

import pytak
import takproto
from common import pytak_config
from takproto.proto import TakMessage


def record_xml(out, data: bytes, kind: str) -> None:
    try:
        root = ET.fromstring(data[data.find(b"<event"):])
    except ET.ParseError:
        return
    if (root.get("type") or "").startswith("t-x-"):
        return  # protocol control and pings
    detail = root.find("detail")
    remarks = root.find("detail/remarks")
    flow = root.find("detail/_flow-tags_")
    out.write(json.dumps({
        "at": time.time(), "kind": kind, "uid": root.get("uid"), "type": root.get("type"),
        "time": root.get("time"), "stale": root.get("stale"),
        "remarks": remarks.text if remarks is not None else None,
        "flow_tagged": flow is not None and any(k.startswith("opTak") for k in flow.attrib),
        "detail_tags": [c.tag for c in detail] if detail is not None else [],
    }) + "\n")
    out.flush()


def record_proto(out, msg: TakMessage, kind: str) -> None:
    ev = msg.cotEvent
    out.write(json.dumps({
        "at": time.time(), "kind": kind, "uid": ev.uid, "type": ev.type, "time_ms": ev.sendTime,
        "stale_ms": ev.staleTime, "callsign": ev.detail.contact.callsign,
        "xml_detail": ev.detail.xmlDetail, "flow_tagged": "opTak" in ev.detail.xmlDetail,
    }) + "\n")
    out.flush()


async def pytak_reader(mode: str, target: str, out, a) -> None:
    scheme = {"mcast": "udp+ro", "tcp": "tcp", "tls": "tls"}[mode]
    extra = {"TAK_PROTO": "1"}  # PyTAK then decodes either form with takproto
    if a.local_addr:
        extra["PYTAK_MULTICAST_LOCAL_ADDR"] = a.local_addr
    if a.tls_cert:
        extra.update(PYTAK_TLS_CLIENT_CERT=a.tls_cert, PYTAK_TLS_CLIENT_KEY=a.tls_key, PYTAK_TLS_CLIENT_CAFILE=a.tls_ca)
    cfg = pytak_config(f"{scheme}://{target}", **extra)
    reader, writer = await pytak.protocol_factory(cfg)
    if mode == "tls" and a.sa_uid:
        # taky learns who a client is from its first position report.
        from common import retimed
        writer.write(retimed("pli-atak.xml", uid=a.sa_uid, stale_offset=3600))
        await writer.drain()
    while True:
        if hasattr(reader, "recv"):
            data, _ = await reader.recv()
            if data[:1] == b"\xbf":
                msg = takproto.parse_proto(bytearray(data))
                if msg is not None and msg != -1 and msg.cotEvent.uid:
                    record_proto(out, msg, "mesh-proto")
                continue
            record_xml(out, data, "mcast-xml")
        else:
            data = await reader.readuntil(b"</event>")
            record_xml(out, data, f"{mode}-xml")


def _varint(buf: bytes, pos: int):
    result = shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
    return None, pos


async def proto_stream(target: str, out) -> None:
    host, port = target.rsplit(":", 1)
    reader, writer = await asyncio.open_connection(host, int(port))
    buf = b""
    negotiated = False
    while not negotiated:
        buf += await reader.read(65536)
        while b"</event>" in buf:
            end = buf.index(b"</event>") + 8
            ev = ET.fromstring(buf[buf.find(b"<event"):end])
            buf = buf[end:]
            if ev.get("type") == "t-x-takp-v":
                now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
                stale = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 60))
                writer.write(
                    f'<event version="2.0" uid="iop-proto-client" type="t-x-takp-q" time="{now}" start="{now}" '
                    f'stale="{stale}" how="m-g"><point lat="0" lon="0" hae="0" ce="9999999" le="9999999"/>'
                    '<detail><TakControl><TakRequest version="1"/></TakControl></detail></event>'.encode())
                await writer.drain()
            elif ev.get("type") == "t-x-takp-r":
                resp = ev.find("detail/TakControl/TakResponse")
                assert resp is not None and resp.get("status") == "true", "server refused version 1"
                negotiated = True
                print("negotiated TAK protocol version 1", file=sys.stderr, flush=True)
                break
    while True:
        while True:
            if len(buf) < 2:
                break
            assert buf[0] == 0xBF, f"expected a protobuf frame, got {buf[:16]!r}"
            length, pos = _varint(buf, 1)
            if length is None or len(buf) < pos + length:
                break
            msg = TakMessage()
            msg.ParseFromString(buf[pos:pos + length])
            buf = buf[pos + length:]
            if msg.cotEvent.uid and not msg.cotEvent.type.startswith("t-x-"):
                record_proto(out, msg, "tcp-proto")
        data = await reader.read(65536)
        if not data:
            return
        buf += data


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["mcast", "tcp", "tls", "tcp-proto"])
    ap.add_argument("target")
    ap.add_argument("out")
    ap.add_argument("--local-addr")
    ap.add_argument("--tls-cert")
    ap.add_argument("--tls-key")
    ap.add_argument("--tls-ca")
    ap.add_argument("--sa-uid")
    a = ap.parse_args()
    with open(a.out, "a") as out:
        for _attempt in range(60):
            try:
                if a.mode == "tcp-proto":
                    await proto_stream(a.target, out)
                else:
                    await pytak_reader(a.mode, a.target, out, a)
            except (OSError, asyncio.IncompleteReadError, ssl.SSLError, socket.gaierror) as exc:
                print(f"listener {a.mode} {a.target}: {exc}; retrying", file=sys.stderr, flush=True)
                await asyncio.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
