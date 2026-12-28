# SPDX-License-Identifier: AGPL-3.0-only
"""The TAK side: SA multicast, the local streaming endpoint stock TAK clients
connect to, and the optional upstream TAK Server link."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import socket
import ssl
import struct
import tempfile
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import codec
from .config import MulticastSection, ServerSection, TlsListenSection, host_port
from .cot import CotEvent
from .framing import FramingError, StreamDecoder

logger = logging.getLogger("op_tak.tak")

#: (event, source name, connection or None)
OnLocal = Callable[[CotEvent, str, Any], None]

PING_INTERVAL_S = 30.0
#: How many of our own recent multicast datagrams we remember, to recognise
#: them when the group loops them back.
OWN_DATAGRAMS = 256
MAX_STREAM_MESSAGE = 512 * 1024
WRITE_BUFFER_LIMIT = 1 << 20


def _is_chat(event: CotEvent) -> bool:
    return event.type == "b-t-f" or event.type.startswith("b-t-f-")


# -- multicast -----------------------------------------------------------------


class _Rx(asyncio.DatagramProtocol):
    def __init__(self, owner: Multicast, name: str) -> None:
        self.owner = owner
        self.name = name

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.owner._datagram(data, addr, self.name)

    def error_received(self, exc: Exception) -> None:
        logger.debug("multicast rx error: %s", exc)


class Multicast:
    """Listens on the SA and chat groups and writes events back to them."""

    def __init__(self, cfg: MulticastSection, on_event: OnLocal) -> None:
        self.cfg = cfg
        self.on_event = on_event
        self._transports: list[asyncio.DatagramTransport] = []
        self._tx: socket.socket | None = None
        self.counters: dict[str, int] = {"rx": 0, "rx_bad": 0, "rx_errors": 0, "tx": 0, "tx_errors": 0}
        self._own_ports: set[int] = set()
        #: Digests of datagrams we sent recently. A datagram is our own echo
        #: only when it comes from our send port and matches one of these,
        #: so another host that happens to use the same port is still heard.
        self._own_digests: OrderedDict[bytes, None] = OrderedDict()

    def _iface(self) -> str:
        return self.cfg.interface or "0.0.0.0"

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        groups: list[tuple[str, int, str]] = []
        for name, value in (("sa", self.cfg.group), ("chat", self.cfg.chat_group)):
            if value:
                host, port = host_port(value, f"multicast.{name}")
                groups.append((host, port, name))
        for i, value in enumerate(self.cfg.extra_inputs):
            host, port = host_port(value, "multicast.extra_inputs")
            groups.append((host, port, f"extra{i}"))
        if self.cfg.receive:
            by_port: dict[int, list[tuple[str, str]]] = {}
            for host, port, name in groups:
                by_port.setdefault(port, []).append((host, name))
            for port, members in by_port.items():
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SO_REUSEPORT"):
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.bind(("", port))
                for host, _ in members:
                    mreq = struct.pack("4s4s", socket.inet_aton(host), socket.inet_aton(self._iface()))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                sock.setblocking(False)
                transport, _ = await loop.create_datagram_endpoint(
                    lambda n=members[0][1]: _Rx(self, n), sock=sock
                )
                self._transports.append(transport)
        if self.cfg.send:
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", self.cfg.ttl))
            tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            if self.cfg.interface:
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.cfg.interface))
                tx.bind((self.cfg.interface, 0))
            else:
                tx.bind(("0.0.0.0", 0))
            tx.setblocking(False)
            self._own_ports.add(tx.getsockname()[1])
            self._tx = tx
        logger.info(
            "multicast up: groups=%s interface=%s format=%s",
            [f"{h}:{p}" for h, p, _ in groups],
            self._iface(),
            self.cfg.output_format,
        )

    @staticmethod
    def _digest(data: bytes) -> bytes:
        return hashlib.blake2b(data, digest_size=16).digest()

    def _remember_own(self, data: bytes) -> None:
        self._own_digests[self._digest(data)] = None
        while len(self._own_digests) > OWN_DATAGRAMS:
            self._own_digests.popitem(last=False)

    def _is_own_echo(self, data: bytes, addr: tuple[str, int]) -> bool:
        return addr[1] in self._own_ports and self._digest(data) in self._own_digests

    def _datagram(self, data: bytes, addr: tuple[str, int], name: str) -> None:
        if self._is_own_echo(data, addr):
            return  # our own transmission looped back
        try:
            event = codec.decode_datagram(data)
        except codec.DecodeError as exc:
            self.counters["rx_bad"] += 1
            logger.debug("bad datagram from %s: %s", addr, exc)
            return
        if event is None:
            return
        self.counters["rx"] += 1
        try:
            self.on_event(event, "multicast", None)
        except Exception:
            self.counters["rx_errors"] += 1
            logger.exception("handling a datagram from %s failed", addr)

    def send(self, event: CotEvent) -> None:
        if self._tx is None:
            return
        target = self.cfg.chat_group if _is_chat(event) and self.cfg.chat_group else self.cfg.group
        if not target:
            return
        host, port = host_port(target, "multicast")
        try:
            data = codec.encode_for_mesh_lan(event, self.cfg.output_format)
        except Exception as exc:
            self.counters["tx_errors"] += 1
            logger.warning("could not encode %s for multicast: %s", event.uid, exc)
            return
        try:
            self._remember_own(data)
            self._tx.sendto(data, (host, port))
            self.counters["tx"] += 1
        except OSError as exc:
            self.counters["tx_errors"] += 1
            logger.warning("multicast send failed: %s", exc)

    async def stop(self) -> None:
        for t in self._transports:
            t.close()
        self._transports.clear()
        if self._tx is not None:
            self._tx.close()
            self._tx = None


# -- streaming connections -----------------------------------------------------


class StreamConnection:
    """One CoT stream, either a client of ours or our link to a server.

    Reads XML or protobuf (detected per message), writes XML until protobuf
    is negotiated with TakControl.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        name: str,
        source: str,
        on_event: OnLocal,
        gateway_uid: Callable[[], str],
        *,
        role: str,
        offer_protobuf: bool = True,
        use_protobuf: bool = True,
        idle_timeout: float = 300.0,
        on_open: Callable[[StreamConnection], None] | None = None,
    ) -> None:
        self.on_open = on_open
        #: Why run() ended, for whoever shows it to an operator.
        self.close_reason = ""
        self.reader = reader
        self.writer = writer
        self.name = name
        self.source = source
        self.on_event = on_event
        self._uid = gateway_uid
        self.role = role  # "server" (we accepted it) or "client" (we dialled)
        self.offer_protobuf = offer_protobuf
        self.use_protobuf = use_protobuf
        self.idle_timeout = idle_timeout
        self.protobuf = False
        self._pending_switch = False
        self.closed = asyncio.Event()
        self.counters = {"rx": 0, "rx_bad": 0, "rx_errors": 0, "tx": 0, "tx_dropped": 0, "tx_errors": 0}
        self.peer_uid = ""

    def write_event(self, event: CotEvent) -> None:
        if self.writer.is_closing():
            return
        transport = self.writer.transport
        if transport.get_write_buffer_size() > WRITE_BUFFER_LIMIT:
            self.counters["tx_dropped"] += 1
            return
        try:
            data = codec.encode_for_stream(event, self.protobuf)
        except Exception as exc:
            # One event that cannot be written must not stop the others.
            self.counters["tx_errors"] += 1
            logger.warning("%s: could not encode %s: %s", self.name, event.uid, exc)
            return
        self.writer.write(data)
        self.counters["tx"] += 1

    async def run(self) -> None:
        decoder = StreamDecoder(MAX_STREAM_MESSAGE)
        ping_task = None
        try:
            if self.role == "server" and self.offer_protobuf:
                self.write_event(codec.protocol_support(self._uid()))
            if self.on_open is not None:
                try:
                    self.on_open(self)
                except Exception:
                    logger.exception("%s: on-connect handling failed", self.name)
            if self.role == "client":
                ping_task = asyncio.ensure_future(self._pinger())
            while True:
                try:
                    data = await asyncio.wait_for(self.reader.read(65536), self.idle_timeout)
                except TimeoutError:
                    logger.info("%s idle for %.0f s, closing", self.name, self.idle_timeout)
                    self.close_reason = f"nothing received for {self.idle_timeout:.0f} s"
                    break
                if not data:
                    self.close_reason = "closed by the other side"
                    break
                try:
                    items = decoder.feed(data)
                except FramingError as exc:
                    logger.warning("%s: %s, closing", self.name, exc)
                    self.close_reason = f"bad framing: {exc}"
                    break
                for kind, body in items:
                    self._item(kind, body)
                # Back-pressure on a client that sends faster than it reads,
                # but bounded: one that stops reading altogether would
                # otherwise park here for good, and idle_timeout (which
                # watches reads) would never fire.
                try:
                    await asyncio.wait_for(self.writer.drain(), self.idle_timeout)
                except TimeoutError:
                    logger.info("%s has not read for %.0f s, closing", self.name, self.idle_timeout)
                    self.counters["closed_not_reading"] = 1
                    self.close_reason = f"not reading for {self.idle_timeout:.0f} s"
                    break
                except ConnectionError:
                    pass
        except (ConnectionError, ssl.SSLError, OSError) as exc:
            logger.info("%s closed: %s", self.name, exc)
            self.close_reason = f"{type(exc).__name__}: {exc}"
        finally:
            if ping_task is not None:
                ping_task.cancel()
            self.abort()
            self.closed.set()

    def abort(self) -> None:
        """Close now, dropping anything still queued: closing politely waits
        for the buffer to flush, which never happens toward a peer that has
        stopped reading."""
        with contextlib.suppress(Exception):
            if self.writer.transport.get_write_buffer_size():
                self.writer.transport.abort()
            else:
                self.writer.close()

    async def _pinger(self) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            self.write_event(codec.ping(self._uid()))

    def _item(self, kind: str, body: bytes) -> None:
        try:
            event = codec.decode_stream_item(kind, body)
        except codec.DecodeError as exc:
            self.counters["rx_bad"] += 1
            logger.debug("%s: bad message: %s", self.name, exc)
            return
        if event is None:
            return
        # Protobuf input is accepted at any time (some tools send it without
        # negotiating), but output switches only after a negotiation, because
        # such tools often read nothing but XML.
        etype = event.type
        if etype in codec.CONTROL_TYPES:
            self._control(event)
            return
        if etype == codec.PING_TYPE:
            if self.role == "server":
                self.write_event(codec.pong(self._uid()))
            return
        if etype == codec.PONG_TYPE:
            return
        if not self.peer_uid and etype.startswith("a-"):
            self.peer_uid = event.uid
        self.counters["rx"] += 1
        try:
            self.on_event(event, self.source, self)
        except Exception:
            # A bug in handling one event must not close the client's connection.
            self.counters["rx_errors"] += 1
            logger.exception("%s: handling %s failed", self.name, event.uid)

    def _control(self, event: CotEvent) -> None:
        if event.type == "t-x-takp-q" and self.role == "server":
            version = codec.requested_version(event)
            ok = self.offer_protobuf and version == 1
            self.write_event(codec.protocol_response(self._uid(), ok))
            if ok:
                self.protobuf = True
                logger.info("%s switched to TAK protocol version 1", self.name)
        elif event.type == "t-x-takp-v" and self.role == "client":
            if self.use_protobuf and 1 in codec.supported_versions(event):
                self.write_event(codec.protocol_request(self._uid(), 1))
                self._pending_switch = True
        elif event.type == "t-x-takp-r" and self.role == "client" and self._pending_switch:
            self._pending_switch = False
            if codec.response_ok(event):
                self.protobuf = True
                logger.info("%s: server accepted TAK protocol version 1", self.name)


class StreamListener:
    """Accepts TAK clients (plain TCP, or TLS) and keeps their connections."""

    def __init__(
        self,
        listen: str,
        source: str,
        on_event: OnLocal,
        gateway_uid: Callable[[], str],
        *,
        offer_protobuf: bool,
        max_clients: int,
        idle_timeout: float,
        ssl_context: ssl.SSLContext | None = None,
        on_open: Callable[[StreamConnection], None] | None = None,
    ) -> None:
        self.on_open = on_open
        self.listen = listen
        self.source = source
        self.on_event = on_event
        self._uid = gateway_uid
        self.offer_protobuf = offer_protobuf
        self.max_clients = max_clients
        self.idle_timeout = idle_timeout
        self.ssl_context = ssl_context
        self.clients: set[StreamConnection] = set()
        self._server: asyncio.base_events.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.port: int | None = None
        self.refused = 0
        #: Clients dropped because they stopped reading what we sent.
        self.closed_not_reading = 0

    async def start(self) -> None:
        host, port = host_port(self.listen, self.source)
        self._server = await asyncio.start_server(self._accept, host, port, ssl=self.ssl_context)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("%s endpoint listening on %s:%s", self.source, host, self.port)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if len(self.clients) >= self.max_clients:
            self.refused += 1
            writer.close()
            return
        conn = StreamConnection(
            reader,
            writer,
            f"{self.source} client {peer}",
            self.source,
            self.on_event,
            self._uid,
            role="server",
            offer_protobuf=self.offer_protobuf,
            idle_timeout=self.idle_timeout,
            on_open=self.on_open,
        )
        self.clients.add(conn)
        logger.info("%s client connected: %s", self.source, peer)
        try:
            await conn.run()
        finally:
            self.clients.discard(conn)
            if conn.counters.get("closed_not_reading"):
                self.closed_not_reading += 1
            logger.info("%s client gone: %s", self.source, peer)

    def broadcast(self, event: CotEvent, exclude: Any = None) -> None:
        for conn in list(self.clients):
            if conn is not exclude:
                conn.write_event(event)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for conn in list(self.clients):
                conn.abort()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)
            self._server = None

    def status(self) -> dict[str, Any]:
        return {
            "port": self.port,
            "clients": [
                {"name": c.name, "protobuf": c.protobuf, "uid": c.peer_uid, **c.counters} for c in self.clients
            ],
            "refused": self.refused,
            "closed_not_reading": self.closed_not_reading,
        }


# -- TLS -----------------------------------------------------------------------


def _load_client_chain(ctx: ssl.SSLContext, cfg: ServerSection, scratch: Path) -> None:
    if cfg.p12:
        from cryptography.hazmat.primitives.serialization import (
            BestAvailableEncryption,
            Encoding,
            NoEncryption,  # noqa: F401
            PrivateFormat,
            pkcs12,
        )

        password = os.environ.get(cfg.p12_password_env, "") if cfg.p12_password_env else ""
        key, cert, extra = pkcs12.load_key_and_certificates(
            Path(cfg.p12).read_bytes(), password.encode() if password else None
        )
        if key is None or cert is None:
            raise ValueError(f"{cfg.p12}: no key and certificate in the bundle")
        # ssl only loads a chain from files: write it sealed with a one-time
        # password, owner-only, load it, and remove it at once.
        one_time = os.urandom(24).hex()
        pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(one_time.encode()))
        pem += cert.public_bytes(Encoding.PEM)
        for c in extra or []:
            pem += c.public_bytes(Encoding.PEM)
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=scratch, prefix=".p12-", suffix=".pem")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(pem)
            ctx.load_cert_chain(tmp, password=one_time)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    elif cfg.cert:
        password = os.environ.get(cfg.key_password_env) if cfg.key_password_env else None
        ctx.load_cert_chain(cfg.cert, cfg.key or None, password=password)


def client_ssl_context(cfg: ServerSection, scratch: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cfg.ca or None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = cfg.verify_hostname
    _load_client_chain(ctx, cfg, scratch)
    return ctx


def server_ssl_context(cfg: TlsListenSection) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cfg.cert, cfg.key)
    if cfg.client_ca:
        ctx.load_verify_locations(cfg.client_ca)
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


# -- upstream TAK Server -------------------------------------------------------

#: A server connection that ends sooner than this counts as a failed
#: attempt: the backoff keeps growing instead of starting over. A TAK Server
#: that rejects the client certificate under TLS 1.3 does it just after the
#: client thinks the handshake is done, so the link connects and drops at once.
STABLE_CONNECTION_S = 10.0


class ServerLink:
    """Keeps one streaming connection to a TAK Server, reconnecting with backoff."""

    def __init__(self, cfg: ServerSection, on_event: OnLocal, gateway_uid: Callable[[], str], scratch: Path):
        self.cfg = cfg
        self.on_event = on_event
        self._uid = gateway_uid
        self._scratch = scratch
        self.conn: StreamConnection | None = None
        self._task: asyncio.Task[None] | None = None
        self.state = "stopped"
        self.last_error = ""
        self.connects = 0
        self._ssl: ssl.SSLContext | None = None

    async def start(self) -> None:
        if self.cfg.tls:
            self._ssl = client_ssl_context(self.cfg, self._scratch)
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        delay = self.cfg.reconnect_min
        while True:
            self.state = "connecting"
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        self.cfg.host,
                        self.cfg.port,
                        ssl=self._ssl,
                        server_hostname=self.cfg.host if self._ssl else None,
                    ),
                    15,
                )
            except (OSError, TimeoutError, ssl.SSLError) as exc:
                self.state = "down"
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("TAK server %s:%s unreachable: %s", self.cfg.host, self.cfg.port, exc)
                await asyncio.sleep(delay)
                delay = min(self.cfg.reconnect_max, delay * 2)
                continue
            self.connects += 1
            self.state = "connected"
            connected_at = time.monotonic()
            logger.info("connected to TAK server %s:%s", self.cfg.host, self.cfg.port)
            conn = self.conn = StreamConnection(
                reader,
                writer,
                f"server {self.cfg.host}:{self.cfg.port}",
                "server",
                self.on_event,
                self._uid,
                role="client",
                use_protobuf=self.cfg.use_protobuf,
                idle_timeout=3600.0,
            )
            await conn.run()
            self.conn = None
            self.state = "down"
            lasted = time.monotonic() - connected_at
            reason = conn.close_reason or "closed"
            if lasted < STABLE_CONNECTION_S:
                self.last_error = (
                    f"connection ended after {lasted:.1f} s: {reason}. If this repeats, the server may be "
                    "refusing this gateway's client certificate"
                    if self._ssl
                    else f"connection ended after {lasted:.1f} s: {reason}"
                )
                logger.warning("TAK server %s:%s: %s", self.cfg.host, self.cfg.port, self.last_error)
                await asyncio.sleep(delay)
                delay = min(self.cfg.reconnect_max, delay * 2)
            else:
                self.last_error = f"connection ended after {lasted:.0f} s: {reason}"
                logger.info("TAK server %s:%s: %s", self.cfg.host, self.cfg.port, self.last_error)
                delay = self.cfg.reconnect_min
                await asyncio.sleep(delay)

    def send(self, event: CotEvent) -> bool:
        if self.conn is None:
            return False
        self.conn.write_event(event)
        return True

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        if self.conn is not None:
            self.conn.abort()
        self.state = "stopped"

    def status(self) -> dict[str, Any]:
        return {
            "host": self.cfg.host,
            "port": self.cfg.port,
            "state": self.state,
            "protobuf": bool(self.conn and self.conn.protobuf),
            "connects": self.connects,
            "last_error": self.last_error,
            **(self.conn.counters if self.conn else {}),
        }
