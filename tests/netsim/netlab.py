# SPDX-License-Identifier: AGPL-3.0-only
"""A network lab built from Linux network namespaces, for running real
gateway processes over links that lose, delay, reorder and duplicate
packets (tc netem), go dark, and come back.

Topology for N sites::

    ot-lan<i>  10.<i>.0.2  --veth--  10.<i>.0.1  ot-gw<i>  10.9<s>.0.<i>  --veth--  bridge br<s> (ot-wire)

* ``ot-gw<i>`` runs gateway i. Its TAK side faces ``ot-lan<i>``, where the
  test's TAK clients, multicast senders and listeners live.
* Gateways meet only on mesh segments: a bridge in ``ot-wire`` per segment.
  A gateway on two segments has two mesh interfaces, and nothing routes
  between them, so gateways on different segments can only reach each
  other through the Offline Protocol mesh (the SDK relays).
* netem is applied on each gateway's mesh interface (egress), so every
  packet between two gateways is impaired once in each direction.

The test process must run as root (it creates namespaces and enters them
with ``setns`` to open sockets on the TAK side of a site).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PREFIX = "ot-"
GATEWAY_BIN = os.environ.get("NETSIM_GATEWAY", shutil.which("op-tak-gateway") or "op-tak-gateway")
FAKETIME_LIB = os.environ.get("NETSIM_FAKETIME_LIB", "")


def measure(name: str, value: Any) -> None:
    """A measured number; CI collects these lines into the job summary."""
    print(f"MEASURE {name} = {value}", flush=True)


def sh(*cmd: str, check: bool = True, ns: str | None = None, timeout: float = 30) -> subprocess.CompletedProcess:
    full = (["ip", "netns", "exec", ns] if ns else []) + list(cmd)
    result = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(full)} failed: {result.stderr.strip()}")
    return result


def cleanup_namespaces() -> None:
    for line in sh("ip", "netns", "list", check=False).stdout.splitlines():
        name = line.split()[0] if line.strip() else ""
        if name.startswith(PREFIX):
            sh("ip", "netns", "pids", name, check=False)
            for pid in sh("ip", "netns", "pids", name, check=False).stdout.split():
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.kill(int(pid), signal.SIGKILL)
            sh("ip", "netns", "del", name, check=False)


@contextlib.contextmanager
def in_netns(name: str) -> Iterator[None]:
    """Run the body with this thread inside a namespace (sockets made here
    stay there)."""
    target = os.open(f"/var/run/netns/{name}", os.O_RDONLY)
    home = os.open("/proc/thread-self/ns/net", os.O_RDONLY)
    try:
        os.setns(target, os.CLONE_NEWNET)
        yield
    finally:
        os.setns(home, os.CLONE_NEWNET)
        os.close(target)
        os.close(home)


# -- CoT, written and read without the gateway's own code ----------------------


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def parse_iso(s: str) -> float:
    import datetime as dt

    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def position(uid: str, lat: float, lon: float, *, at: float | None = None, stale_s: float = 120,
             callsign: str | None = None) -> bytes:
    t = time.time() if at is None else at
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><event version="2.0" uid="{uid}" '
        f'type="a-f-G-U-C" time="{iso(t)}" start="{iso(t)}" stale="{iso(t + stale_s)}" how="m-g">'
        f'<point lat="{lat:.7f}" lon="{lon:.7f}" hae="10.0" ce="9.9" le="9999999.0"/>'
        f'<detail><contact callsign="{callsign or uid}" endpoint="*:-1:stcp"/><__group name="Cyan" role="Team Member"/>'
        f'<track course="90.0" speed="1.5"/></detail></event>'
    ).encode()


def chat(sender: str, text: str, *, msg_id: str | None = None, at: float | None = None) -> bytes:
    t = time.time() if at is None else at
    mid = msg_id or secrets.token_hex(8)
    uid = f"GeoChat.{sender}.All Chat Rooms.{mid}"
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><event version="2.0" uid="{uid}" type="b-t-f" '
        f'time="{iso(t)}" start="{iso(t)}" stale="{iso(t + 86400)}" how="h-g-i-g-o">'
        f'<point lat="0.0" lon="0.0" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        f'<detail><__chat parent="RootContactGroup" groupOwner="false" messageId="{mid}" chatroom="All Chat Rooms" '
        f'id="All Chat Rooms" senderCallsign="{sender}"><chatgrp uid0="{sender}" uid1="All Chat Rooms" '
        f'id="All Chat Rooms"/></__chat><link uid="{sender}" type="a-f-G-U-C" relation="p-p"/>'
        f'<remarks source="BAO.F.ATAK.{sender}" to="All Chat Rooms" time="{iso(t)}">{text}</remarks></detail></event>'
    ).encode()


def marker(uid: str, lat: float, lon: float, *, at: float | None = None, remarks: str = "") -> bytes:
    t = time.time() if at is None else at
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><event version="2.0" uid="{uid}" type="b-m-p-s-m" '
        f'time="{iso(t)}" start="{iso(t)}" stale="{iso(t + 86400)}" how="h-g-i-g-o">'
        f'<point lat="{lat:.7f}" lon="{lon:.7f}" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        f'<detail><contact callsign="{uid}"/><usericon iconsetpath="COT_MAPPING_SPOTMAP/b-m-p-s-m/-1"/>'
        f'<remarks>{remarks}</remarks></detail></event>'
    ).encode()


@dataclass
class Seen:
    uid: str
    type: str
    time: float
    stale: float
    lat: float
    remarks: str | None
    at: float
    raw: bytes = b""


def read_event(raw: bytes) -> Seen | None:
    start = raw.find(b"<event")
    if start < 0:
        return None
    root = ET.fromstring(raw[start:])
    point = root.find("point")
    remarks = root.find("detail/remarks")
    return Seen(
        uid=root.get("uid", ""), type=root.get("type", ""), time=parse_iso(root.get("time")),
        stale=parse_iso(root.get("stale")), lat=float(point.get("lat")) if point is not None else 0.0,
        remarks=remarks.text if remarks is not None else None, at=time.time(), raw=raw,
    )


def ping_event(uid: str) -> bytes:
    """The keepalive ATAK sends on a streaming connection about every 15 s."""
    t = time.time()
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><event version="2.0" uid="{uid}-ping" '
        f'type="t-x-c-t" time="{iso(t)}" start="{iso(t)}" stale="{iso(t + 20)}" how="h-g-i-g-o">'
        f'<point lat="0.0" lon="0.0" hae="9999999.0" ce="9999999.0" le="9999999.0"/><detail/></event>'
    ).encode()


class TakClient:
    """A TAK client on a site's LAN: a streaming XML connection to the gateway.

    Like ATAK, it sends a ping every ``ping_s`` seconds, so a client that only
    listens is not closed by the gateway's idle timeout. ``ping_s=0`` makes
    a client that never sends anything on its own."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, read: bool = True,
                 ping_s: float = 15.0) -> None:
        self.reader = reader
        self.writer = writer
        self.events: list[Seen] = []
        self.bad = 0
        self.closed = asyncio.Event()
        self._task = asyncio.ensure_future(self._read()) if read else None
        self._uid = f"NETSIM-{secrets.token_hex(4)}"
        self._ping = asyncio.ensure_future(self._pinger(ping_s)) if ping_s > 0 else None

    async def _pinger(self, every: float) -> None:
        with contextlib.suppress(ConnectionError, OSError, RuntimeError):
            while not self.closed.is_set():
                await asyncio.sleep(every)
                self.writer.write(ping_event(self._uid))

    async def _read(self) -> None:
        buf = b""
        try:
            while True:
                data = await self.reader.read(65536)
                if not data:
                    break
                buf += data
                while True:
                    end = buf.find(b"</event>")
                    if end < 0:
                        break
                    raw, buf = buf[: end + 8], buf[end + 8 :]
                    try:
                        seen = read_event(raw)
                    except (ET.ParseError, ValueError, TypeError):
                        self.bad += 1
                        continue
                    if seen is not None and not seen.type.startswith("t-x-"):
                        self.events.append(seen)
        except (ConnectionError, OSError):
            pass
        finally:
            self.closed.set()

    def send(self, data: bytes) -> None:
        self.writer.write(data)

    def uids(self) -> list[str]:
        return [e.uid for e in self.events]

    def count(self, uid: str) -> int:
        return sum(1 for e in self.events if e.uid == uid)

    async def wait_for(self, pred, timeout: float, what: str = "event") -> Seen:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for e in self.events:
                if pred(e):
                    return e
            await asyncio.sleep(0.1)
        raise AssertionError(f"no {what} within {timeout:.0f} s; got {self.uids()[-15:]}")

    async def wait_all(self, uids: set[str], timeout: float) -> float:
        """Wait until every uid has arrived; returns the seconds it took."""
        t0 = time.monotonic()
        deadline = t0 + timeout
        while time.monotonic() < deadline:
            if uids <= set(self.uids()):
                return time.monotonic() - t0
            await asyncio.sleep(0.1)
        missing = sorted(uids - set(self.uids()))
        raise AssertionError(f"{len(missing)} of {len(uids)} never arrived within {timeout:.0f} s: {missing[:10]}")

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.close()
        for task in (self._task, self._ping):
            if task is not None:
                task.cancel()


# -- the lab -------------------------------------------------------------------


@dataclass
class Gateway:
    site: int
    state: Path
    config: Path
    log: Path
    key: str
    env: dict[str, str] = field(default_factory=dict)
    proc: subprocess.Popen | None = None
    starts: int = 0
    options: dict[str, dict[str, Any]] = field(default_factory=dict)
    multicast: bool = False

    @property
    def pid(self) -> int:
        assert self.proc is not None
        return self.proc.pid

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def rss_mb(self) -> float:
        with open(f"/proc/{self.pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
        return 0.0

    def log_text(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""


class Lab:
    def __init__(self, root: Path, sites: int, segments: list[list[int]] | None = None) -> None:
        self.root = root
        self.sites = list(range(1, sites + 1))
        #: Mesh segments: lists of sites sharing one bridge. Default: all on one.
        self.segments = segments or [self.sites]
        self.gateways: dict[int, Gateway] = {}
        self.taky: subprocess.Popen | None = None

    # -- topology ----------------------------------------------------------

    def build(self) -> Lab:
        cleanup_namespaces()
        sh("ip", "netns", "add", f"{PREFIX}wire")
        sh("ip", "link", "set", "lo", "up", ns=f"{PREFIX}wire")
        for i in self.sites:
            gw, lan = f"{PREFIX}gw{i}", f"{PREFIX}lan{i}"
            sh("ip", "netns", "add", gw)
            sh("ip", "netns", "add", lan)
            sh("ip", "link", "add", f"t{i}g", "type", "veth", "peer", "name", f"t{i}l")
            sh("ip", "link", "set", f"t{i}g", "netns", gw)
            sh("ip", "link", "set", f"t{i}l", "netns", lan)
            for ns, dev, addr in ((gw, f"t{i}g", f"10.{i}.0.1/24"), (lan, f"t{i}l", f"10.{i}.0.2/24")):
                sh("ip", "link", "set", "lo", "up", ns=ns)
                sh("ip", "addr", "add", addr, "dev", dev, ns=ns)
                sh("ip", "link", "set", dev, "up", ns=ns)
                sh("ip", "route", "add", "224.0.0.0/4", "dev", dev, ns=ns)
        for s, members in enumerate(self.segments, start=1):
            br = f"br{s}"
            sh("ip", "link", "add", br, "type", "bridge", ns=f"{PREFIX}wire")
            sh("ip", "link", "set", br, "up", ns=f"{PREFIX}wire")
            for i in members:
                g, w = f"m{s}x{i}g", f"m{s}x{i}w"
                sh("ip", "link", "add", g, "type", "veth", "peer", "name", w)
                sh("ip", "link", "set", g, "netns", f"{PREFIX}gw{i}")
                sh("ip", "link", "set", w, "netns", f"{PREFIX}wire")
                sh("ip", "addr", "add", f"10.9{s}.0.{i}/24", "dev", g, ns=f"{PREFIX}gw{i}")
                sh("ip", "link", "set", g, "up", ns=f"{PREFIX}gw{i}")
                sh("ip", "link", "set", w, "master", br, ns=f"{PREFIX}wire")
                sh("ip", "link", "set", w, "up", ns=f"{PREFIX}wire")
        return self

    def mesh_ifaces(self, site: int) -> list[str]:
        return [f"m{s}x{site}g" for s, members in enumerate(self.segments, start=1) if site in members]

    def mesh_ip(self, site: int, segment: int) -> str:
        return f"10.9{segment}.0.{site}"

    def impair(self, netem: str, sites: list[int] | None = None) -> None:
        """Apply a netem spec (e.g. "loss 20%", "delay 300ms 100ms") to the mesh
        interfaces of these sites (default all). An empty spec clears it."""
        for i in sites or self.sites:
            for dev in self.mesh_ifaces(i):
                if netem:
                    sh("tc", "qdisc", "replace", "dev", dev, "root", "netem", *netem.split(), ns=f"{PREFIX}gw{i}")
                else:
                    sh("tc", "qdisc", "del", "dev", dev, "root", check=False, ns=f"{PREFIX}gw{i}")

    # -- gateways ----------------------------------------------------------

    def config_text(self, site: int, options: dict[str, dict[str, Any]] | None = None, multicast: bool = False,
                    peers: list[str] | None = None) -> str:
        if peers is None:
            peers = []
            for s, members in enumerate(self.segments, start=1):
                if site in members:
                    peers += [f"{self.mesh_ip(j, s)}:7878" for j in members if j < site]
        sections: dict[str, dict[str, Any]] = {
            "gateway": {"name": f"gw{site}", "callsign": f"GW-{site}", "state_dir": f"{self.root}/gw{site}/state",
                        "status_listen": f"10.{site}.0.1:8088", "log_level": "info"},
            "mesh": {"listen": "0.0.0.0:7878", "peers": peers, "lan_discovery": False},
            "multicast": {"enabled": True, "interface": f"10.{site}.0.1"} if multicast else {"enabled": False},
            "tcp": {"listen": "0.0.0.0:8087"},
        }
        for name, values in (options or {}).items():
            sections.setdefault(name, {}).update(values)
        out = []
        for name, values in sections.items():
            out.append(f"[{name}]")
            out += [f"{k} = {json.dumps(v)}" for k, v in values.items()]
            out.append("")
        return "\n".join(out)

    def add_gateway(self, site: int, *, options: dict[str, dict[str, Any]] | None = None, multicast: bool = False,
                    peers: list[str] | None = None, env: dict[str, str] | None = None) -> Gateway:
        d = self.root / f"gw{site}"
        d.mkdir(parents=True, exist_ok=True)
        cfg = d / "gateway.toml"
        cfg.write_text(self.config_text(site, options, multicast, peers))
        gw = Gateway(site, d / "state", cfg, d / "gateway.log", secrets.token_hex(32), env or {})
        gw.options = options or {}
        gw.multicast = multicast
        self.gateways[site] = gw
        return gw

    def reconfigure(self, site: int, options: dict[str, dict[str, Any]] | None = None,
                    multicast: bool | None = None) -> None:
        """Rewrite a gateway's configuration (takes effect at its next start)."""
        gw = self.gateways[site]
        for name, values in (options or {}).items():
            gw.options.setdefault(name, {}).update(values)
        if multicast is not None:
            gw.multicast = multicast
        gw.config.write_text(self.config_text(site, gw.options, gw.multicast))

    def start(self, site: int, env: dict[str, str] | None = None) -> Gateway:
        gw = self.gateways[site]
        if env is not None:
            gw.env = env
        environment = {"PATH": os.environ.get("PATH", ""), "OP_TAK_STORE_KEY": gw.key, **gw.env}
        cmd = ["ip", "netns", "exec", f"{PREFIX}gw{site}", "env", "-i"]
        cmd += [f"{k}={v}" for k, v in environment.items()]
        cmd += [GATEWAY_BIN, "run", "-c", str(gw.config)]
        log = gw.log.open("a")
        log.write(f"\n===== start {gw.starts + 1} at {time.time():.3f}\n")
        log.flush()
        gw.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        gw.starts += 1
        return gw

    def kill(self, site: int, sig: int = signal.SIGKILL, wait: float = 20) -> None:
        gw = self.gateways[site]
        if gw.proc is None or gw.proc.poll() is not None:
            return
        gw.proc.send_signal(sig)
        try:
            gw.proc.wait(wait)
        except subprocess.TimeoutExpired:
            gw.proc.kill()
            gw.proc.wait(5)
            raise AssertionError(f"gateway {site} did not stop within {wait} s of signal {sig}") from None

    async def wait_ready(self, site: int, timeout: float = 60) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            gw = self.gateways[site]
            if not gw.alive():
                raise AssertionError(f"gateway {site} exited:\n{gw.log_text()[-3000:]}")
            try:
                return await self.status(site)
            except (TimeoutError, OSError, ValueError) as exc:
                last = exc
                await asyncio.sleep(0.25)
        raise AssertionError(f"gateway {site} not ready: {last}\n{self.gateways[site].log_text()[-3000:]}")

    async def wait_peers(self, site: int, others: list[int], timeout: float = 60) -> None:
        """Until gateway ``site`` has every other gateway as a proved peer."""
        want = set()
        for o in others:
            want.add((await self.status(o))["mesh"]["address"])
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = await self.status(site)
            proved = {g["address"] for g in st["mesh"]["gateways"] if g["proved"]}
            if want <= proved:
                return
            await asyncio.sleep(0.5)
        raise AssertionError(f"gateway {site} never proved {others}: {st['mesh']['gateways']}")

    # -- TAK side of a site ------------------------------------------------

    async def status(self, site: int, timeout: float = 5) -> dict[str, Any]:
        with in_netns(f"{PREFIX}lan{site}"):
            sock = socket.socket()
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(loop.sock_connect(sock, (f"10.{site}.0.1", 8088)), timeout)
            await loop.sock_sendall(sock, b"GET /status HTTP/1.0\r\n\r\n")
            data = b""
            while True:
                chunk = await asyncio.wait_for(loop.sock_recv(sock, 65536), timeout)
                if not chunk:
                    break
                data += chunk
        finally:
            sock.close()
        return json.loads(data.split(b"\r\n\r\n", 1)[1])

    async def client(self, site: int, *, read: bool = True, rcvbuf: int | None = None,
                     port: int = 8087, ping_s: float = 15.0) -> TakClient:
        with in_netns(f"{PREFIX}lan{site}"):
            sock = socket.socket()
        if rcvbuf:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        sock.setblocking(False)
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (f"10.{site}.0.1", port)), 10)
        reader, writer = await asyncio.open_connection(sock=sock)
        return TakClient(reader, writer, read=read, ping_s=ping_s)

    def multicast_sender(self, site: int) -> socket.socket:
        with in_netns(f"{PREFIX}lan{site}"):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(f"10.{site}.0.2"))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        return s

    def multicast_listener(self, site: int, group: str, port: int) -> socket.socket:
        with in_netns(f"{PREFIX}lan{site}"):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", port))
        mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton(f"10.{site}.0.2"))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.setblocking(False)
        return s

    def status_blocking(self, site: int, timeout: float = 3) -> dict[str, Any] | str:
        """/status without an event loop, for failure reports."""
        try:
            with in_netns(f"{PREFIX}lan{site}"):
                sock = socket.create_connection((f"10.{site}.0.1", 8088), timeout=timeout)
            with sock:
                sock.sendall(b"GET /status HTTP/1.0\r\n\r\n")
                data = b""
                while chunk := sock.recv(65536):
                    data += chunk
            return json.loads(data.split(b"\r\n\r\n", 1)[1])
        except Exception as exc:  # a dead gateway, mostly
            return f"no status: {type(exc).__name__}: {exc}"

    # -- teardown and checks -----------------------------------------------

    def logs(self, site: int) -> str:
        return self.gateways[site].log_text()

    def tracebacks(self) -> dict[int, str]:
        return {i: g.log_text() for i, g in self.gateways.items() if "Traceback" in g.log_text()}

    def teardown(self) -> None:
        for i in list(self.gateways):
            with contextlib.suppress(Exception):
                self.kill(i, signal.SIGKILL, wait=10)
        if self.taky is not None and self.taky.poll() is None:
            self.taky.kill()
        cleanup_namespaces()


def faketime_env(spec: str, control: Path | None = None) -> dict[str, str]:
    """Environment that runs a gateway on a skewed wall clock (libfaketime).

    ``spec`` is a libfaketime offset such as "+90s" or "-10m". With
    ``control``, the offset is read from that file on every call, so a test
    can move the clock while the gateway runs. The monotonic clock is left
    alone, as a real wall-clock step leaves it."""
    if not FAKETIME_LIB:
        raise RuntimeError("NETSIM_FAKETIME_LIB is not set")
    env = {"LD_PRELOAD": FAKETIME_LIB, "FAKETIME_DONT_FAKE_MONOTONIC": "1", "FAKETIME_DONT_RESET": "1"}
    if control is not None:
        control.write_text(spec + "\n")
        env.update({"FAKETIME_TIMESTAMP_FILE": str(control), "FAKETIME_NO_CACHE": "1"})
    else:
        env["FAKETIME"] = spec
    return env
