# SPDX-License-Identifier: AGPL-3.0-only
"""The gateway: TAK traffic in, policy, the mesh, TAK traffic out."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import heapq
import itertools
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import __version__
from .config import Config, Rule
from .cot import CotEvent, now_ms
from .policy import Counters, DedupCache, Policy, TokenBucket
from .tak_io import Multicast, ServerLink, StreamConnection, StreamListener, server_ssl_context

logger = logging.getLogger("op_tak.gateway")

#: How often the replay cache is written to disk when it has changed.
REPLAY_SAVE_S = 5.0

PRIORITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


class Mesh(Protocol):
    address: str | None

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def send_event(self, event: CotEvent, rule: Rule) -> int: ...
    def status(self) -> dict[str, Any]: ...


@dataclass
class _Queued:
    event: CotEvent
    rule: Rule
    enqueued: float


class Scheduler:
    """Orders events for the mesh: priority first, one per uid per interval for
    latest-mode rules (a newer position replaces a waiting one), and a global
    rate limit so a busy LAN cannot flood a Bluetooth hop."""

    def __init__(self, cfg: Config, policy: Policy, send, clock=time.monotonic) -> None:
        self.cfg = cfg
        self.policy = policy
        self._send = send
        self._clock = clock
        self._bucket = TokenBucket(cfg.mesh.max_events_per_second, cfg.mesh.burst, clock)
        #: Per-rule limits shape traffic rather than drop it: a waiting
        #: position is replaced by newer ones, a waiting chat keeps its place.
        self._rule_buckets = {r.name: TokenBucket(r.rate, r.burst, clock) for r in cfg.forward.rules}
        self._heap: list[tuple[int, int, _Queued]] = []
        self._latest: dict[tuple[str, str], _Queued] = {}
        self._seq = itertools.count()
        self._wake = asyncio.Event()
        self.counters = Counters()

    def __len__(self) -> int:
        return len(self._heap) + len(self._latest)

    def submit(self, event: CotEvent, rule: Rule) -> None:
        item = _Queued(event, rule, self._clock())
        if rule.mode == "latest":
            key = (rule.name, event.uid)
            if key in self._latest:
                self.counters.inc("coalesced")
            self._latest[key] = item
        else:
            heapq.heappush(self._heap, (PRIORITY_RANK[rule.priority], next(self._seq), item))
        self._enforce_limit()
        self._wake.set()

    def _enforce_limit(self) -> None:
        """Over the limit, drop the least important waiting event: lowest
        priority first; at equal priority a position (it will be replaced by
        the next one anyway) before a reliable event; then the oldest."""
        limit = self.cfg.mesh.queue_limit
        while len(self) > limit:
            heap_victim = None
            if self._heap:
                i = max(range(len(self._heap)), key=lambda i: (self._heap[i][0], -self._heap[i][2].enqueued))
                heap_victim = (self._heap[i][0], 0, -self._heap[i][2].enqueued, i)
            latest_victim = None
            if self._latest:
                key = max(
                    self._latest,
                    key=lambda k: (PRIORITY_RANK[self._latest[k].rule.priority], -self._latest[k].enqueued),
                )
                item = self._latest[key]
                latest_victim = (PRIORITY_RANK[item.rule.priority], 1, -item.enqueued, key)
            if latest_victim is not None and (heap_victim is None or latest_victim[:3] >= heap_victim[:3]):
                del self._latest[latest_victim[3]]
            else:
                self._heap.pop(heap_victim[3])
                heapq.heapify(self._heap)
            self.counters.inc("queue_overflow")

    def next_ready(self) -> tuple[_Queued | None, float]:
        """The next event to send now, or None and how long to wait.

        Takes a token from the event's rule limit when it returns an event."""
        wait = 3600.0
        rule_wait: dict[str, float] = {}

        def blocked(rule: Rule) -> float:
            if rule.name not in rule_wait:
                rule_wait[rule.name] = self._rule_buckets[rule.name].wait_time()
            return rule_wait[rule.name]

        best: tuple[int, float] | None = None
        best_key: tuple[str, str] | None = None
        for key, item in self._latest.items():
            delay = max(self.policy.interval_wait(item.rule, item.event.uid), blocked(item.rule))
            if delay > 0:
                wait = min(wait, delay)
                continue
            rank = (PRIORITY_RANK[item.rule.priority], item.enqueued)
            if best is None or rank < best:
                best, best_key = rank, key
        # The most important reliable event whose rule has a token.
        heap_entry: tuple[int, int, _Queued] | None = None
        for entry in sorted(self._heap, key=lambda h: (h[0], h[1])):
            delay = blocked(entry[2].rule)
            if delay > 0:
                wait = min(wait, delay)
                continue
            heap_entry = entry
            break
        chosen: _Queued | None = None
        if heap_entry is not None and (best is None or heap_entry[0] <= best[0]):
            self._heap.remove(heap_entry)
            heapq.heapify(self._heap)
            chosen = heap_entry[2]
        if chosen is None and best_key is not None:
            chosen = self._latest.pop(best_key)
        if chosen is None:
            return None, wait
        self._rule_buckets[chosen.rule.name].take()
        return chosen, 0.0

    async def run(self) -> None:
        while True:
            item, wait = self.next_ready()
            if item is None:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), min(wait, 5.0))
                continue
            delay = self._bucket.wait_time()
            if delay > 0:
                # Put it back where it was and wait for a token.
                self._requeue(item)
                self._rule_buckets[item.rule.name].refund()
                self.counters.inc("rate_waits")
                await asyncio.sleep(delay)
                continue
            self._bucket.take()
            if item.event.is_stale(now_ms(), int(self.cfg.forward.min_stale_remaining * 1000)):
                self.counters.inc("stale_in_queue")
                continue
            self.policy.mark_sent(item.rule, item.event.uid)
            try:
                self._send(item.event, item.rule)
                self.counters.inc("sent")
            except Exception:
                logger.exception("mesh send failed")
                self.counters.inc("send_failed")
            await asyncio.sleep(0)

    def _requeue(self, item: _Queued) -> None:
        if item.rule.mode == "latest":
            key = (item.rule.name, item.event.uid)
            self._latest.setdefault(key, item)
        else:
            heapq.heappush(self._heap, (PRIORITY_RANK[item.rule.priority], -1 - next(self._seq), item))


class Gateway:
    def __init__(self, cfg: Config, mesh: Mesh | None = None) -> None:
        self.cfg = cfg
        self.policy = Policy(cfg)
        #: Local hub duplicate suppression (TAK side only).
        self.hub = DedupCache(cfg.forward.dedup_window, cfg.forward.dedup_max_entries)
        self.uid = cfg.gateway.uid
        self.callsign = cfg.gateway.callsign or cfg.gateway.name
        self._mesh = mesh
        self.multicast: Multicast | None = None
        self.tcp: StreamListener | None = None
        self.tls: StreamListener | None = None
        self.server: ServerLink | None = None
        self.scheduler = Scheduler(cfg, self.policy, self._mesh_send)
        self._tasks: list[asyncio.Task[Any]] = []
        self.counters = Counters()
        self.started_at = 0.0
        self.status_server: Any = None
        #: Newest event per uid passed to local clients, replayed to a client
        #: that connects later (as TAK Server replays recent SA).
        self.replay: OrderedDict[str, CotEvent] = OrderedDict()
        self._replay_store: Any = None
        self._replay_dirty = False

    @property
    def mesh(self) -> Mesh:
        assert self._mesh is not None
        return self._mesh

    def _gateway_uid(self) -> str:
        return self.uid or "op-tak-gateway"

    async def start(self) -> None:
        try:
            await self._start()
        except BaseException:
            # Later listeners can fail after the mesh has locked its stores
            # and the earlier listeners have bound their ports.
            await self.stop()
            raise

    async def _start(self) -> None:
        self.started_at = time.time()
        if self._mesh is None:
            from .mesh import SdkMesh

            self._mesh = SdkMesh(self.cfg, "", self.callsign, self.on_mesh_event)
        await self._mesh.start()
        self._load_replay()
        if not self.uid:
            from .mesh import derive_uid

            self.uid = getattr(self._mesh, "gateway_uid", "") or derive_uid(self._mesh.address or "")
        cfg = self.cfg
        if cfg.multicast.enabled:
            self.multicast = Multicast(cfg.multicast, self.on_local_event)
            await self.multicast.start()
        if cfg.tcp.enabled:
            self.tcp = StreamListener(
                cfg.tcp.listen, "tcp", self.on_local_event, self._gateway_uid,
                offer_protobuf=cfg.tcp.offer_protobuf, max_clients=cfg.tcp.max_clients,
                idle_timeout=cfg.tcp.idle_timeout, on_open=self._replay_to,
            )
            await self.tcp.start()
        if cfg.tls_listen.enabled:
            self.tls = StreamListener(
                cfg.tls_listen.listen, "tls", self.on_local_event, self._gateway_uid,
                offer_protobuf=cfg.tls_listen.offer_protobuf, max_clients=cfg.tls_listen.max_clients,
                idle_timeout=cfg.tls_listen.idle_timeout, ssl_context=server_ssl_context(cfg.tls_listen),
                on_open=self._replay_to,
            )
            await self.tls.start()
        if cfg.server.enabled:
            self.server = ServerLink(
                cfg.server, self.on_local_event, self._gateway_uid, Path(cfg.gateway.state_dir) / "tmp"
            )
            await self.server.start()
        self._tasks.append(asyncio.ensure_future(self.scheduler.run()))
        if self._replay_store is not None:
            self._tasks.append(asyncio.ensure_future(self._replay_saver()))
        if cfg.gateway.status_listen:
            from .status import StatusServer

            self.status_server = StatusServer(cfg.gateway.status_listen, self.status)
            await self.status_server.start()
        logger.info("gateway %s (%s) running, mesh address %s", self.uid, self.callsign, self._mesh.address)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        for part in (self.status_server, self.server, self.tls, self.tcp, self.multicast):
            if part is not None:
                with contextlib.suppress(Exception):
                    await part.stop()
        try:
            if self._mesh is not None:
                await self._mesh.stop()
        finally:
            self._save_replay()

    # -- TAK side in ---------------------------------------------------------

    def on_local_event(self, event: CotEvent, source: str, conn: Any) -> None:
        """An event heard from the LAN, a local client, or the TAK Server."""
        self.counters.inc(f"in.{source}")
        if not self.hub.check_and_add((event.uid, event.time_ms)):
            self.counters.inc("in.duplicate")
            return
        self._bridge_locally(event, source, conn)
        fwd = self.cfg.forward
        allowed = {
            "multicast": fwd.from_multicast,
            "tcp": fwd.from_tcp_clients,
            "tls": fwd.from_tcp_clients,
            "server": fwd.from_server and self.cfg.server.direction in ("both", "from_server"),
        }.get(source, False)
        if not allowed:
            return
        verdict = self.policy.admit_local(event)
        if verdict.forward and verdict.rule is not None:
            self.scheduler.submit(event, verdict.rule)

    def _bridge_locally(self, event: CotEvent, source: str, conn: Any) -> None:
        local = self.cfg.local
        from_client = source in ("tcp", "tls")
        if event.type.startswith("t-x-"):
            return  # control and pings stay on their connection
        if event.addressed() and self.cfg.forward.addressed_events == "drop":
            # Meant for particular people: only the TAK Server can route it.
            if source in ("tcp", "tls") and local.local_to_server:
                self._to_server(event)
            self.counters.inc("local.addressed_not_bridged")
            return
        if from_client and local.clients_to_clients:
            self._to_clients(event, exclude=conn)
        if source == "multicast" and local.multicast_to_clients:
            self._to_clients(event)
        if from_client and local.clients_to_multicast and self.multicast is not None:
            self.multicast.send(event)
        if source == "server" and local.server_to_local:
            self._to_clients(event)
            if self.multicast is not None:
                self.multicast.send(event)
        if source in ("multicast", "tcp", "tls") and local.local_to_server:
            self._to_server(event)

    def _to_clients(self, event: CotEvent, exclude: Any = None) -> None:
        self._remember_for_replay(event)
        for listener in (self.tcp, self.tls):
            if listener is not None:
                listener.broadcast(event, exclude=exclude)

    # -- replay to clients that connect later --------------------------------

    def _replayable(self, event: CotEvent) -> bool:
        local = self.cfg.local
        if not local.replay_to_new_clients or local.replay_max_events <= 0:
            return False
        if event.type.startswith("t-x-") or event.addressed():
            return False
        return any(fnmatch.fnmatchcase(event.type, pattern) for pattern in local.replay_types)

    def _remember_for_replay(self, event: CotEvent) -> None:
        if not self._replayable(event) or event.wire_size > self.cfg.forward.max_event_bytes:
            return
        current = self.replay.get(event.uid)
        if current is not None and current.time_ms > event.time_ms:
            return  # an older copy arriving late
        self.replay[event.uid] = event
        self.replay.move_to_end(event.uid)
        while len(self.replay) > self.cfg.local.replay_max_events:
            self.replay.popitem(last=False)
        self._replay_dirty = True

    def _load_replay(self) -> None:
        local = self.cfg.local
        key = getattr(self._mesh, "store_key", None)
        if not (key and local.replay_to_new_clients and local.replay_persist and local.replay_max_events > 0):
            return
        from .replay_store import ReplayStore

        self._replay_store = ReplayStore(self.cfg.gateway.state_dir, key)
        now = now_ms()
        loaded = 0
        for event in self._replay_store.load():
            if not event.is_stale(now):
                self._remember_for_replay(event)
                loaded += 1
        self._replay_dirty = False
        if loaded:
            logger.info("replay cache: %d recent events restored from %s", loaded, self._replay_store.path)

    def _save_replay(self) -> None:
        if self._replay_store is None or not self._replay_dirty:
            return
        try:
            self._replay_store.save(list(self.replay.values()))
            self._replay_dirty = False
        except Exception as exc:
            logger.warning("could not save the replay cache: %s", exc)

    async def _replay_saver(self) -> None:
        while True:
            await asyncio.sleep(REPLAY_SAVE_S)
            if self._replay_dirty:
                events = list(self.replay.values())
                self._replay_dirty = False
                # Cancelling a task cannot stop its worker thread. Join the
                # write before stop() replaces the file with a newer snapshot.
                write = asyncio.create_task(asyncio.to_thread(self._replay_store.save, events))
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    try:
                        await write
                    except Exception:
                        self._replay_dirty = True
                        logger.exception("replay cache write failed during shutdown")
                    raise
                except Exception as exc:
                    self._replay_dirty = True
                    logger.warning("could not save the replay cache: %s", exc)

    def _replay_to(self, conn: StreamConnection) -> None:
        now = now_ms()
        sent = 0
        for uid, event in list(self.replay.items()):
            if event.is_stale(now):
                del self.replay[uid]
                self._replay_dirty = True
                continue
            conn.write_event(event)
            sent += 1
        if sent:
            self.counters.inc("local.replayed", sent)

    def _to_server(self, event: CotEvent) -> None:
        if self.server is not None and self.cfg.server.direction in ("both", "to_server"):
            self.server.send(event)

    # -- mesh ----------------------------------------------------------------

    def _mesh_send(self, event: CotEvent, rule: Rule) -> None:
        n = self.mesh.send_event(event, rule)
        self.counters.inc("mesh.events_out")
        self.counters.inc("mesh.sends_out", n)
        if n == 0:
            self.counters.inc("mesh.no_gateway")

    def on_mesh_event(self, sender: str, event: CotEvent, meta: dict[str, Any]) -> None:
        """An event another gateway sent over the mesh."""
        self.counters.inc("mesh.events_in")
        verdict = self.policy.admit_mesh(event)
        if not verdict.forward:
            return
        self.hub.add((event.uid, event.time_ms))
        out = event.with_flow_tag(self._gateway_uid())
        fwd = self.cfg.forward
        if fwd.to_multicast and self.multicast is not None:
            self.multicast.send(out)
        if fwd.to_tcp_clients:
            self._to_clients(out)
        if fwd.to_server:
            self._to_server(out)
        self.counters.inc("mesh.events_emitted")

    # -- status --------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "uid": self.uid,
            "callsign": self.callsign,
            "uptime_s": round(time.time() - self.started_at, 1) if self.started_at else 0,
            "mesh": self._mesh.status() if self._mesh is not None else None,
            "policy": dict(self.policy.counters),
            "scheduler": {"queued": len(self.scheduler), **self.scheduler.counters},
            "gateway": dict(self.counters),
            "replay_cache": len(self.replay),
            "caches": {
                "local_dedup": len(self.hub),
                "policy_dedup": len(self.policy.dedup),
                "newest_per_uid": len(self.policy._latest),
                "last_sent": len(self.policy._last_sent),
            },
            "multicast": self.multicast.counters if self.multicast else None,
            "tcp": self.tcp.status() if self.tcp else None,
            "tls": self.tls.status() if self.tls else None,
            "server": self.server.status() if self.server else None,
        }
