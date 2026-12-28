# SPDX-License-Identifier: AGPL-3.0-only
"""An in-memory stand-in for the mesh, so gateway logic is tested without the SDK."""

from __future__ import annotations

from typing import Any

from op_tak.config import Rule
from op_tak.cot import CotEvent
from op_tak.envelope import decode_event, encode_event


class FakeBus:
    def __init__(self) -> None:
        self.meshes: list[FakeMesh] = []
        self.sent: list[tuple[str, str, CotEvent, Rule]] = []
        self.connected = True


class FakeMesh:
    def __init__(self, bus: FakeBus, address: str) -> None:
        self.bus = bus
        self.address = address
        self.gateway_uid = f"op-tak-{address[4:16]}"
        self.on_event = None
        bus.meshes.append(self)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def send_event(self, event: CotEvent, rule: Rule) -> int:
        n = 0
        if not self.bus.connected:
            return 0
        content = encode_event(event)  # through the real envelope
        for other in self.bus.meshes:
            if other is self:
                continue
            self.bus.sent.append((self.address, other.address, event, rule))
            other.on_event(self.address, decode_event(content), {"hop_count": 0})
            n += 1
        return n

    def status(self) -> dict[str, Any]:
        return {"address": self.address, "gateways": []}
