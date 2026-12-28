# SPDX-License-Identifier: AGPL-3.0-only
"""What the gateway forwards: the allowlist, duplicate suppression, stale
checks, size limits and rate limits. Socket-free, so every decision is unit
tested with a fake clock."""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from .config import Config, Rule
from .cot import CotEvent

Clock = Callable[[], float]


def digest(key: object) -> bytes:
    """A fixed-size key for the caches, so their memory does not depend on
    how long the uids in the traffic are."""
    return hashlib.blake2b(repr(key).encode("utf-8", "backslashreplace"), digest_size=16).digest()


class DedupCache:
    """Remembers (uid, time) pairs for a while; a second sighting is a duplicate.

    Bounded: past ``max_entries`` the oldest entries go first.
    """

    def __init__(self, window_s: float, max_entries: int, clock: Clock = time.monotonic) -> None:
        self._window = window_s
        self._max = max_entries
        self._clock = clock
        self._seen: OrderedDict[bytes, float] = OrderedDict()

    def __len__(self) -> int:
        return len(self._seen)

    def _prune(self, now: float) -> None:
        # Oldest insertions first. An entry kept longer (an event with a long
        # stale time) can shield younger expired ones; max_entries bounds that.
        while self._seen:
            key, expires = next(iter(self._seen.items()))
            if expires > now and len(self._seen) <= self._max:
                break
            self._seen.popitem(last=False)

    def seen(self, key: tuple[str, int]) -> bool:
        now = self._clock()
        self._prune(now)
        expires = self._seen.get(digest(key))
        return expires is not None and expires > now

    def add(self, key: tuple[str, int], ttl_s: float | None = None) -> None:
        now = self._clock()
        k = digest(key)
        # A later sighting (e.g. an echo from TAK Server) must never
        # shorten a deadline already set from the event's stale time.
        expires = now + max(self._window, ttl_s or 0.0)
        self._seen[k] = max(expires, self._seen.get(k, expires))
        self._seen.move_to_end(k)
        self._prune(now)

    def check_and_add(self, key: tuple[str, int], ttl_s: float | None = None) -> bool:
        """True when the key is new (and records it)."""
        if self.seen(key):
            return False
        self.add(key, ttl_s)
        return True


class TokenBucket:
    def __init__(self, rate: float, burst: int, clock: Clock = time.monotonic) -> None:
        self.rate = rate
        self.burst = max(1, burst)
        self._tokens = float(self.burst)
        self._clock = clock
        self._last = clock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
        self._last = now

    def take(self) -> bool:
        if self.rate <= 0:
            return True
        self._refill()
        if self._tokens >= 1:
            self._tokens -= 1
            return True
        return False

    def refund(self) -> None:
        """Give back a token taken for a send that did not happen."""
        if self.rate > 0:
            self._tokens = min(self.burst, self._tokens + 1)

    def wait_time(self) -> float:
        """Seconds until a token is available (0 when one is)."""
        if self.rate <= 0:
            return 0.0
        self._refill()
        if self._tokens >= 1:
            return 0.0
        return (1 - self._tokens) / self.rate


@dataclass
class Verdict:
    forward: bool
    reason: str
    rule: Rule | None = None


class Counters(dict):
    def inc(self, key: str, n: int = 1) -> None:
        self[key] = self.get(key, 0) + n


class Policy:
    """Decides whether an event from one side goes to the other.

    One instance per gateway. ``admit_local`` is for events heard from TAK
    (LAN, local clients, the server) on their way to the mesh;
    ``admit_mesh`` for events from the mesh on their way to TAK.
    """

    def __init__(self, cfg: Config, clock: Clock = time.monotonic, wall_ms: Callable[[], int] | None = None):
        self.cfg = cfg
        self._clock = clock
        self._wall_ms = wall_ms or (lambda: int(time.time() * 1000))
        fwd = cfg.forward
        #: Every event this gateway has handled in either direction.
        self.dedup = DedupCache(fwd.dedup_window, fwd.dedup_max_entries, clock)
        #: Newest time forwarded per uid, so an older copy of a moving track
        #: arriving late does not move it backwards.
        self._latest: OrderedDict[bytes, int] = OrderedDict()
        self._last_sent: dict[bytes, float] = {}
        self.counters = Counters()

    def _common(self, event: CotEvent, direction: str) -> Verdict:
        fwd = self.cfg.forward
        if event.type.startswith(("t-x-c-", "t-x-takp-")):
            # Pings and protocol negotiation belong to one connection, whatever the rules say.
            return Verdict(False, "control")
        if event.wire_size > fwd.max_event_bytes:
            return Verdict(False, "too_large")
        rule = self.cfg.rule_for(event.type)
        if rule is None:
            return Verdict(False, "type_not_allowed")
        now = self._wall_ms()
        if event.is_stale(now, int(fwd.min_stale_remaining * 1000)):
            return Verdict(False, "stale", rule)
        # Remember the pair until the event goes stale (at least the window,
        # at most a day), so a server replaying persisted events is caught.
        ttl = min(86400.0, max(0.0, (event.stale_ms - now) / 1000))
        if not self.dedup.check_and_add(event.dedup_key, ttl):
            return Verdict(False, "duplicate", rule)
        uid_key = digest(event.uid)
        newest = self._latest.get(uid_key)
        if rule.mode == "latest" and newest is not None and event.time_ms < newest:
            return Verdict(False, "out_of_order", rule)
        if newest is None or event.time_ms > newest:
            self._latest[uid_key] = event.time_ms
            self._latest.move_to_end(uid_key)
            while len(self._latest) > fwd.dedup_max_entries:
                self._latest.popitem(last=False)
        return Verdict(True, "ok", rule)

    def admit_local(self, event: CotEvent) -> Verdict:
        """An event heard on the TAK side, before it goes to the mesh."""
        if self.cfg.forward.addressed_events == "drop" and event.addressed():
            return self._count(Verdict(False, "addressed"), "to_mesh")
        if event.crossed_gateway() and not self.cfg.forward.forward_foreign_gateway_traffic:
            # Still remember it, so the copy that arrives over the mesh is a duplicate.
            self.note_emitted(event)
            return self._count(Verdict(False, "already_bridged"), "to_mesh")
        return self._count(self._common(event, "to_mesh"), "to_mesh")

    def admit_mesh(self, event: CotEvent) -> Verdict:
        """An event from the mesh, before it goes to TAK clients.

        The receiver applies its own ``addressed_events`` setting too, so a
        sender set to "broadcast" cannot override a receiver set to "drop"."""
        if self.cfg.forward.addressed_events == "drop" and event.addressed():
            return self._count(Verdict(False, "addressed"), "from_mesh")
        return self._count(self._common(event, "from_mesh"), "from_mesh")

    def note_emitted(self, event: CotEvent) -> None:
        """This gateway wrote the event to the TAK side: hearing it back is a duplicate."""
        ttl = min(86400.0, max(0.0, (event.stale_ms - self._wall_ms()) / 1000))
        self.dedup.add(event.dedup_key, ttl)

    def interval_wait(self, rule: Rule, uid: str, peer: str = "*") -> float:
        """latest mode: seconds until this uid may be sent again (0 = now)."""
        if rule.mode != "latest" or rule.min_interval <= 0:
            return 0.0
        last = self._last_sent.get(digest((rule.name, uid)))
        if last is None:
            return 0.0
        return max(0.0, last + rule.min_interval - self._clock())

    def mark_sent(self, rule: Rule, uid: str) -> None:
        self._last_sent[digest((rule.name, uid))] = self._clock()
        if len(self._last_sent) > self.cfg.forward.dedup_max_entries:
            for key in list(self._last_sent)[: len(self._last_sent) // 2]:
                del self._last_sent[key]

    def _count(self, verdict: Verdict, direction: str) -> Verdict:
        self.counters.inc(f"{direction}.{'forwarded' if verdict.forward else verdict.reason}")
        return verdict
