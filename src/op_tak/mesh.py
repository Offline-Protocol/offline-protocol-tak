# SPDX-License-Identifier: AGPL-3.0-only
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
#: How often the gateway checks which peers are still directly connected.
LINK_WATCH_S = 1.0
#: Positions sent without store and forward this recently are sent again,
#: stored, when the link they went over turns out to be dead. A dead TCP
#: link takes the SDK up to about 45 s to notice.
RESEND_WINDOW_S = 90.0
#: Most such positions remembered per peer.
RESEND_MAX_PER_PEER = 2000
HELLO_REMOTE_RETRY_S = 30.0
CARRIER_START_TIMEOUT_S = 20.0
#: Addresses taken from one hello; the rest are ignored.
MAX_HINTS_PER_HELLO = 16
#: Unproved addresses (named by another gateway, not yet answered) kept at once.
MAX_UNPROVED = 16
#: An unproved address that has not answered for this long is dropped
#: (or after gateway_expiry, when that is shorter).
HINT_EXPIRY_S = 600.0
#: A hello stops being worth delivering this long after it was made. The SDK
#: drops a message whose expiry has passed by the receiver's clock and makes
#: no allowance for skew, so this must stay well above any skew we accept.
#: Only the newest hello to each peer waits in the queue, so a long lifetime
#: does not pile hellos up for an unreachable gateway. 24 hours, the same as
#: the SDK's pending queue and the chat rule's max_age.
HELLO_EXPIRY_S = 86400.0
#: A peer whose clock is further off than this is logged (once an hour).
CLOCK_WARN_S = 60.0
#: Clock offset samples kept per peer (the least delayed one is trusted).
CLOCK_SAMPLES = 5
#: A reliable event the SDK gave up on (message_failed) is sent again, at
#: most this many times, while it is still worth delivering.
MAX_RESENDS = 4
#: Pause before each such resend, times the attempt number.
RESEND_PAUSE_S = 10.0
#: Reliable sends remembered until the SDK settles them; the oldest go first.
MAX_TRACKED_RELIABLE = 5000
#: Gateways recently forgotten for silence: another gateway naming one of
#: these in its hello does not bring it back; only its own hello does.
MAX_FORGOTTEN = 1024

OnEvent = Callable[[str, CotEvent, dict[str, Any]], None]


@dataclass
class GatewayPeer:
    address: str
    static: bool = False
    #: Learned from a hello it sent (proved by the MLS sender), or only named
    #: by another gateway.
    proved: bool = False
    callsign: str = ""
    #: time.monotonic() when last heard (0 = never). Monotonic, so a step of
    #: the wall clock (GPS or NTP fixing a box with no clock battery) neither
    #: expires every gateway at once nor keeps dead ones forever.
    last_heard: float = 0.0
    events_sent: int = 0
    events_received: int = 0
    #: (their wall clock - ours) in ms, from each recent hello. Transit
    #: only makes a sample smaller, so the largest one is the best estimate.
    clock_samples: list[int] = field(default_factory=list)

    def clock_offset_ms(self) -> int | None:
        return max(self.clock_samples) if self.clock_samples else None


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
    resent_after_link_loss: int = 0
    resent_after_failure: int = 0
    last_error: str = ""
    last_failure: str = ""
    extra: dict[str, int] = field(default_factory=dict)


#: What an operator should check for the SDK security warnings a gateway
#: is most likely to see.
SECURITY_HINTS = {
    "STALE_CONTROL_FRAME": (
        ". The two gateways' clocks are too far apart for the SDK to accept each other's "
        "signed control messages; set both clocks (NTP or GPS time) and they connect"
    ),
}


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
        self._ephemeral_recent: dict[str, OrderedDict[str, tuple[CotEvent, Rule, float, int]]] = {}
        self._direct_before: set[str] = set()
        self.security_warnings: dict[str, int] = {}
        self.security_warning_last: dict[str, Any] = {}
        self._warned: dict[tuple[str, str], float] = {}
        self.peers: OrderedDict[str, GatewayPeer] = OrderedDict()
        for address in cfg.mesh.gateways:
            self.peers[address] = GatewayPeer(address=address, static=True)
        self.neighbors: set[str] = set()
        self._hello_at: dict[str, float] = {}
        #: The newest hello to each peer that has not been delivered yet.
        self._hello_ids: dict[str, str] = {}
        self._hello_id_peer: dict[str, str] = {}
        #: address -> time.monotonic() when it was forgotten for silence.
        self._forgotten: OrderedDict[str, float] = OrderedDict()
        self._clock_warned: dict[str, float] = {}
        #: message id -> (event, rule, peer, attempt, expiry) for reliable sends the
        #: SDK has not settled yet.
        self._reliable: OrderedDict[str, tuple[CotEvent, Rule, str, int, int]] = OrderedDict()
        #: (uid, peer) -> message id of the newest reliable latest-mode send.
        self._outstanding: dict[tuple[str, str], str] = {}
        self._id_to_key: dict[str, tuple[str, str]] = {}
        self._pm: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self.address: str | None = None
        self.carriers: dict[str, str] = {}
        self._hello_task: asyncio.Task[None] | None = None
        self._link_task: asyncio.Task[None] | None = None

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
        #: Also seals the gateway's own files (the replay cache).
        self.store_key = key
        self._pm = ProtocolManager(
            self._protocol_config(),
            self._on_sdk_event,
            store_key=key,
            mls_root=state / "mls",
            state_root=state / "state",
        )
        await self._pm.start()
        self._apply_retry_config(self._pm.protocol)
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
        self._link_task = asyncio.ensure_future(self._link_loop())

    def _apply_retry_config(self, protocol: Any) -> None:
        """The SDK's retry ladder, with a lower ceiling than its own 300 s.
        Only messages that were sent and not acknowledged count against
        max_retries; a peer that cannot be reached at all is not failed by
        this, and its queue is flushed when it comes back."""
        from offline_protocol_sdk.offline_protocol import RetryConfig

        protocol.update_retry_config(
            RetryConfig(
                max_retries=10,
                initial_delay_ms=1000,
                max_delay_ms=int(self.cfg.mesh.retry_max_delay * 1000),
                backoff_multiplier=2.0,
                outbox_max_lifetime_ms=604_800_000,
                pending_message_max_lifetime_ms=604_800_000,
            )
        )

    @property
    def listen_port(self) -> int | None:
        return getattr(self._pm.peer_stream, "listen_port", None) if self._pm else None

    async def stop(self) -> None:
        for task in (self._hello_task, self._link_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._hello_task = self._link_task = None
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
                    self._resend_recent(peer)
            elif etype == "message_delivered":
                self.stats.delivered += 1
                self._forget(event.get("message_id"))
                self._reliable.pop(event.get("message_id"), None)  # type: ignore[arg-type]
            elif etype == "message_failed":
                self.stats.failed += 1
                self._forget(event.get("message_id"))
                self._on_failed(event)
            elif etype == "security_warning":
                self._on_security_warning(event)
        except Exception:
            logger.exception("mesh event handling failed: %s", etype)

    def _on_security_warning(self, event: dict[str, Any]) -> None:
        """Count and log what the SDK refused, once per peer and reason an
        hour: a gateway that never connects otherwise says nothing."""
        code = event.get("reason_code")
        code = code if isinstance(code, str) and code else "UNKNOWN"
        code = code[:64]
        peer = event.get("peer_id")
        peer = peer[:96] if isinstance(peer, str) else ""
        reason = event.get("reason")
        reason = reason[:300] if isinstance(reason, str) else ""
        counts = self.security_warnings
        if code in counts or len(counts) < 32:
            counts[code] = counts.get(code, 0) + 1
        self.security_warning_last = {"code": code, "peer": peer, "reason": reason, "at_ms": int(time.time() * 1000)}
        key = (peer, code)
        now = time.monotonic()
        if now - self._warned.get(key, -1e9) < 3600:
            return
        if len(self._warned) > 1024:
            self._warned.clear()
        self._warned[key] = now
        hint = SECURITY_HINTS.get(code, "")
        logger.warning("the SDK refused traffic from %s: %s (%s)%s", peer or "a peer", code, reason, hint)

    def _forget(self, message_id: Any) -> None:
        if isinstance(message_id, str):
            hello_peer = self._hello_id_peer.pop(message_id, None)
            if hello_peer is not None and self._hello_ids.get(hello_peer) == message_id:
                del self._hello_ids[hello_peer]
        key = self._id_to_key.pop(message_id, None) if isinstance(message_id, str) else None
        if key is not None and self._outstanding.get(key) == message_id:
            del self._outstanding[key]

    def _later(self, delay: float, fn: Callable[[], None]) -> None:
        if self._loop is not None:
            self._loop.call_later(delay, fn)

    def _on_failed(self, event: dict[str, Any]) -> None:
        mid = event.get("message_id")
        tracked = self._reliable.pop(mid, None) if isinstance(mid, str) else None
        reason = event.get("reason")
        reason = reason[:200] if isinstance(reason, str) else ""
        self.stats.last_failure = reason
        if tracked is None:
            return
        cot, rule, peer, attempt, expires = tracked
        if "expired" in reason.lower() or attempt >= MAX_RESENDS:
            logger.info("gave up on %s to %s after %d attempts: %s", cot.uid, peer, attempt + 1, reason)
            return
        logger.info("the SDK gave up on %s to %s (%s); sending it again", cot.uid, peer, reason)

        def again() -> None:
            if peer in self.targets() and self.send_event(
                cot, rule, only=peer, stored=True, attempt=attempt + 1, deadline_ms=expires
            ):
                self.stats.resent_after_failure += 1

        self._later(RESEND_PAUSE_S * (attempt + 1), again)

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
                if hello.sent_ms:
                    self._clock_sample(peer, hello.sent_ms - int(time.time() * 1000))
            if self.cfg.mesh.learn_gateways:
                for hinted in hello.known[:MAX_HINTS_PER_HELLO]:
                    if hinted != self.address and hinted not in self.peers and not self._recently_forgotten(hinted):
                        self._learn(hinted, proved=False)
            if not hello.reply:
                self._send_hello(sender, reply=True)
        else:
            self.stats.ignored_other += 1

    def _clock_sample(self, peer: GatewayPeer, offset_ms: int) -> None:
        peer.clock_samples.append(offset_ms)
        del peer.clock_samples[:-CLOCK_SAMPLES]
        estimate = peer.clock_offset_ms()
        if estimate is None or len(peer.clock_samples) < 2 or abs(estimate) < CLOCK_WARN_S * 1000:
            return
        now = time.monotonic()
        if now - self._clock_warned.get(peer.address, -1e9) < 3600:
            return
        if len(self._clock_warned) > 1024:
            self._clock_warned.clear()
        self._clock_warned[peer.address] = now
        logger.warning(
            "gateway %s (%s) has a clock about %d s %s this one. Messages expire by the receiver's clock: "
            "positions whose stale time has passed there are dropped, and past a few hours apart the SDK "
            "refuses the other side outright. Set both clocks (NTP or GPS time)",
            peer.address,
            peer.callsign or "no callsign",
            abs(estimate) // 1000,
            "ahead of" if estimate > 0 else "behind",
        )

    def _forget_window(self) -> float:
        expiry = self.cfg.mesh.gateway_expiry
        return min(HINT_EXPIRY_S, expiry) if expiry > 0 else HINT_EXPIRY_S

    def _recently_forgotten(self, address: str, now: float | None = None) -> bool:
        at = self._forgotten.get(address)
        if at is None:
            return False
        now = time.monotonic() if now is None else now
        if now - at < self._forget_window():
            return True
        del self._forgotten[address]
        return False

    def _trim_forgotten(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        window = self._forget_window()
        while self._forgotten:
            address, at = next(iter(self._forgotten.items()))
            if len(self._forgotten) <= MAX_FORGOTTEN and now - at < window:
                break
            del self._forgotten[address]

    def _learn(self, address: str, proved: bool) -> GatewayPeer | None:
        if address == self.address or not self.allowed(address):
            return None
        if proved:
            self._forgotten.pop(address, None)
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
        peer.last_heard = time.monotonic()
        if newly_proved:
            self._announce(except_for=address)
        self.peers.move_to_end(address)
        return peer

    def _drop_peer(self, address: str, why: str) -> None:
        peer = self.peers.pop(address, None)
        if peer is None:
            return
        self._hello_at.pop(address, None)
        self._ephemeral_recent.pop(address, None)
        self._clock_warned.pop(address, None)
        for key in [k for k in self._outstanding if k[1] == address]:
            self._id_to_key.pop(self._outstanding.pop(key), None)
        logger.info("forgot gateway %s: %s", address, why)

    def _expire(self, now: float | None = None) -> None:
        """Forget learned gateways that have gone quiet, unanswered hints, and
        hello times for addresses no longer tracked. ``now`` is monotonic."""
        now = time.monotonic() if now is None else now
        expiry = self.cfg.mesh.gateway_expiry
        for address, p in list(self.peers.items()):
            if p.static:
                continue
            idle = now - p.last_heard
            if not p.proved and idle > self._forget_window():
                self._drop_peer(address, f"named by another gateway but silent for {idle:.0f} s")
            elif p.proved and expiry > 0 and idle > expiry:
                self._drop_peer(address, f"not heard from for {idle:.0f} s")
                self._forgotten[address] = now
                self._forgotten.move_to_end(address)
        self._trim_forgotten(now)
        for address, at in list(self._hello_at.items()):
            if address not in self.peers and address not in self.neighbors and now - at > HELLO_INTERVAL_S:
                del self._hello_at[address]
        for address in [a for a in self._hello_ids if a not in self.peers and a not in self.neighbors]:
            self._cancel_hello(address)

    def _direct_peers(self) -> set[str]:
        direct = set(self.neighbors)
        if self._pm is not None:
            try:
                direct |= set(self._pm.peer_stream.connected_peers())
            except Exception:
                pass
        return direct

    def _watch_links(self) -> None:
        """A peer that was directly connected and no longer is: the positions
        sent to it without store and forward may have died with the link."""
        direct = self._direct_peers()
        for peer in self._direct_before - direct:
            self._resend_recent(peer)
        self._direct_before = direct

    async def _link_loop(self) -> None:
        while True:
            await asyncio.sleep(LINK_WATCH_S)
            try:
                self._watch_links()
            except Exception:
                logger.exception("link watch failed; continuing")

    def _resend_recent(self, peer: str) -> None:
        recent = self._ephemeral_recent.pop(peer, None)
        if not recent or peer not in self.targets():
            return
        cutoff = time.monotonic() - RESEND_WINDOW_S
        resent = sum(
            self.send_event(event, rule, only=peer, stored=True, deadline_ms=expires)
            for event, rule, at, expires in recent.values() if at >= cutoff
        )
        if resent:
            self.stats.resent_after_link_loss += resent
            logger.info("link to %s went down: %d recent positions sent again with store and forward", peer, resent)

    def _keepalive_interval(self) -> float:
        expiry = self.cfg.mesh.gateway_expiry
        return max(HELLO_INTERVAL_S, expiry / 4) if expiry > 0 else 0.0

    def _keepalive(self, now: float | None = None) -> None:
        """Greet a learned gateway we have not heard from in a while, so that
        a quiet but present gateway answers and is not expired."""
        interval = self._keepalive_interval()
        if interval <= 0:
            return
        now = time.monotonic() if now is None else now
        for address, p in list(self.peers.items()):
            if p.static or not p.proved or now - p.last_heard < interval:
                continue
            last = self._hello_at.get(address)
            if last is None or now - last >= interval:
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
        now_ms = int(time.time() * 1000)
        hello = Hello(self.gateway_uid, self.callsign, __version__, known=known, reply=reply, sent_ms=now_ms)
        self._cancel_hello(peer)
        try:
            message_id = self._pm.protocol.send_message_rich(
                peer,
                hello.encode(),
                SendMessageOptions(
                    priority=MessagePriority.LOW,
                    expires_at_ms=now_ms + int(HELLO_EXPIRY_S * 1000),
                ),
            )
            self.stats.hellos_sent += 1
            self._hello_at[peer] = time.monotonic()
            if isinstance(message_id, str):
                self._hello_ids[peer] = message_id
                self._hello_id_peer[message_id] = peer
        except Exception as exc:
            logger.info("hello to %s not sent yet: %s", peer, exc)

    def _cancel_hello(self, peer: str) -> None:
        """The newest hello replaces the one before it, if that is still queued."""
        previous = self._hello_ids.pop(peer, None)
        if previous is None:
            return
        self._hello_id_peer.pop(previous, None)
        if self._pm is None:
            return
        try:
            self._pm.protocol.cancel_outgoing_message(previous)
        except Exception:
            pass

    # -- sending -------------------------------------------------------------

    def targets(self) -> list[str]:
        """Gateways that get a copy of each event: listed ones, and learned
        ones that proved themselves by answering. A gateway that is only named
        in another's hello gets a hello, not traffic, until it answers."""
        return [
            a for a, p in self.peers.items() if a != self.address and self.allowed(a) and (p.static or p.proved)
        ]

    def send_event(
        self, event: CotEvent, rule: Rule, only: str | None = None, stored: bool = False, attempt: int = 0,
        deadline_ms: int | None = None,
    ) -> int:
        """Fan one event out to every known gateway (or only to ``only``).
        Returns how many took it. ``stored`` never sends without store and
        forward."""
        if self._pm is None:
            return 0
        from offline_protocol_sdk.offline_protocol import MessagePriority, SendMessageOptions

        now = int(time.time() * 1000)
        expires = min(event.stale_ms, now + int(rule.max_age * 1000))
        if deadline_ms is not None:
            expires = min(expires, deadline_ms)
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
        direct = self._direct_peers()
        sent = 0
        protocol = self._pm.protocol
        uid_key = digest(event.uid).hex()
        for peer in [only] if only is not None else self.targets():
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
            recent = self._ephemeral_recent.get(peer)
            if recent is not None:
                recent.pop(uid_key, None)
            if latest and not stored and self.cfg.mesh.prefer_ephemeral and peer in direct:
                try:
                    protocol.send_message_rich(
                        peer, content, SendMessageOptions(priority=priority, ephemeral=True)
                    )
                    self.stats.sends_ephemeral += 1
                    self.peers[peer].events_sent += 1
                    sent += 1
                    recent = self._ephemeral_recent.setdefault(peer, OrderedDict())
                    recent[uid_key] = (event, rule, time.monotonic(), expires)
                    while len(recent) > RESEND_MAX_PER_PEER:
                        recent.popitem(last=False)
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
            if rule.mode == "reliable" and isinstance(message_id, str):
                self._reliable[message_id] = (event, rule, peer, attempt, expires)
                while len(self._reliable) > MAX_TRACKED_RELIABLE:
                    self._reliable.popitem(last=False)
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
                    "clock_offset_s": (
                        round(p.clock_offset_ms() / 1000, 1) if p.clock_offset_ms() is not None else None
                    ),
                    "last_heard_s_ago": round(time.monotonic() - p.last_heard, 1) if p.last_heard else None,
                }
                for p in self.peers.values()
            ],
            "stats": {k: v for k, v in self.stats.__dict__.items() if k != "extra"},
            "queues": self._queue_sizes(),
            "security_warnings": dict(self.security_warnings),
            "security_warnings_last": dict(self.security_warning_last),
        }

    def _queue_sizes(self) -> dict[str, int]:
        """Sizes of the gateway's and the SDK's outgoing queues, for /status."""
        out = {"superseding_index": len(self._outstanding), "hellos_queued": len(self._hello_ids),
               "reliable_unsettled": len(self._reliable),
               "forgotten_gateways": len(self._forgotten)}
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
