"""The gateway's side of the Offline Protocol mesh.

Built on the Python SDK's ``ProtocolManager``: the peer-stream transport
(TCP between hosts, found over DNS-SD or listed), optionally Bluetooth LE
and an internet relay, MLS end-to-end encryption on every message, and the
SDK's multi-hop delivery. The gateway addresses each other gateway directly
by its ``off1...`` address; the SDK carries the message across whatever
devices sit in between.
"""

from __future__ import annotations

import asyncio
import binascii
import contextlib
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, Rule, host_port
from .cot import CotEvent
from .envelope import (
    CONTROL_PREFIX,
    COT_PREFIX,
    EnvelopeError,
    Hello,
    decode_control,
    decode_event,
    encode_event,
)
from .policy import digest

logger = logging.getLogger("op_tak.mesh")

#: Re-send the hello to a gateway that already answered at most this often.
HELLO_INTERVAL_S = 60.0
#: Until a neighbour or listed gateway has answered, try again this often.
HELLO_RETRY_S = 5.0
HELLO_REMOTE_RETRY_S = 30.0
CARRIER_START_TIMEOUT_S = 20.0
#: Addresses taken from one hello; the rest are ignored.
MAX_HINTS_PER_HELLO = 16
#: Unproved addresses (named by another gateway, not yet answered) kept at once.
MAX_UNPROVED = 16
#: An unproved address that has not answered for this long is dropped.
HINT_EXPIRY_S = 600.0

OnEvent = Callable[[str, CotEvent, dict[str, Any]], None]


@dataclass
class GatewayPeer:
    address: str
    static: bool = False
    #: Learned from a hello it sent (proved by the MLS sender), or only named
    #: by another gateway.
    proved: bool = False
    callsign: str = ""
    last_heard: float = 0.0
    events_sent: int = 0
    events_received: int = 0


@dataclass
class MeshStats:
    sends_ephemeral: int = 0
    sends_reliable: int = 0
    send_errors: int = 0
    superseded_cancelled: int = 0
    expired_before_send: int = 0
    received: int = 0
    received_bad: int = 0
    received_unencrypted: int = 0
    rejected_sender: int = 0
    ignored_other: int = 0
    delivered: int = 0
    failed: int = 0
    hellos_sent: int = 0
    hellos_received: int = 0
    last_error: str = ""
    extra: dict[str, int] = field(default_factory=dict)


def derive_uid(address: str) -> str:
    """The gateway's CoT uid when none is configured: stable, from its address."""
    return f"op-tak-{address[4:16]}" if address.startswith("off1") else "op-tak-gateway"


def load_store_key(cfg: Config) -> bytes:
    """The 32-byte key that seals the gateway's identity and queues on disk."""
    env = cfg.gateway.store_key_env
    raw = os.environ.get(env) if env else None
    if raw:
        return _parse_key(raw.strip(), f"${env}")
    path = Path(cfg.gateway.store_key_file or Path(cfg.gateway.state_dir) / "store.key")
    if path.exists():
        return _parse_key(path.read_text().strip(), str(path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key.hex() + "\n")
    logger.warning(
        "created a new store key at %s; it must stay with the state directory%s",
        path,
        f" (or set ${env} instead)" if env else "",
    )
    return key


def _parse_key(text: str, where: str) -> bytes:
    try:
        key = bytes.fromhex(text)
    except ValueError:
        import base64

        try:
            key = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"{where}: store key is neither hex nor base64") from None
    if len(key) != 32:
        raise ValueError(f"{where}: store key must be 32 bytes, got {len(key)}")
    return key


class SdkMesh:
    """One Offline Protocol engine, its transports, and the gateway peer set."""

    def __init__(self, cfg: Config, gateway_uid: str, callsign: str, on_event: OnEvent) -> None:
        self.cfg = cfg
        self.gateway_uid = gateway_uid
        self.callsign = callsign
        self.on_event = on_event
        self.stats = MeshStats()
        self.peers: OrderedDict[str, GatewayPeer] = OrderedDict()
        for address in cfg.mesh.gateways:
            self.peers[address] = GatewayPeer(address=address, static=True)
        self.neighbors: set[str] = set()
        self._hello_at: dict[str, float] = {}
        #: (uid, peer) -> message id of the newest reliable latest-mode send.
        self._outstanding: dict[tuple[str, str], str] = {}
        self._id_to_key: dict[str, tuple[str, str]] = {}
        self._pm: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self.address: str | None = None
        self.carriers: dict[str, str] = {}
        self._hello_task: asyncio.Task[None] | None = None

    # -- lifecycle -----------------------------------------------------------

    def _protocol_config(self) -> Any:
        from offline_protocol_sdk.offline_protocol import OverflowPolicy, ProtocolConfig

        m = self.cfg.mesh
        return ProtocolConfig(
            app_label=m.app_label,
            profile="gateway",
            ble_enabled=m.ble,
            wifi_direct_enabled=True,
            internet_enabled=bool(m.relay_url),
            reticulum_enabled=False,
            nostr_enabled=False,
            prefer_online=False,
            initial_ttl=m.initial_ttl,
            encryption_enabled=True,
            auto_key_exchange=True,
            store_pending=True,
            require_encryption=True,
            max_pending_per_peer=200,
            max_pending_global=2000,
            pending_ttl_ms=86_400_000,
            overflow_policy=OverflowPolicy.DROP_OLDEST,
        )

    async def start(self) -> None:
        from offline_protocol_sdk import ProtocolManager

        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        state = Path(self.cfg.gateway.state_dir)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = load_store_key(self.cfg)
        self._pm = ProtocolManager(
            self._protocol_config(),
            self._on_sdk_event,
            store_key=key,
            mls_root=state / "mls",
            state_root=state / "state",
        )
        await self._pm.start()
        self.address = self._pm.local_address
        if not self.gateway_uid:
            self.gateway_uid = self.cfg.gateway.uid or derive_uid(self.address or "")
        m = self.cfg.mesh
        if m.listen:
            host, port = host_port(m.listen, "mesh.listen")
            listen_host, listen_port = host, port
        else:
            listen_host, listen_port = None, None
        kwargs: dict[str, Any] = {"peers": list(m.peers), "advertise": m.lan_discovery, "discover": m.lan_discovery}
        if listen_host is not None:
            kwargs["listen_host"] = listen_host
        kwargs["listen_port"] = listen_port
        self._pm.peer_stream.configure(**kwargs)
        carriers: list[tuple[str, Any]] = [("peer_stream", self._pm.peer_stream)]
        if m.ble:
            carriers += [("ble_central", self._pm.ble), ("ble_peripheral", self._pm.ble_peripheral)]
        if m.relay_url and self._pm.internet is not None:
            self._pm.internet.configure(server_url=m.relay_url)
            token = os.environ.get(m.relay_token_env) if m.relay_token_env else None
            if token:
                self._pm.internet.set_auth_token(token)
            carriers.append(("relay", self._pm.internet))
        for name, transport in carriers:
            if transport is None:
                self.carriers[name] = "unavailable"
                continue
            try:
                if hasattr(transport, "is_available") and not transport.is_available():
                    self.carriers[name] = "unavailable"
                    continue
                await asyncio.wait_for(transport.start(), CARRIER_START_TIMEOUT_S)
                self.carriers[name] = "running"
            except Exception as exc:  # one radio failing must not stop the LAN path
                self.carriers[name] = f"failed: {exc}"
                logger.error("mesh carrier %s did not start: %s", name, exc)
        if not any(v == "running" for v in self.carriers.values()):
            raise RuntimeError(f"no mesh carrier started: {self.carriers}")
        logger.info(
            "mesh up: address=%s peer_stream_port=%s carriers=%s",
            self.address,
            self.listen_port,
            self.carriers,
        )
        for address in list(self.peers):
            self._send_hello(address)
        self._hello_task = asyncio.ensure_future(self._hello_loop())

    @property
    def listen_port(self) -> int | None:
        return getattr(self._pm.peer_stream, "listen_port", None) if self._pm else None

    async def stop(self) -> None:
        task, self._hello_task = self._hello_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._pm is not None:
            pm, self._pm = self._pm, None
            try:
                await pm.close()
            except Exception:
                logger.exception("mesh close failed")

    # -- SDK events ----------------------------------------------------------

    def _on_sdk_event(self, event: dict[str, Any]) -> None:
        # Never handle an event inside the SDK's callback: the engine holds its
        # lock while it calls out, and a send from here (a hello reply) would
        # wait on that lock forever. Hand it to the loop instead, from any thread.
        loop = self._loop
        if loop is None:
            return
        try:
            if threading.get_ident() == self._loop_thread:
                loop.call_soon(self._handle, event)
            else:
                loop.call_soon_threadsafe(self._handle, event)
        except RuntimeError:
            pass  # loop closed during shutdown

    def _handle(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        try:
            if etype == "message_received":
                self._on_message(event)
            elif etype == "neighbor_discovered":
                peer = event.get("peer_id")
                if isinstance(peer, str) and peer:
                    self.neighbors.add(peer)
                    if self.allowed(peer):
                        self._maybe_hello(peer)
            elif etype == "neighbor_lost":
                peer = event.get("peer_id")
                if isinstance(peer, str):
                    self.neighbors.discard(peer)
            elif etype == "message_delivered":
                self.stats.delivered += 1
                self._forget(event.get("message_id"))
            elif etype == "message_failed":
                self.stats.failed += 1
                self._forget(event.get("message_id"))
        except Exception:
            logger.exception("mesh event handling failed: %s", etype)

    def _forget(self, message_id: Any) -> None:
        key = self._id_to_key.pop(message_id, None) if isinstance(message_id, str) else None
        if key is not None and self._outstanding.get(key) == message_id:
            del self._outstanding[key]

    def allowed(self, address: str) -> bool:
        allow = self.cfg.mesh.allowed_gateways
        return not allow or address in allow

    def _on_message(self, event: dict[str, Any]) -> None:
        content = event.get("content")
        sender = event.get("sender")
        if not isinstance(content, str) or not isinstance(sender, str):
            return
        if content.startswith((COT_PREFIX, CONTROL_PREFIX)) and not self.allowed(sender):
            self.stats.rejected_sender += 1
            logger.warning("ignored a gateway message from %s, which mesh.allowed_gateways does not list", sender)
            return
        if content.startswith(COT_PREFIX):
            try:
                cot = decode_event(content)
            except EnvelopeError as exc:
                self.stats.received_bad += 1
                logger.warning("bad CoT envelope from %s: %s", sender, exc)
                return
            self.stats.received += 1
            if event.get("encrypted") is not True:
                self.stats.received_unencrypted += 1
            peer = self._learn(sender, proved=True)
            if peer is not None:
                peer.events_received += 1
            self.on_event(sender, cot, {"hop_count": event.get("hop_count"), "encrypted": event.get("encrypted")})
        elif content.startswith(CONTROL_PREFIX):
            try:
                hello = decode_control(content)
            except EnvelopeError:
                self.stats.received_bad += 1
                return
            self.stats.hellos_received += 1
            peer = self._learn(sender, proved=True)
            if peer is not None:
                peer.callsign = hello.callsign
            if self.cfg.mesh.learn_gateways:
                for hinted in hello.known[:MAX_HINTS_PER_HELLO]:
                    if hinted != self.address and hinted not in self.peers:
                        self._learn(hinted, proved=False)
            if not hello.reply:
                self._send_hello(sender, reply=True)
        else:
            self.stats.ignored_other += 1

    def _learn(self, address: str, proved: bool) -> GatewayPeer | None:
        if address == self.address or not self.allowed(address):
            return None
        peer = self.peers.get(address)
        if peer is None:
            if not self.cfg.mesh.learn_gateways:
                return None
            unproved = [a for a, p in self.peers.items() if not p.static and not p.proved]
            if not proved and len(unproved) >= MAX_UNPROVED:
                self._drop_peer(unproved[0], "too many unanswered gateway hints")
                unproved.pop(0)
            if len(self.peers) >= self.cfg.mesh.max_gateways:
                # Make room: an unanswered hint goes first, then (only for a
                # gateway that proved itself) the least recently heard one.
                # A hint never pushes out a gateway that answered.
                victims = unproved or (
                    [a for a, p in self.peers.items() if not p.static and p.proved] if proved else []
                )
                if not victims:
                    return None
                self._drop_peer(victims[0], "peer set full")
            peer = GatewayPeer(address=address)
            self.peers[address] = peer
            logger.info("learned gateway %s (%s)", address, "proved" if proved else "named by another gateway")
            if not proved:
                self._maybe_hello(address)
        newly_proved = proved and not peer.proved
        peer.proved = peer.proved or proved
        peer.last_heard = time.time()
        if newly_proved:
            self._announce(except_for=address)
        self.peers.move_to_end(address)
        return peer

    def _drop_peer(self, address: str, why: str) -> None:
        peer = self.peers.pop(address, None)
        if peer is None:
            return
        self._hello_at.pop(address, None)
        for key in [k for k in self._outstanding if k[1] == address]:
            self._id_to_key.pop(self._outstanding.pop(key), None)
        logger.info("forgot gateway %s: %s", address, why)

    def _expire(self, now: float | None = None) -> None:
        """Forget learned gateways that have gone quiet, unanswered hints, and
        hello times for addresses no longer tracked."""
        now = time.time() if now is None else now
        expiry = self.cfg.mesh.gateway_expiry
        for address, p in list(self.peers.items()):
            if p.static:
                continue
            idle = now - p.last_heard
            if not p.proved and idle > HINT_EXPIRY_S:
                self._drop_peer(address, f"named by another gateway but silent for {idle:.0f} s")
            elif p.proved and expiry > 0 and idle > expiry:
                self._drop_peer(address, f"not heard from for {idle:.0f} s")
        mono = time.monotonic()
        for address, at in list(self._hello_at.items()):
            if address not in self.peers and address not in self.neighbors and mono - at > HELLO_INTERVAL_S:
                del self._hello_at[address]

    def _keepalive_interval(self) -> float:
        expiry = self.cfg.mesh.gateway_expiry
        return max(HELLO_INTERVAL_S, expiry / 4) if expiry > 0 else 0.0

    def _keepalive(self, now: float | None = None) -> None:
        """Greet a learned gateway we have not heard from in a while, so that
        a quiet but present gateway answers and is not expired."""
        interval = self._keepalive_interval()
        if interval <= 0:
            return
        now = time.time() if now is None else now
        mono = time.monotonic()
        for address, p in list(self.peers.items()):
            if p.static or not p.proved or now - p.last_heard < interval:
                continue
            last = self._hello_at.get(address)
            if last is None or mono - last >= interval:
                self._send_hello(address)

    def _announce(self, except_for: str) -> None:
        """A gateway just proved itself: tell the others, so gateways that are
        not in range of each other learn each other's addresses."""
        now = time.monotonic()
        for address, p in self.peers.items():
            if address in (except_for, self.address) or not p.proved:
                continue
            last = self._hello_at.get(address)
            if last is None or now - last >= HELLO_RETRY_S:
                self._send_hello(address, reply=True)

    def _maybe_hello(self, peer: str) -> None:
        last = self._hello_at.get(peer)
        known = self.peers.get(peer)
        if known is not None and known.proved:
            interval = HELLO_INTERVAL_S
        elif peer in self.neighbors:
            interval = HELLO_RETRY_S
        else:
            interval = HELLO_REMOTE_RETRY_S  # listed or named, but not in range: each hello waits in the queue
        if last is None or time.monotonic() - last >= interval:
            self._send_hello(peer)

    async def _hello_loop(self) -> None:
        """Keep greeting neighbours and listed gateways that have not answered:
        a hello sent before the session formed, or lost, is not the last word."""
        while True:
            await asyncio.sleep(HELLO_RETRY_S)
            try:
                self._expire()
                for peer in list(self.neighbors) + [a for a, p in self.peers.items() if not p.proved]:
                    if peer != self.address and self.allowed(peer):
                        self._maybe_hello(peer)
                self._keepalive()
            except Exception:
                logger.exception("gateway hello loop failed; continuing")

    def _send_hello(self, peer: str, reply: bool = False) -> None:
        if self._pm is None:
            return
        from offline_protocol_sdk.offline_protocol import MessagePriority, SendMessageOptions

        known = [a for a, p in self.peers.items() if p.proved or p.static][:32]
        hello = Hello(self.gateway_uid, self.callsign, __version__, known=known, reply=reply)
        try:
            self._pm.protocol.send_message_rich(
                peer,
                hello.encode(),
                SendMessageOptions(
                    priority=MessagePriority.LOW,
                    expires_at_ms=int(time.time() * 1000) + 120_000,
                ),
            )
            self.stats.hellos_sent += 1
            self._hello_at[peer] = time.monotonic()
        except Exception as exc:
            logger.info("hello to %s not sent yet: %s", peer, exc)

    # -- sending -------------------------------------------------------------

    def targets(self) -> list[str]:
        """Gateways that get a copy of each event: listed ones, and learned
        ones that proved themselves by answering. A gateway that is only named
        in another's hello gets a hello, not traffic, until it answers."""
        return [
            a for a, p in self.peers.items() if a != self.address and self.allowed(a) and (p.static or p.proved)
        ]

    def send_event(self, event: CotEvent, rule: Rule) -> int:
        """Fan one event out to every known gateway. Returns how many took it."""
        if self._pm is None:
            return 0
        from offline_protocol_sdk.offline_protocol import MessagePriority, SendMessageOptions

        now = int(time.time() * 1000)
        expires = min(event.stale_ms, now + int(rule.max_age * 1000))
        if expires <= now + 1000:
            self.stats.expired_before_send += 1
            return 0
        priority = {
            "low": MessagePriority.LOW,
            "medium": MessagePriority.MEDIUM,
            "high": MessagePriority.HIGH,
            "critical": MessagePriority.CRITICAL,
        }[rule.priority]
        content = encode_event(event)
        direct = set(self.neighbors)
        try:
            direct |= set(self._pm.peer_stream.connected_peers())
        except Exception:
            pass
        sent = 0
        protocol = self._pm.protocol
        uid_key = digest(event.uid).hex()
        for peer in self.targets():
            latest = rule.mode == "latest"
            key = (uid_key, peer)
            if latest:
                previous = self._outstanding.pop(key, None)
                if previous is not None:
                    self._id_to_key.pop(previous, None)
                    try:
                        if protocol.cancel_outgoing_message(previous):
                            self.stats.superseded_cancelled += 1
                    except Exception:
                        pass
            if latest and self.cfg.mesh.prefer_ephemeral and peer in direct:
                try:
                    protocol.send_message_rich(
                        peer, content, SendMessageOptions(priority=priority, ephemeral=True)
                    )
                    self.stats.sends_ephemeral += 1
                    self.peers[peer].events_sent += 1
                    sent += 1
                    continue
                except Exception as exc:
                    # No session yet, or the link just went: send it reliably.
                    logger.debug("ephemeral send to %s failed (%s); sending reliably", peer, exc)
            try:
                message_id = protocol.send_message_rich(
                    peer, content, SendMessageOptions(priority=priority, expires_at_ms=expires)
                )
            except Exception as exc:
                self.stats.send_errors += 1
                self.stats.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("send to gateway %s failed: %s", peer, exc)
                continue
            self.stats.sends_reliable += 1
            self.peers[peer].events_sent += 1
            sent += 1
            if latest:
                self._outstanding[key] = message_id
                self._id_to_key[message_id] = key
                if len(self._id_to_key) > 20000:
                    oldest = next(iter(self._id_to_key))
                    self._forget(oldest)
                    self._id_to_key.pop(oldest, None)
        return sent

    def status(self) -> dict[str, Any]:
        connected: list[str] = []
        if self._pm is not None:
            try:
                connected = list(self._pm.peer_stream.connected_peers())
            except Exception:
                pass
        return {
            "address": self.address,
            "peer_stream_port": self.listen_port,
            "carriers": dict(self.carriers),
            "neighbors": sorted(self.neighbors),
            "peer_stream_connected": connected,
            "gateways": [
                {
                    "address": p.address,
                    "static": p.static,
                    "proved": p.proved,
                    "callsign": p.callsign,
                    "direct": p.address in self.neighbors or p.address in connected,
                    "events_sent": p.events_sent,
                    "events_received": p.events_received,
                    "last_heard_s_ago": round(time.time() - p.last_heard, 1) if p.last_heard else None,
                }
                for p in self.peers.values()
            ],
            "stats": {k: v for k, v in self.stats.__dict__.items() if k != "extra"},
            "queues": self._queue_sizes(),
        }

    def _queue_sizes(self) -> dict[str, int]:
        """Sizes of the gateway's and the SDK's outgoing queues, for /status."""
        out = {"superseding_index": len(self._outstanding)}
        if self._pm is None:
            return out
        protocol = self._pm.protocol
        for name, getter in (
            ("sdk_retry_queue", lambda: protocol.get_retry_queue_size()),
            ("sdk_pending_acks", lambda: protocol.get_pending_ack_count()),
            ("sdk_custody_held", lambda: protocol.get_custody_stats().held),
            ("sdk_relay_queued", lambda: protocol.get_mesh_relay_stats().queued),
        ):
            try:
                out[name] = int(getter())
            except Exception:
                pass
        return out
